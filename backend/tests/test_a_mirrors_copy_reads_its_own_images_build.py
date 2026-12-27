"""A mirror's first copy of a dataset with objects reads each object's own image, however large the mirror is by then,
in an installation whose planner knows another dataset and not this one. Work, plans and locks are looked at, never
time. Autovacuum is off on samples, and the copy is one session's, step by step, as a sync job's."""

import os
import re
from collections import Counter
from contextlib import asynccontextmanager

import pytest

from backend import follower_sync
from backend.database import planned_for_any_values
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_upload_reads_its_own_rows_build import without_autovacuum

registry_database = registry_helpers.registry_database
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
OBJECTS = 2  # an image
SIZES = (400, 2_000)  # images
# The two statements that look images up: what says which each is.
STATEMENTS = {'the insert': 'INSERT INTO samples', 'the linking': 'FROM mirror_samples c'}
READ = """SELECT relname, seq_tup_read + idx_tup_fetch FROM pg_stat_xact_user_tables
           WHERE relid IN ('samples'::regclass, 'mirror_samples'::regclass)"""
# The plan of a statement with $1 in it: sent as it is, the driver would ask for the values.
PLAN = """CREATE FUNCTION plan_for_any_values(query TEXT) RETURNS SETOF TEXT AS $f$
          BEGIN RETURN QUERY EXECUTE 'EXPLAIN (GENERIC_PLAN) ' || query; END;
          $f$ LANGUAGE plpgsql"""
LOCKED = r"""SELECT DISTINCT t.relname FROM pg_locks l JOIN pg_class t ON t.oid = l.relation
              WHERE l.pid = pg_backend_pid() AND t.relname ~ '^embeddings(_d[0-9]+)?$'"""
# The parent key as schema.sql has it, and as it was until 0050: an object's image was looked up by its dataset as well.
KEY = """SELECT pg_get_constraintdef(oid) FROM pg_constraint
           WHERE conname = 'samples_parent_fkey' AND conrelid = 'samples'::regclass"""
KEY_BEFORE = 'FOREIGN KEY (dataset_id, parent_id) REFERENCES samples (dataset_id, id) ON DELETE CASCADE'


class Watched:
    """A connection that counts what each of the two statements reads of each table, and keeps the plan it has for any
    values."""

    def __init__(self, connection):
        self.connection = connection
        self.read: Counter[tuple[str, str]] = Counter()
        self.plans: list[str] = []

    def __getattr__(self, name):
        return getattr(self.connection, name)

    async def rows_read(self):
        return Counter(dict(await self.connection.fetch(READ)))

    async def execute(self, query, *args, **kwargs):
        name = next((name for name, words in STATEMENTS.items() if words in query), None)
        if name is None:
            return await self.connection.execute(query, *args, **kwargs)
        if name == 'the insert':
            plan = await self.connection.fetch('SELECT * FROM plan_for_any_values($1)', query)
            self.plans.append('\n'.join(line for (line,) in plan))
        before = await self.rows_read()
        done = await self.connection.execute(query, *args, **kwargs)
        for table, rows in (await self.rows_read() - before).items():
            self.read[name, table] += rows
        return done


def of_the_primary(images, order):
    """The primary's samples by id: all images and then their objects, or each image followed by its own."""
    at = '2026-01-01T00:00:00+00:00'

    def one(origin, media_type, metadata):
        made = {'id': origin, 'filepath': f's3://primary/{origin}', 'media_type': media_type, 'tags': []}
        nothing = {'lon': None, 'lat': None, 'heading': None}
        return {**made, **nothing, 'metadata': metadata, 'created_at': at, 'last_modified_at': at}

    samples = []
    for n in range(images):
        first = order == 'images first'
        image = n + 1 if first else n * (OBJECTS + 1) + 1
        samples.append(one(image, 'image', {'n': n}))
        for k in range(1, OBJECTS + 1):
            samples.append(one(images + n * OBJECTS + k if first else image + k, 'object', {'parent_id': image}))
    return sorted(samples, key=lambda sample: sample['id'])


@asynccontextmanager
async def as_the_session_plans(connection, table):
    yield


