"""A vector's arrival reads its own sample, however large its dataset is and whatever the planner knows of it, and locks
its own dataset's partition of embeddings alone. For every writer of vectors, by its own code. Work and locks are
counted, never time.

The dataset the vectors go to is one the planner has not seen, beside a larger one it has: autovacuum is off on samples,
and the pool has one connection."""

import asyncio
import os
import re
import types
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import numpy as np
import pytest
from fastapi import HTTPException

from backend import database as database_module
from backend import follower_sync, patch_import, sample_ingest, schema_check
from backend.database import planned_for_any_values
from backend.routers import datasets, embeddings
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests import test_patch_import as import_helpers
from backend.tests.test_upload_reads_its_own_rows_build import FAR, Upload, never_seen, without_autovacuum
from scripts import copy_objects

registry_database = registry_helpers.registry_database
USER = registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
SEEN, NEW, EACH = 30_000, 2_000, 32  # samples the planner has seen, images it has not, vectors a request
PENDING = 'embeddings_queue_projection'
# The last trigger of a vector's insert notes what its transaction holds of embeddings: whose partition, which mode.
NOTE_LOCKS = """
    CREATE TABLE noted (whose TEXT, mode TEXT);
    CREATE FUNCTION note_locks() RETURNS trigger AS $f$
    BEGIN
        INSERT INTO noted
        SELECT t.relname, l.mode FROM pg_locks l JOIN pg_class t ON t.oid = l.relation
         WHERE l.pid = pg_backend_pid() AND t.relkind IN ('r', 'p') AND t.relname ~ '^embeddings(_d[0-9]+)?$'
           AND t.relnamespace = (SELECT relnamespace FROM pg_class WHERE oid = 'samples'::regclass);
        RETURN NULL;
    END;
    $f$ LANGUAGE plpgsql;
    CREATE TRIGGER zzz_note_locks AFTER INSERT ON embeddings FOR EACH STATEMENT EXECUTE FUNCTION note_locks()"""
# The rows of samples the transaction has read, before each vector's key is checked and after all of them: a row's
# triggers fire by name, and this one's comes before PostgreSQL's own (RI_...).
NOTE_KEYS = """
    CREATE TABLE noted_rows (level TEXT, rows_read BIGINT);
    CREATE FUNCTION note_rows() RETURNS trigger AS $f$
    BEGIN
        INSERT INTO noted_rows SELECT TG_LEVEL, seq_tup_read + idx_tup_fetch
          FROM pg_stat_xact_user_tables WHERE relid = 'samples'::regclass;
        RETURN NULL;
    END;
    $f$ LANGUAGE plpgsql;
    CREATE TRIGGER "A_note_rows" AFTER INSERT ON embeddings FOR EACH ROW EXECUTE FUNCTION note_rows();
    CREATE TRIGGER "A_note_rows_after" AFTER INSERT ON embeddings FOR EACH STATEMENT EXECUTE FUNCTION note_rows()"""
READ_BY_KEYS = """SELECT max(rows_read) FILTER (WHERE level = 'STATEMENT') - min(rows_read) FILTER (WHERE level = 'ROW')
                    FROM noted_rows"""


async def fill(database, dataset_id, count):
    """Images written past the triggers: only how many there are matters."""
    async with registry_helpers.bulk_setup(database) as connection:
        await connection.execute('ALTER TABLE samples DISABLE TRIGGER USER')
        await connection.execute(
            f"""INSERT INTO samples (dataset_id, filepath, media_type, metadata)
                SELECT {dataset_id}, 's3://fill/{dataset_id}-' || g || '.jpg', 'image', '{{"n": 1}}'
                  FROM generate_series(1, {count}) g""",
        )
        await connection.execute('ALTER TABLE samples ENABLE TRIGGER USER')


