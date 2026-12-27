"""An upload reads the rows it is about, however many samples the dataset holds and whatever the planner knows of them:
an object its own image, an image the objects that wait for it. Work is counted (rows of samples read), never time.

The state is placed by the test: autovacuum is off on samples from the start, so the planner knows only what an ANALYZE
here tells it, and the pool has one connection, so every request is of the session that saw the table empty."""

import asyncio
import os

import pytest

from backend import database as database_module
from backend import sample_ingest
from backend.routers import datasets
from backend.tests import test_field_registry_postgres as registry_helpers

registry_database = registry_helpers.registry_database
USER = registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
ROWS_READ = """SELECT seq_tup_read + idx_tup_fetch FROM pg_stat_user_tables WHERE relid = 'samples'::regclass"""
FAR = 50_000_000  # ids no test here reaches


class Upload:
    """Requests to add_samples, each with paths of its own."""

    def __init__(self, database):
        self.database, self.requests = database, 0

    async def add(self, rows, dataset_id=1):
        self.requests += 1
        samples = [{'filepath': f's3://upload/{self.requests}-{n}.jpg', **row} for n, row in enumerate(rows)]
        answer = await datasets.add_samples(dataset_id, {'samples': samples, 'on_duplicate': 'skip'}, user=USER)
        assert len(answer['ids']) == len(rows)
        return answer['ids']

    async def images(self, count, dataset_id=1):
        return await self.add([{'metadata': {'n': n}} for n in range(count)], dataset_id)

    async def objects(self, parents, dataset_id=1):
        return await self.add([{'media_type': 'object', 'metadata': {'parent_id': p}} for p in parents], dataset_id)

    async def as_the_importers(self):
        """A few images, then each one's objects in a request of its own. Returns the images."""
        images = await self.images(16)
        for image in images:
            await self.objects([image] * 3)
        return images

    async def reading(self, request):
        """The rows of samples read by the request."""
        before = await self._rows_read()
        await request
        return await self._rows_read() - before

    async def _rows_read(self):
        await self.database.execute('SELECT pg_stat_force_next_flush()')
        return await self.database.fetchval(ROWS_READ)


async def never_seen(database):
    """The planner has seen nothing of samples: neither an ANALYZE nor a VACUUM."""
    return await database.fetchval("SELECT reltuples FROM pg_class WHERE oid = 'samples'::regclass") == -1


async def without_autovacuum(database):
    await database.execute('ALTER TABLE samples SET (autovacuum_enabled = false)')
    return Upload(database)


async def column(database, *sample_ids):
    found = dict(await database.fetch('SELECT id, parent_id FROM samples WHERE id = ANY($1::int[])', sample_ids))
    return [found.get(sample_id, 'gone') for sample_id in sample_ids]


@pytest.mark.parametrize('analysed_when_small', [False, True])
def test_an_object_reads_its_own_image_alone_in_a_session_that_saw_the_table_empty(
    registry_database,
    analysed_when_small,
):
    """Two rows an object: its image, by its own trigger, and again by the key that checks it."""

    async def scenario(database):
        upload = await without_autovacuum(database)
        first = await upload.as_the_importers()
        if analysed_when_small:
            await database.execute('ANALYZE samples')
            for image in first:
                await upload.objects([image] * 3)
        for _ in range(5):
            latest = await upload.images(2000)
        parents = latest[-500:]  # far from the start of any index by dataset
        read = await upload.reading(upload.objects(parents))
        assert await never_seen(database) is not analysed_when_small
        assert read <= 2 * len(parents), f'{read} rows read for {len(parents)} objects'
        assert await database.fetchval('SELECT count(*) FROM samples WHERE parent_id = ANY($1::int[])', parents) == 500

    registry_database(scenario, pool_size=1)