async def copied(database, dataset_id, samples):
    """The mirror's copy of these samples, a transaction for each step's blocks. What its statements read in all, their
    plans, and which partitions of embeddings a step locked."""
    block = follower_sync.BLOCK
    blocks = sorted({sample['id'] // block for sample in samples})
    locked = set()
    await database.execute(
        'INSERT INTO mirrors (dataset_id, origin_dataset_id, feed_cursor) VALUES ($1, 7, 0)',
        dataset_id,
    )
    async with database.pool.acquire() as connection:
        watched = Watched(connection)
        for start in range(0, len(blocks), follower_sync.COPY_BLOCKS):
            now = blocks[start : start + follower_sync.COPY_BLOCKS]
            data = {'array_fields': [], 'samples': [one for one in samples if one['id'] // block in now]}
            async with connection.transaction():
                await follower_sync.begin_mirror_write(connection, dataset_id)
                await follower_sync.write_samples(watched, dataset_id, now, data)
                locked |= {row['relname'] for row in await connection.fetch(LOCKED)}
    return watched, locked


async def with_the_key(database, definition):
    await database.execute(
        f'ALTER TABLE samples DROP CONSTRAINT samples_parent_fkey, ADD CONSTRAINT samples_parent_fkey {definition}',
    )


@pytest.mark.parametrize('order', ['images first', 'each image with its objects'])
def test_a_mirrors_copy_reads_each_objects_own_image(registry_database, monkeypatch, order):
    monkeypatch.setattr(follower_sync, 'BLOCK', 256)

    async def scenario(database):
        await without_autovacuum(database)
        async with registry_helpers.bulk_setup(database) as connection:
            await connection.execute(
                """INSERT INTO samples (dataset_id, filepath, media_type, metadata)
                   SELECT 2, 's3://seen/' || g || '.jpg', 'image', '{"n": 1}' FROM generate_series(1, 40000) g""",
            )
        await database.execute('ANALYZE samples')
        await database.execute(PLAN)
        key = await database.fetchval(KEY)
        await database.execute("INSERT INTO datasets (id, name) SELECT g, 'copy-' || g FROM generate_series(11, 14) g")
        an_object = {}
        for dataset_id, images in zip((11, 12), SIZES):
            samples = of_the_primary(images, order)
            now, locked = await copied(database, dataset_id, samples)
            linked = await database.fetchval(
                """SELECT count(*) FROM samples o JOIN samples i ON i.id = o.parent_id AND i.dataset_id = $1
                    WHERE o.dataset_id = $1 AND o.metadata->'parent_id' = to_jsonb(i.id)""",
                dataset_id,
            )
            assert linked == images * OBJECTS
            of_samples = sum(rows for (_, table), rows in now.read.items() if table == 'samples')
            an_object[images] = of_samples / (images * OBJECTS)
            # What was inserted is joined back to what was given by hashing, whatever number the planner expects.
            for plan in now.plans:
                assert re.search(r'Hash Cond: \((inserted|fresh)\.filepath = (inserted|fresh)\.filepath\)', plan), plan

            # Planned as the session plans, with the key of before: the joins' own table was read no less, the same
            # partitions were locked, and the count of samples shows the square, as it would if a look-up by the
            # dataset came back.
            await with_the_key(database, KEY_BEFORE)
            monkeypatch.setattr(follower_sync, 'planned_for_any_values', as_the_session_plans)
            before, locked_before = await copied(database, dataset_id + 2, samples)
            monkeypatch.setattr(follower_sync, 'planned_for_any_values', planned_for_any_values)
            await with_the_key(database, key)
            for name in STATEMENTS:
                rows, was = now.read[name, 'mirror_samples'], before.read[name, 'mirror_samples']
                assert rows <= was + len(samples), f'{name} read {rows} rows of mirror_samples, {was} before'
            assert sum(rows for (_, table), rows in before.read.items() if table == 'samples') > 20 * of_samples
            assert locked == locked_before
        # The lookup, the key to the image, mirror_samples' own key, and the object itself where it is linked after.
        assert max(an_object.values()) <= 5, f'rows of samples read an object, by images: {an_object}'

    registry_database(scenario, pool_size=1)