async def a_new_dataset(database, monkeypatch, seen=SEEN, new=NEW):
    """Dataset 1 with `new` images the planner has not seen, beside dataset 2 which it has, and three datasets more.
    Returns the latest images."""
    monkeypatch.setattr(embeddings, 'validate_embedding_dims', AsyncMock())
    await without_autovacuum(database)
    await fill(database, 2, seen)
    await database.execute('ANALYZE samples')
    await fill(database, 1, new)
    await database.execute("INSERT INTO datasets (id, name) SELECT g, 'more-' || g FROM generate_series(11, 13) g")
    latest = await database.fetch(f'SELECT id FROM samples WHERE dataset_id = 1 ORDER BY id DESC LIMIT {EACH}')
    return [row['id'] for row in latest]


async def by_ingest(database, images, field):
    samples = [
        {'filepath': f's3://{field}/{images[0]}-{n}.jpg', 'metadata': {'n': n}, 'embeddings': {field: [1, n]}}
        for n in range(len(images))
    ]
    await datasets.add_samples(1, {'samples': samples, 'on_duplicate': 'skip'}, user=USER)


async def by_upload(database, images, field):
    sent = [embeddings.EmbeddingUpload(sample_id=image, vector=[1, 2], field_name=field) for image in images]
    await embeddings.upload_embeddings(1, sent, user=USER)


async def by_patches(database, images, field):
    kind = embeddings.PatchEmbeddingUpload
    sent = [kind(sample_id=image, vector=[1, 2], field_name=field, patch_scale='1x1') for image in images]
    await embeddings.upload_patch_embeddings(1, sent, user=USER)


async def by_import(database, images, field):
    """The import job's own statement, sent as its step sends it."""
    async with database.pool.acquire() as connection, connection.transaction():
        await connection.execute(
            'CREATE TEMP TABLE patch_import_stage (sample_id integer, position smallint, vector vector) ON COMMIT DROP',
        )
        await connection.execute("INSERT INTO patch_import_stage SELECT unnest($1::int[]), 0, '[1,2]'", images)
        async with vars(patch_import)['planned_for_any_values'](connection, 'samples'):
            await connection.execute(patch_import._UPSERT, field, '1x1', 1, 1)


async def by_sync(database, images, field):
    async with database.pool.acquire() as connection, connection.transaction():
        await connection.execute("SELECT set_config('fridge.mirror_sync', '1', TRUE)")
        await connection.execute('INSERT INTO mirrors (dataset_id, origin_dataset_id, feed_cursor) VALUES (1, 7, 0)')
        await connection.execute(
            'INSERT INTO mirror_samples (dataset_id, origin_id, sample_id) SELECT 1, i, i FROM unnest($1::int[]) i',
            images,
        )
        vectors = {field: [(image, [1.0, 2.0]) for image in images]}
        await follower_sync.write_vectors(connection, 1, [(image, field) for image in images], vectors)
        await connection.execute('DELETE FROM mirror_samples WHERE dataset_id = 1')
        await connection.execute('DELETE FROM mirrors WHERE dataset_id = 1')


WRITERS = {
    'the ingest': (by_ingest, sample_ingest),
    'the vector upload': (by_upload, embeddings),
    'patch vectors': (by_patches, embeddings),
    'the patch import': (by_import, patch_import),
    "a mirror's sync": (by_sync, follower_sync),
}


@asynccontextmanager
async def as_the_session_plans(connection, table):
    yield


@asynccontextmanager
async def another_session(database):
    """One that adds images and never lets the session under test see it: its rows arrive, its plans stay its own."""
    path = (await database.fetchval("SELECT current_setting('search_path')")).replace(' ', '')
    connection = await asyncpg.connect(
        os.environ['FRIDGE_TEST_POSTGRES_DSN'],
        server_settings={'search_path': path, **database_module.PLANNING},
    )
    try:
        yield connection
    finally:
        await connection.close()