@pytest.mark.parametrize('keeps_plans', [False, True])
@pytest.mark.parametrize('before', [200, 2000])
def test_an_object_of_a_dataset_the_planner_has_not_seen_reads_its_own_image_alone(
    registry_database,
    monkeypatch,
    before,
    keeps_plans,
):
    """A second dataset, uploaded after an ANALYZE that saw only the first: the statistics know nothing of it, and a
    plan made for it by its number takes it for one row. By requests of the importers' size and by large ones, on the
    session that has uploaded all along and in the first request of a new one, under the size and past it."""
    if keeps_plans:
        monkeypatch.setattr(database_module, 'KEEP_PLANS_FROM_BYTES', 0)

    async def scenario(database):
        upload = await without_autovacuum(database)
        await upload.objects(await upload.images(before, dataset_id=2), dataset_id=2)
        await database.execute('ANALYZE samples')
        await upload.as_the_importers()
        for new_session in (False, True):
            latest = await upload.images(1500)
            if new_session:
                await database.execute('SELECT pg_stat_force_next_flush()')  # or it counts as it closes, too late
                await database.pool.expire_connections()
            for parents in (latest[-7:], latest[-507:-7]):
                read = await upload.reading(upload.objects(parents))
                assert read <= 2 * len(parents), f'{read} rows read for {len(parents)} objects, {new_session=}'

    registry_database(scenario, pool_size=1)


@pytest.mark.parametrize('analysed', ['never', 'before the waiting objects came', 'now'])
def test_an_image_reads_the_objects_that_wait_for_it_alone(registry_database, analysed):
    """An insert of 500 images among 4,000 waiting objects reads one of them, to know that some wait. An object it
    links is read four times: found, written, and its image as for any object (its own trigger, and its key)."""

    async def scenario(database):
        upload = await without_autovacuum(database)
        first = await upload.as_the_importers()
        await upload.images(2000)
        await upload.objects([first[n % 16] for n in range(2000)])
        if analysed == 'before the waiting objects came':
            await database.execute('ANALYZE samples')
        await upload.objects([FAR + n for n in range(4000)])
        if analysed == 'now':
            await database.execute('ANALYZE samples')
        read = await upload.reading(upload.images(500))
        assert read <= 1, f'{read} rows read for 500 images that link nothing'

        last = await database.fetchval('SELECT last_value FROM samples_id_seq')
        awaited = [last + 201 + n for n in range(100)]
        waiting = await upload.objects(awaited * 2)
        made: list = []

        async def arrive():
            made.extend(await upload.images(500))

        read = await upload.reading(arrive())
        assert made[:100] == awaited
        assert read <= 4 * 200 + 1, f'{read} rows read for 500 images that link 200 objects'
        assert await column(database, *waiting) == awaited * 2
        assert await never_seen(database) is (analysed == 'never')

    registry_database(scenario, pool_size=1)


@pytest.mark.parametrize('random_page_cost', ['4', '1.1'])
def test_images_with_nothing_waiting_read_no_sample(registry_database, random_page_cost):
    """An analysed table where most samples are objects and many samples have no image: the planner takes the two for
    independent and guesses that thousands of objects wait. The insert still learns that none does without reading a
    sample, from a table that never had one waiting and from one where thousands did. 1.1 is the production setting."""

    async def scenario(database):
        await database.execute(f'SET random_page_cost = {random_page_cost}')  # the pool's one connection, closed after
        upload = await without_autovacuum(database)
        images = await upload.images(2000)
        await upload.objects([images[n % 2000] for n in range(4000)])
        await database.execute('ANALYZE samples')
        assert await upload.reading(upload.images(500)) == 0

        last = await database.fetchval('SELECT last_value FROM samples_id_seq')
        waiting = await upload.objects([last + 2001 + n % 500 for n in range(2000)])
        await upload.images(500)
        assert None not in await column(database, *waiting)
        await database.execute('ANALYZE samples')
        assert await upload.reading(upload.images(500)) == 0

    registry_database(scenario, pool_size=1)


METADATA = {
    'narrow': "'{}'",
    'wide': """jsonb_build_object('note', (SELECT string_agg(md5(random()::text || g || n), '')
                                         FROM generate_series(1, 55) n))""",
}