async def images_from(session, count, dataset_id=1, note=0):
    """`count` images more, each with a note of that many characters. Their ids."""
    rows = await session.fetch(
        """INSERT INTO samples (dataset_id, filepath, media_type, metadata)
           SELECT $1, 's3://grown/' || gen_random_uuid(), 'image', jsonb_build_object('note', repeat('x', $3))
             FROM generate_series(1, $2) RETURNING id""",
        dataset_id,
        count,
        note,
    )
    await session.execute('SELECT pg_stat_force_next_flush()')
    return [row['id'] for row in rows]


async def by_objects(database, images, field):
    """Not vectors: objects of these images, by the ingest."""
    samples = [
        {'filepath': f's3://{field}/object-{image}', 'media_type': 'object', 'metadata': {'parent_id': image}}
        for image in images
    ]
    await datasets.add_samples(1, {'samples': samples, 'on_duplicate': 'skip'}, user=USER)


def the_function_before():
    """The pending rows' trigger function without its planning by value."""
    (now,) = [one for one in schema_check.function_statements() if f'FUNCTION {PENDING}()' in one]
    before = re.sub(r"\n *PERFORM set_config\('plan_cache_mode'[^\n]*", '', now)
    assert now.count("PERFORM set_config('plan_cache_mode'") == 4 and 'PERFORM' not in before
    return before


@pytest.mark.parametrize('writer', WRITERS)
def test_a_vector_reads_its_own_sample_and_locks_its_own_partition(registry_database, monkeypatch, writer):
    write, module = WRITERS[writer]

    async def scenario(database):
        images = await a_new_dataset(database, monkeypatch)
        upload = Upload(database)
        read = await upload.reading(write(database, images, 'counted'))
        stored = "SELECT count(*) FROM embeddings_d1 WHERE field_name LIKE 'counted%'"
        assert await database.fetchval(stored) == EACH
        assert read <= 6 * EACH, f'{read / EACH} rows of samples read a vector'

        await database.execute(NOTE_LOCKS)

        async def locks(field):
            await database.execute('TRUNCATE noted')
            await write(database, images, field)
            return {tuple(row) for row in await database.fetch('SELECT DISTINCT whose, mode FROM noted')}

        held = await locks('held')
        assert {whose for whose, _ in held} == {'embeddings', 'embeddings_d1'}
        # The modes are those of the insert planned as the session plans, for its own values.
        monkeypatch.setattr(module, 'planned_for_any_values', as_the_session_plans)
        assert held == await locks('asbefore')
        # What the trigger function's planning is for: without it, each pending row's key locks every partition.
        monkeypatch.setattr(module, 'planned_for_any_values', planned_for_any_values)
        await database.execute(the_function_before())
        others = {(f'embeddings_d{dataset}', 'RowShareLock') for dataset in (2, 11, 12, 13)}
        assert await locks('without') == held | others

    registry_database(scenario, pool_size=1)


@pytest.mark.parametrize('writer', WRITERS)
def test_after_each_writer_s_insert_the_planning_is_what_it_was(registry_database, monkeypatch, writer):
    """In a transaction that plans its own way, which is neither the connection's default nor the helper's."""
    write, module = WRITERS[writer]
    after = []

    @asynccontextmanager
    async def watched(connection, table):
        await connection.execute('SET LOCAL plan_cache_mode = auto')
        async with planned_for_any_values(connection, table):
            yield
        after.append(await connection.fetchval('SHOW plan_cache_mode'))

    async def scenario(database):
        images = await a_new_dataset(database, monkeypatch, seen=100, new=100)
        monkeypatch.setattr(module, 'planned_for_any_values', watched)
        await write(database, images, 'clip')
        assert set(after) == {'auto'}  # the ingest's inserts are two: the samples and their vectors
        assert await database.fetchval('SHOW plan_cache_mode') == database_module.PLANNING['plan_cache_mode']

    registry_database(scenario, pool_size=1)