@pytest.mark.parametrize('metadata', METADATA)
@pytest.mark.parametrize('analysed', [False, True])
def test_a_plan_kept_just_past_the_size_finds_the_image(registry_database, metadata, analysed):
    """A session that saw the table empty and begins to keep its plans as soon as it may (KEEP_PLANS_FROM_BYTES) keeps
    ones that read an object's image alone: with short rows, and with rows as long as they get in the table's own file
    (some 2 kB)."""
    step, rows_a_page = (500, range(30, 80)) if metadata == 'narrow' else (50, range(3, 6))

    async def scenario(database):
        upload = await without_autovacuum(database)
        size = added = 0
        while size < database_module.KEEP_PLANS_FROM_BYTES:
            await database.execute(
                f"""INSERT INTO samples (dataset_id, filepath, media_type, metadata)
                    SELECT 1, 's3://fill/' || ($1::int + g) || '.jpg', 'image', {METADATA[metadata]}
                      FROM generate_series(1, {step}) g""",
                added,
            )
            added += step
            size = await database.fetchval("SELECT pg_relation_size('samples')")
        assert size < 1.1 * database_module.KEEP_PLANS_FROM_BYTES
        assert added * 8192 // size in rows_a_page, f'{added} rows in {size} bytes'
        if analysed:
            await database.execute('ANALYZE samples')
        images = [row['id'] for row in await database.fetch('SELECT id FROM samples ORDER BY id DESC LIMIT 20')]
        await upload.objects(images)
        read = await upload.reading(upload.objects(images * 5))
        assert await database.fetchval('SHOW plan_cache_mode') == 'force_custom_plan'  # the insert's setting ended
        assert read <= 2 * 100, f'{read} rows read for 100 objects at {added} samples'

    registry_database(scenario, pool_size=1)


def test_the_planning_is_set_for_each_insert_alone(registry_database, monkeypatch):
    """Between a setting and its end only that insert is sent, each chunk of 500 samples and the vectors, and while
    samples is small DISCARD PLANS on both sides of it; past the size nothing beside the setting. Both are planned for
    any values every time, and after each the planning is what the transaction had before."""
    monkeypatch.setattr(database_module, 'KEEP_PLANS_FROM_BYTES', 64 * 8192)
    short = {
        'DISCARD PLANS': 'let go',
        database_module.PLAN_FOR_ANY_VALUES: 'any values',
        database_module.PLAN_AS_BEFORE: 'as before',
    }
    original = sample_ingest.insert_samples

    async def scenario(database):
        upload = await without_autovacuum(database)
        sent: list = []
        after: list = []
        async with database.pool.acquire() as connection:
            connection.add_query_logger(lambda record: sent.append(record.query))

        async def in_a_transaction_that_plans_its_own_way(connection, *args, **kwargs):
            await connection.execute('SET LOCAL plan_cache_mode = auto')
            sent.clear()
            answer = await original(connection, *args, **kwargs)
            after.append(await connection.fetchval('SHOW plan_cache_mode'))
            return answer

        monkeypatch.setattr(datasets, 'insert_samples', in_a_transaction_that_plans_its_own_way)

        async def around_the_inserts(rows):
            """What is sent from each setting to its end, by its first three words."""
            spans: list = []
            inside = False
            await upload.add([{'metadata': {'n': n}, 'embeddings': {'clip': [1, n]}} for n in range(rows)])
            for name in (short.get(query) or ' '.join(query.split()[:3]) for query in sent):
                if name in ('any values', 'as before'):
                    assert inside == (name == 'as before'), sent
                    inside = not inside
                    spans += [[]] if inside else []
                elif inside:
                    spans[-1].append(name)
                else:
                    assert name != 'let go', sent
            assert not inside
            return spans

        samples, vectors = 'INSERT INTO samples', 'INSERT INTO embeddings'
        small = [['let go', samples, 'let go']] * 3 + [['let go', *[vectors] * 3, 'let go']]
        assert await around_the_inserts(1500) == small
        await upload.images(3000)
        assert await database.fetchval("SELECT pg_relation_size('samples')") > database_module.KEEP_PLANS_FROM_BYTES
        assert await around_the_inserts(1500) == [[samples]] * 3 + [[vectors] * 3]
        assert after == ['auto'] * 3
        assert await database.fetchval('SHOW plan_cache_mode') == 'force_custom_plan'
        plans = """SELECT sum(generic_plans)::int AS "for any", sum(custom_plans)::int AS "for its values"
                     FROM pg_prepared_statements WHERE ltrim(statement, E' \\n') LIKE $1"""
        assert dict(await database.fetchrow(plans, samples + '%')) == {'for any': 12, 'for its values': 0}
        assert dict(await database.fetchrow(plans, vectors + '%')) == {'for any': 6, 'for its values': 0}

    registry_database(scenario, pool_size=1)


def test_a_waiting_object_another_session_changes_meanwhile_fails_nothing(registry_database):
    """The image's insert finds the objects that wait, then waits for a session that is changing them. Each is written
    as it is once that session is done: linked if it still names the image, left alone if it has an image by then."""

    async def scenario(database):
        upload = Upload(database)
        (other,) = await upload.images(1)
        coming = await database.fetchval('SELECT last_value FROM samples_id_seq') + 7
        kept, junk, too_long, nowhere, relinked, deleted = waiting = await upload.objects([coming] * 6)
        assert await column(database, *waiting) == [None] * 6
        row_version = 'SELECT xmin::text FROM samples WHERE id = $1'
        async with database.pool.acquire() as changing:
            async with changing.transaction():
                set_metadata = 'UPDATE samples SET metadata = metadata || $2 WHERE id = $1'
                await changing.execute(set_metadata, kept, {'label': 'weed'})
                await changing.execute(set_metadata, junk, {'parent_id': 'abc'})
                await changing.execute(set_metadata, too_long, {'parent_id': 99_999_999_999})
                await changing.execute(set_metadata, nowhere, {'parent_id': FAR})
                await changing.execute(set_metadata, relinked, {'parent_id': other})
                await changing.execute('DELETE FROM samples WHERE id = $1', deleted)
                written_by_it = await changing.fetchval(row_version, relinked)
                arriving = asyncio.create_task(upload.images(1))
                async with asyncio.timeout(60):  # only a ceiling: it ends when the insert waits for a sample's row
                    while not await changing.fetchval(
                        "SELECT count(*) FROM pg_locks WHERE locktype = 'tuple' AND relation = 'samples'::regclass",
                    ):
                        assert not arriving.done(), arriving.result()
                        await asyncio.sleep(0.01)
        assert await arriving == [coming]
        assert await column(database, *waiting) == [coming, None, None, None, other, 'gone']
        assert await database.fetchval(row_version, relinked) == written_by_it  # not written again

    registry_database(scenario)


def test_the_image_s_id_is_what_is_written_not_left_to_the_object_s_own_trigger(registry_database):
    async def scenario(database):
        upload = Upload(database)
        await upload.images(1)
        coming = await database.fetchval('SELECT last_value FROM samples_id_seq') + 4
        waiting = await upload.objects([coming, f'000{coming}', coming + 1])
        await database.execute('ALTER TABLE samples DISABLE TRIGGER trg_samples_parent_update')
        assert await upload.images(1) == [coming]
        assert await column(database, *waiting) == [coming, coming, None]

    registry_database(scenario)


def test_one_insert_links_the_objects_of_each_of_its_datasets(registry_database):
    """A statement can insert images of several datasets (a script's): each links its own objects, those the same
    statement writes before their image among them, and none of another dataset that name its id."""

    async def scenario(database):
        upload = Upload(database)
        one, stranger = await upload.objects([700_001, 700_002])
        two = (await upload.objects([700_002], dataset_id=2))[0]
        await database.execute(
            """INSERT INTO samples (id, dataset_id, filepath, media_type, metadata) VALUES
               (600001, 2, 's3://both/o.jpg', 'object', '{"parent_id": "700002"}'),
               (700001, 1, 's3://both/1.jpg', 'image', '{}'),
               (700002, 2, 's3://both/2.jpg', 'image', '{}')""",
        )
        assert await column(database, one, stranger, two, 600_001) == [700_001, None, 700_002, 700_002]

    registry_database(scenario)