@pytest.mark.parametrize('count', [1, 8])  # the trigger function's branch for one vector, and the one for many
@pytest.mark.parametrize('planning', ['force_custom_plan', 'auto', 'force_generic_plan'])
def test_the_planning_is_put_back_also_when_the_insert_fails(registry_database, monkeypatch, planning, count):
    async def scenario(database):
        images = (await a_new_dataset(database, monkeypatch, seen=10, new=EACH))[:count]
        fields = iter(f'field{n}' for n in range(100))
        async with database.pool.acquire() as connection:
            await connection.execute(f'SET plan_cache_mode = {planning}')

            async def now():
                return await connection.fetchval('SHOW plan_cache_mode')

            async def insert(vector='[1,2]'):
                await connection.execute(
                    """INSERT INTO embeddings (dataset_id, sample_id, field_name, vector)
                       SELECT 1, image, $2, $3::text::vector FROM unnest($1::int[]) image""",
                    images,
                    next(fields),
                    vector,
                )

            await insert()
            assert await now() == planning
            async with connection.transaction():
                await insert()
                assert await now() == planning
                async with planned_for_any_values(connection, 'samples'):
                    await insert()
                    assert await now() == 'force_generic_plan'
                assert await now() == planning
            # It fails inside the trigger, while the pending rows are planned by value, or before any trigger.
            await connection.execute(
                """CREATE FUNCTION refuse_pending() RETURNS trigger AS $f$
                   BEGIN RAISE EXCEPTION 'refused, planned by %', current_setting('plan_cache_mode'); END;
                   $f$ LANGUAGE plpgsql;
                   CREATE TRIGGER refuse_pending BEFORE INSERT ON embedding_projection_pending
                   FOR EACH ROW EXECUTE FUNCTION refuse_pending()""",
            )
            for vector, error in (('[1,2]', 'refused, planned by force_custom_plan'), ('[1,nan]', 'NaN not allowed')):
                with pytest.raises(asyncpg.PostgresError, match=error):
                    await insert(vector)
                assert await now() == planning
                async with connection.transaction():
                    async with planned_for_any_values(connection, 'samples'):
                        with pytest.raises(asyncpg.PostgresError, match=error):
                            async with connection.transaction():
                                await insert(vector)
                        assert await now() == 'force_generic_plan'
                    assert await now() == planning
                    # The error leaves the helper too, as at every writer: the savepoint is outside it.
                    with pytest.raises(asyncpg.PostgresError, match=error):
                        async with connection.transaction(), planned_for_any_values(connection, 'samples'):
                            await insert(vector)
                    assert await now() == planning
                assert await now() == planning

    registry_database(scenario, pool_size=1)


@pytest.mark.parametrize('seen', [0, SEEN])
def test_the_check_of_the_ids_reads_those_samples_alone(registry_database, seen):
    """What the two routes ask before they write: in the first small dataset of an installation, and in a new one beside
    another the planner knows."""

    async def scenario(database):
        upload = await without_autovacuum(database)
        if seen:
            await fill(database, 2, seen)
            await database.execute('ANALYZE samples')
        await fill(database, 1, 1_000)
        mine = [row['id'] for row in await database.fetch('SELECT id FROM samples WHERE dataset_id = 1 LIMIT 32')]
        found = []

        async def check():
            found.append(await embeddings._valid_sample_ids(1, [*mine, FAR]))

        assert await upload.reading(check()) == len(mine)
        assert found == [set(mine)]

    registry_database(scenario, pool_size=1)


def test_ids_of_another_dataset_are_refused(registry_database, monkeypatch):
    async def scenario(database):
        mine = (await a_new_dataset(database, monkeypatch, seen=10, new=10))[:3]
        theirs = [row['id'] for row in await database.fetch('SELECT id FROM samples WHERE dataset_id = 2 LIMIT 2')]
        for kind, send, more in (
            (embeddings.EmbeddingUpload, embeddings.upload_embeddings, {}),
            (embeddings.PatchEmbeddingUpload, embeddings.upload_patch_embeddings, {'patch_scale': '1x1'}),
        ):
            sent: list[Any] = [kind(sample_id=image, vector=[1, 2], **more) for image in [*mine, *theirs, FAR]]
            with pytest.raises(HTTPException) as refused:
                await send(1, sent, user=USER)
            assert refused.value.status_code == 422
            assert vars(refused.value)['detail']['unknown_sample_ids'] == sorted([*theirs, FAR])
        assert await database.fetchval('SELECT count(*) FROM embeddings') == 0

    registry_database(scenario)


def test_patch_vectors_that_fail_in_the_middle_store_nothing(registry_database, monkeypatch):
    async def scenario(database):
        await a_new_dataset(database, monkeypatch, seen=10, new=NEW)
        images = [row['id'] for row in await database.fetch('SELECT id FROM samples WHERE dataset_id = 1 ORDER BY id')]
        refused_at = len(images) * 3 // 4  # the database takes no vector that isn't a number
        sent = [
            embeddings.PatchEmbeddingUpload(
                sample_id=image,
                vector=[1, float('nan') if n == refused_at else 2],
                patch_scale='1x1',
            )
            for n, image in enumerate(images)
        ]
        with pytest.raises(HTTPException) as refused:
            await embeddings.upload_patch_embeddings(1, sent, user=USER)
        assert refused.value.status_code == 500 and 'NaN' in refused.value.detail
        assert await database.fetchval('SELECT count(*) FROM embeddings') == 0
        assert await database.fetchval('SELECT count(*) FROM embedding_projection_pending') == 0

    registry_database(scenario)


def test_copy_objects_checks_each_vector_by_its_own_sample_and_locks_its_two_partitions(registry_database, monkeypatch):
    """The script's copy of the crops' vectors, from one dataset the planner has not seen into another. What its joins
    read of the two datasets is its own; each vector's key reads its sample alone."""

    async def scenario(database):
        count = 500
        await a_new_dataset(database, monkeypatch, new=1)
        upload = Upload(database)
        await database.execute("INSERT INTO datasets (id, name) VALUES (21, 'crops'), (22, 'photos')")
        parents = await upload.images(count, dataset_id=22)
        crops = [{'metadata': {'parent_id': p}, 'embeddings': {'clip_obj': [1, n]}} for n, p in enumerate(parents)]
        await upload.add(crops, dataset_id=21)
        path = (await database.fetchval("SELECT current_setting('search_path')")).replace(' ', '')
        dsn = f'{os.environ["FRIDGE_TEST_POSTGRES_DSN"]}?search_path={path}'
        monkeypatch.setattr(copy_objects, 'DATABASE_URL', dsn)
        await database.execute(NOTE_LOCKS)
        await database.execute(NOTE_KEYS)
        await copy_objects.run(
            types.SimpleNamespace(src_dataset='crops', dest_dataset='photos', field='clip_obj', no_viz=True),
        )
        copied = "SELECT count(*) FROM embeddings_d22 WHERE field_name = 'clip_obj'"
        assert await database.fetchval(copied) == count
        assert await database.fetchval(READ_BY_KEYS) == count
        held = {row['whose'] for row in await database.fetch('SELECT DISTINCT whose FROM noted')}
        assert held == {'embeddings', 'embeddings_d21', 'embeddings_d22'}

    registry_database(scenario, pool_size=1)


@pytest.mark.parametrize('beside', [0, 6_000])
@pytest.mark.parametrize('writer', WRITERS)
def test_a_vector_reads_its_own_sample_while_a_table_never_analysed_grows(
    registry_database,
    monkeypatch,
    writer,
    beside,
):
    """One session writes vectors of a new installation's images as they arrive, from the first on: no plan it made
    while the table was a page long is still in use later. Also with another dataset there, past the size from which
    plans are kept. One vector a request: for many, reading so small a table once is the cheaper plan."""
    write, _ = WRITERS[writer]
    monkeypatch.setattr(embeddings, 'validate_embedding_dims', AsyncMock())

    async def scenario(database):
        upload = await without_autovacuum(database)
        async with another_session(database) as other:
            if beside:
                await images_from(other, beside, dataset_id=2, note=1_000)
            there, read = 0, {}
            for at in (1, 300, 1_000, 3_000):
                images = await images_from(other, at - there)
                there = at
                read[at] = await upload.reading(write(database, images[-1:], 'counted'))
        assert await never_seen(database)
        # At 300 images a table of a few pages is read whole by any plan.
        assert max(read[1_000], read[3_000]) <= 6, f'rows of samples read for one vector, by images: {read}'

    registry_database(scenario, pool_size=1)


@pytest.mark.parametrize('writer', [*WRITERS, 'objects'])
def test_a_session_that_comes_back_to_a_grown_table_kept_no_plan(registry_database, monkeypatch, writer):
    """A pooled session writes once while the table is a page long, and again after others have filled it past the size
    from which plans are kept."""
    write = by_objects if writer == 'objects' else WRITERS[writer][0]
    monkeypatch.setattr(embeddings, 'validate_embedding_dims', AsyncMock())

    async def scenario(database):
        upload = await without_autovacuum(database)
        async with another_session(database) as other:
            await write(database, await images_from(other, 2), 'early')
            images = (await images_from(other, 6_000, note=1_000))[-EACH:]
        assert await database.fetchval("SELECT pg_relation_size('samples')") > 5 * 1024 * 1024
        read = await upload.reading(write(database, images, 'counted'))
        assert await never_seen(database)
        assert read <= 6 * EACH, f'{read / EACH} rows of samples read for each'

    registry_database(scenario, pool_size=1)


def test_the_patch_import_reads_the_images_its_files_name(registry_database, monkeypatch):
    """Its step finds them by their paths, whatever the planner knows of the dataset."""

    async def scenario(database):
        images = await a_new_dataset(database, monkeypatch)
        found = await database.fetch('SELECT filepath FROM samples WHERE id = ANY($1::int[])', images)
        vectors = [(row['filepath'], np.ones((1, 4), np.float32)) for row in found]
        files = {f'{import_helpers.PATH}a.parquet': import_helpers.parquet(vectors, width=4, scale='1x1')}
        s3 = AsyncMock(return_value=import_helpers.FakeS3(files))
        monkeypatch.setattr(patch_import, 's3_client', s3)
        job = {
            'kind': patch_import.KIND,
            'lane': 'maintenance',
            'dataset_id': 1,
            'checkpoint': {},
            'args': {'prefix': import_helpers.PREFIX, 'scale': '1x1', 'values': 4, 'field_name': 'clip', 'info': {}},
        }
        taken: list = []

        async def step():
            taken.append(await patch_import.handler(database.pool)(job))

        read = await Upload(database).reading(step())
        assert taken[0].result['images'] == EACH and taken[0].result['unmatched'] == 0
        assert read <= 2 * EACH, f'{read} rows of samples read to find {EACH} images'

    registry_database(scenario, pool_size=1)


def test_the_health_check_names_the_function_without_its_planning():
    """In a database of its own: the check looks a function up by its name in every schema."""
    dsn, name = os.environ['FRIDGE_TEST_POSTGRES_DSN'], f'planning_{uuid4().hex[:12]}'

    async def scenario():
        admin = await asyncpg.connect(dsn)
        try:
            await admin.execute(f'CREATE DATABASE {name}')
            connection = await asyncpg.connect(dsn.rsplit('/', 1)[0] + '/' + name)
            try:
                await connection.execute(schema_check.SCHEMA_SQL.read_text())
                assert await schema_check.stale_functions(connection) == []
                await connection.execute(the_function_before())
                assert await schema_check.stale_functions(connection) == [f'{PENDING} (body differs from schema.sql)']
            finally:
                await connection.close()
        finally:
            await admin.execute(f'DROP DATABASE IF EXISTS {name} WITH (FORCE)')
            await admin.close()

    asyncio.run(scenario())
