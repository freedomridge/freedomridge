"""A bulk job's unit is sized by the rows it writes: how many of its candidates it takes and what reading that costs,
the size its checkpoint keeps, when the size grows, and the error of a job stopped by one image too large for a unit."""

import asyncio
import json
import os

import asyncpg
import pytest

from backend import bulk_jobs, job_queue
from backend.routers import datasets
from backend.tests import test_bulk_jobs
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_bulk_rereview import run_cleanup
from backend.tests.test_field_kinds_readers import KITE, kite
from backend.tests.test_job_runner import make_worker

registry_database = registry_helpers.registry_database  # what `bounded` runs on
USER = registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
IMAGES = {'field': 'media_type', 'operator': '!=', 'value': 'object'}
CORN = {'logic': 'AND', 'filters': [IMAGES, {'field': 'crop', 'operator': '=', 'value': 'corn'}]}
RARE = {'field': 'label', 'operator': '=', 'value': 'rare'}
OUT_OF_TIME = 'Operation exceeded its database time budget; retry this operation'


@pytest.fixture
def bounded(registry_database):
    """The test database, each scenario on it with a ceiling: a job that never ends fails its test, not the run."""

    def run(scenario):
        async def scenario_in_time(database):
            async with asyncio.timeout(120):
                await scenario(database)

        registry_database(scenario_in_time)

    return run


async def fill(database, objects, soy=()):
    """Images 1, 2, ... with so many objects each. The images named in `soy` are of that crop, which CORN leaves out."""
    async with registry_helpers.bulk_setup(database) as connection:
        await connection.execute(
            """INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
               SELECT i, 1, 'image-' || i, 'image',
                      jsonb_build_object('crop', CASE WHEN i = ANY($2::int[]) THEN 'soy' ELSE 'corn' END)
                 FROM generate_series(1, $1::int) i""",
            len(objects),
            list(soy),
        )
        await connection.execute(
            """INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
               SELECT 1000 * i + k, 1, 'object-' || i || '-' || k, 'object',
                      jsonb_build_object('parent_id', i, 'label', 'rare')
                 FROM unnest($1::int[]) WITH ORDINALITY t(n, i), generate_series(1, n) k""",
            objects,
        )
        await connection.execute("SELECT setval('samples_id_seq', 10000000)")


async def ask(**target):
    """A bulk delete's job id."""
    return test_bulk_jobs.submitted(await datasets.bulk_delete_samples(1, datasets.BulkTargetRequest(**target), USER))


async def claimed(database, **kept):
    """The queued job, claimed, with this in its checkpoint."""
    await database.execute('UPDATE jobs SET checkpoint = checkpoint || $1::jsonb', kept)
    return await test_bulk_jobs.claim(database)


class Clock:
    """The bulk job's clock: a unit takes the time a test says, whatever the machine does."""

    now = 0.0

    def monotonic(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(bulk_jobs, 'time', clock)
    return clock


async def unit(database, job, clock, took=0.0, failures=0):
    """One unit that takes `took` seconds, after so many failed ones: the job, and how many samples are gone."""
    before = await database.fetchval('SELECT count(*) FROM samples')
    outcome = await bulk_jobs.handler(database.pool)({**job, 'failures': failures})
    clock.now += took
    job = await job_queue.publish_step(
        database.pool,
        job['id'],
        job['lease_token'],
        checkpoint=outcome.checkpoint,
        done=outcome.done,
        result=outcome.result,
        finished=outcome.finished,
        publisher=outcome.publish,
    )
    return job, before - await database.fetchval('SELECT count(*) FROM samples')


def sizes(job):
    return job['checkpoint']['size'], job['checkpoint']['window']


# What a unit takes, and what reading it costs.


def test_a_unit_takes_images_until_the_next_would_pass_its_size_and_at_least_one(bounded, monkeypatch, clock):
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 10)

    async def scenario(database):
        await fill(database, [3, 4, 5, 20, 0, 0])
        await ask(filters=IMAGES)
        job, gone = await claimed(database), []
        while job['state'] == 'running':
            job, rows = await unit(database, job, clock)
            gone.append(rows)
        assert [rows for rows in gone if rows] == [4 + 5, 6, 21, 2]
        assert job['result'] == {'deleted_count': 6, 'objects_deleted': 32}

    bounded(scenario)


def test_an_image_the_filter_leaves_out_takes_no_room_in_a_unit(bounded, monkeypatch, clock):
    """Its 50 objects would fill the unit, and the read of the candidates' objects ends within them."""
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 10)

    async def scenario(database):
        await fill(database, [3, 50, 5], soy=[2])
        await ask(filters=CORN)
        job, rows = await unit(database, await claimed(database), clock)
        assert rows == 4 + 6
        assert [row['id'] for row in await database.fetch('SELECT id FROM samples ORDER BY id LIMIT 2')] == [2, 2001]

    bounded(scenario)


def test_what_sizing_a_unit_reads(bounded, monkeypatch, clock):
    """What is read before a unit beside its candidates, by name. What the unit itself sends is not counted here."""
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 10)
    objects, choice = 'the objects of these images', 'those of the candidates the filter selects'
    read: list[str] = []
    original = asyncpg.Connection.fetch

    async def fetch(self, query, *args, **options):
        if 'FROM samples' in query or 'FROM next_sample_ids(' in query:  # the walk to the candidates is a function
            read.append(objects if query.startswith('SELECT parent_id') else choice)
        return await original(self, query, *args, **options)

    async def reads(database, job, **kept):
        read.clear()
        await bulk_jobs.handler(database.pool)({**job, 'checkpoint': kept})
        return read[1:]  # without the first, the candidates themselves

    async def scenario(database):
        await fill(database, [0] * 10 + [9, 9, 9], soy=[13])
        await ask(filters=CORN)
        job = await claimed(database)
        monkeypatch.setattr(asyncpg.Connection, 'fetch', fetch)
        everything = {key: value for key, value in job['args'].items() if 'kinds' not in key}
        everything.update(predicate='TRUE', typed_predicate_args=bulk_jobs._freeze_value([]))
        edit = {**job, 'args': {**job['args'], 'operation': 'tag'}}
        found = {
            'ten images without objects': await reads(database, job),
            'two images that do not fit together': await reads(database, {**job, 'args': everything}, cursor=11),
            'the same, one of them left out by the filter': await reads(database, job, cursor=11),
            'an edit at the full size': await reads(database, edit),
            'an edit at a smaller size': await reads(database, edit, size=4, window=10),
        }
        assert found == {
            'ten images without objects': [objects],
            'two images that do not fit together': [objects, choice],
            'the same, one of them left out by the filter': [objects, choice, objects],
            'an edit at the full size': [],
            'an edit at a smaller size': [choice],
        }

    bounded(scenario)


def test_a_filter_compiled_before_a_field_s_first_value_is_asked_again_while_the_unit_is_sized(
    bounded,
    monkeypatch,
):
    """`label` was never seen on images when the job was asked for, so its first predicate skips them; an image has one
    now, and the predicate is refused (backend/field_kinds.py). The read before the unit takes the second one."""

    async def scenario(database):
        rows, _ = await kite(database, monkeypatch, 'stale')
        await ask(filters=KITE)
        job = await claimed(database, size=1, window=1000)
        assert 'kinds_predicate' in job['args']
        job = await test_bulk_jobs.finish(database, job)
        assert job['result']['deleted_count'] == 1
        assert await database.fetchval('SELECT count(*) FROM samples WHERE id = $1', rows['blue']) == 0

    bounded(scenario)


# An object whose image comes later in the job.

EITHER = {
    'logic': 'OR',
    'filters': [{'field': '__cg', 'operator': 'has_matching_object', 'value': RARE}, RARE],
}


def without(what, *others):
    """The images with no such object, or the rare objects (or `others`)."""
    has = {'field': '__cg', 'operator': 'has_matching_object', 'value': what}
    images = {'logic': 'AND', 'filters': [IMAGES, {'logic': 'NOT', 'filters': [has]}]}
    return {'logic': 'OR', 'filters': [images, RARE, *others]}


NONE_RARE = without(RARE)
NO_OBJECTS = without({'field': 'media_type', 'operator': '=', 'value': 'object'})


async def mixed(database):
    """Images 10, 20, 30 and 40. Objects of 10 on both sides of it (3 and 12 rare, 4 not), of 20 (15, not rare), and of
    30 (25 rare, 26 not) and 40 (35 rare), all before them."""
    samples = [(10, None, ''), (20, None, ''), (30, None, ''), (40, None, ''), (3, 10, 'rare'), (4, 10, 'weed')]
    samples += [(12, 10, 'rare'), (15, 20, 'weed'), (25, 30, 'rare'), (26, 30, 'weed'), (35, 40, 'rare')]
    await place(database, samples)


async def place(database, samples):
    for sample_id, image, label in samples:
        await database.execute(
            'INSERT INTO samples (id, dataset_id, filepath, media_type, metadata) VALUES ($1, 1, $2, $3, $4)',
            sample_id,
            f'mixed-{sample_id}',
            'object' if image else 'image',
            {'parent_id': image, 'label': label} if image else {},
        )


async def remaining(database):
    return [row['id'] for row in await database.fetch('SELECT id FROM samples ORDER BY id')]


@pytest.mark.parametrize('size', [1, 4, 1000])
@pytest.mark.parametrize(
    ('target', 'left', 'counts'),
    [
        ({'filters': EITHER}, [15, 20], (7, 2)),  # 10, 30, 40 and the rare 3, 12, 25, 35; with them 4 and 26
        ({'filters': EITHER, 'excluded_ids': [10]}, [4, 10, 15, 20], (6, 1)),  # 10 stays, its rare objects go
        ({'sample_ids': [3, 10, 15]}, [20, 25, 26, 30, 35, 40], (3, 2)),  # 3 with its image, 15 without; 4, 12 with 10
        ({'filters': RARE}, [4, 10, 15, 20, 26, 30, 40], (4, 0)),
        ({'filters': NONE_RARE}, [4, 10, 26, 30, 40], (5, 1)),  # 20 and the rare ones; with 20 its 15
        ({'filters': NO_OBJECTS}, [4, 10, 15, 20, 26, 30, 40], (4, 0)),  # the rare ones: every image had an object
    ],
)
def test_a_delete_takes_the_same_rows_at_any_unit_size(bounded, monkeypatch, size, target, left, counts):
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', size)

    async def scenario(database):
        await mixed(database)
        await ask(**target)
        job = await test_bulk_jobs.finish(database)
        assert await remaining(database) == left
        assert (job['result']['deleted_count'], job['result']['objects_deleted']) == counts
        assert await database.fetchval('SELECT count(*) FROM bulk_job_targets') == 0

    bounded(scenario)


def test_an_image_left_to_stay_is_left_by_every_later_unit(bounded, monkeypatch):
    """Image 60 has a rare object, so it stays. Without it, it would match when the unit of its other selected object
    asks, and that object would wait for a unit that never takes the image."""
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 1)

    async def scenario(database):
        await place(database, [(60, None, ''), (51, 60, 'rare'), (52, 60, 'tree')])
        await ask(filters=without(RARE, {'field': 'label', 'operator': '=', 'value': 'tree'}))
        job = await test_bulk_jobs.finish(database)
        assert await remaining(database) == [60]
        assert (job['result']['deleted_count'], job['result']['objects_deleted']) == (2, 0)

    bounded(scenario)


# A delete by such a filter that a release from before began unit by unit, which `cursor` in its checkpoint says, writes
# down the images it leaves (docs/architecture/JOBS.md). A new one decides first (test_bulk_decided_once_build.py).


async def spared(database):
    rows = await database.fetch('SELECT sample_id FROM bulk_job_targets ORDER BY sample_id')
    mark = await database.fetchval("SELECT checkpoint -> 'spared' FROM jobs")
    return [row['sample_id'] for row in rows], mark


@pytest.mark.parametrize('end', ['resumed', 'discarded'])
def test_the_images_left_to_stay_are_kept_as_long_as_the_job_can_go_on(bounded, monkeypatch, clock, end):
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 1)

    async def scenario(database):
        await mixed(database)
        job_id = await ask(filters=NONE_RARE)
        job, rows = await unit(database, await claimed(database, cursor=0), clock)
        assert (rows, await spared(database)) == (1, ([10], True))
        await database.execute(
            "UPDATE jobs SET state = 'failed', failures = 5, lease_token = NULL, lease_expires_at = NULL, "
            'finished_at = NOW()',
        )
        if end == 'discarded':
            await bulk_jobs.discard(database.pool, job_id, {**USER, 'username': 'admin'})
            assert await run_cleanup(database) == 1
        else:
            await bulk_jobs.resume(database.pool, job_id)
            assert await spared(database) == ([10], True)
            await test_bulk_jobs.finish(database)
            assert await remaining(database) == [4, 10, 26, 30, 40]
        assert (await spared(database))[0] == []

    bounded(scenario)


@pytest.mark.parametrize('case', ['undone after its work', 'its lease gone at the end', 'committed, its runner lost'])
def test_the_images_left_to_stay_and_the_mark_that_there_are_some_commit_together(bounded, monkeypatch, clock, case):
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 1)

    async def scenario(database):
        await mixed(database)
        await ask(filters=NONE_RARE)
        job = await claimed(database, cursor=0)
        lost = "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second'"
        if case == 'committed, its runner lost':
            await unit(database, job, clock)
            assert await spared(database) == ([10], True)
            await database.execute(lost + ', retry_seconds = 0.001')
        else:
            outcome = await bulk_jobs.handler(database.pool)(job)

            async def fails(connection):
                await outcome.publish(connection)
                assert await connection.fetchval('SELECT count(*) FROM bulk_job_targets') == 1
                if case == 'undone after its work':
                    raise ConnectionError('placed by the test')
                await connection.execute(lost)

            with pytest.raises((ConnectionError, job_queue.LeaseLost)):
                await job_queue.publish_step(
                    database.pool,
                    job['id'],
                    job['lease_token'],
                    checkpoint=outcome.checkpoint,
                    publisher=fails,
                )
            assert outcome.checkpoint['spared'] is True
            assert await spared(database) == ([], None)
            await database.execute(lost + ', retry_seconds = 0.001')
        # The next runner: its claim ends the lost lease, and goes on from what was committed.
        job = await test_bulk_jobs.claim(database) or await test_bulk_jobs.claim(database)
        job = await test_bulk_jobs.finish(database, job)
        assert await remaining(database) == [4, 10, 26, 30, 40]
        assert (job['result']['deleted_count'], job['result']['objects_deleted']) == (5, 1)

    bounded(scenario)


def test_a_unit_of_images_left_to_stay_passes_them_and_leaves_the_size(bounded, monkeypatch, clock):
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 64)

    async def scenario(database):
        images = range(101, 109)
        await place(database, [(i, None, '') for i in images] + [(i - 100, i, 'rare') for i in images])
        await ask(filters=NONE_RARE)
        job, rows = await unit(database, await claimed(database, size=8, window=8, cursor=0), clock, took=3)
        assert (rows, (await spared(database))[0]) == (8, list(images))
        job, rows = await unit(database, job, clock)
        assert (rows, job['checkpoint']['cursor'], job['failures']) == (0, 108, 0)
        assert sizes(job) == (8, 16)

    bounded(scenario)


def test_a_delete_cancelled_between_an_object_s_unit_and_its_image_s_leaves_both(bounded, monkeypatch, clock):
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 1)

    async def scenario(database):
        await mixed(database)
        job_id = await ask(filters=EITHER)
        job, _ = await unit(database, await claimed(database), clock)  # finds the samples
        job, _ = await unit(database, job, clock)
        assert job['checkpoint']['cursor'] == 3
        await job_queue.cancel_job(database.pool, job_id)
        job, _ = await unit(database, job, clock)
        assert job['state'] == 'cancelled'
        assert await remaining(database) == [3, 4, 10, 12, 15, 20, 25, 26, 30, 35, 40]
        await bulk_jobs.resume(database.pool, job_id)
        job = await test_bulk_jobs.finish(database)
        assert await remaining(database) == [15, 20]
        assert (job['result']['deleted_count'], job['result']['objects_deleted']) == (7, 2)

    bounded(scenario)


def test_only_a_unit_with_objects_before_their_images_asks_about_the_images(bounded, monkeypatch, clock):
    asked: list = []
    kept: list = []
    original, execute = asyncpg.Connection.fetch, asyncpg.Connection.execute

    async def writes(self, query, *args, **options):
        if 'INSERT INTO bulk_job_targets' in query:
            kept.append(args[-1])
        return await execute(self, query, *args, **options)

    async def fetch(self, query, *args, **options):
        assert kept or 'EXISTS (SELECT 1 FROM bulk_job_targets' not in query
        if ' AND id <= ' in query:  # targeted(): those of these samples the job deletes itself
            asked.append(sorted(args[-2]))
        return await original(self, query, *args, **options)

    monkeypatch.setattr(asyncpg.Connection, 'fetch', fetch)
    monkeypatch.setattr(asyncpg.Connection, 'execute', writes)

    async def scenario(database):
        await fill(database, [3, 3])  # images 1 and 2, their objects after them
        await ask(filters=RARE)
        job, rows = await unit(database, await claimed(database), clock)
        assert (rows, asked, kept) == (6, [], [])
        await test_bulk_jobs.finish(database, job)
        await mixed(database)
        await ask(filters=RARE)
        job, rows = await unit(database, await claimed(database, window=4), clock)
        assert (rows, asked, kept) == (1, [[10]], [])  # object 3, whose image the job doesn't delete

    bounded(scenario)


# The size the checkpoint keeps.


def test_a_job_from_before_the_size_was_kept_goes_on_at_the_full_size(bounded, clock):
    async def scenario(database):
        await fill(database, [0] * 5)
        await ask(filters=IMAGES)
        job, rows = await unit(database, await claimed(database, cursor=2, examined=2, affected=0), clock)
        assert rows == 3 and sizes(job) == (1000, 1000)
        assert job['checkpoint']['examined'] == 5

    bounded(scenario)


def test_a_failed_unit_halves_both_numbers_and_the_next_starts_from_there(bounded, clock):
    async def scenario(database):
        await fill(database, [0] * 100)
        await ask(filters=IMAGES)
        job = await claimed(database, size=32, window=80)
        job, rows = await unit(database, job, clock, took=3, failures=3)
        assert (rows, sizes(job), job['failures']) == (4, (4, 10), 0)
        job, rows = await unit(database, job, clock, took=3)
        assert (rows, sizes(job)) == (4, (4, 10))
        job, rows = await unit(database, job, clock, took=3, failures=30)
        assert (rows, sizes(job)) == (1, (1, 1))

    bounded(scenario)


@pytest.mark.parametrize('kept', [{'cursor': 2, 'examined': 2}, {'cursor': 2, 'examined': 2, 'size': 1000}])
def test_resume_goes_on_at_the_next_halving_also_for_a_job_that_kept_no_size(bounded, clock, kept):
    async def scenario(database):
        await fill(database, [0] * 60)
        job_id = await ask(filters=IMAGES)
        await database.execute(
            "UPDATE jobs SET state = 'failed', failures = 5, finished_at = NOW(), checkpoint = $1",
            kept,
        )
        await bulk_jobs.resume(database.pool, job_id)
        job = await test_bulk_jobs.claim(database)
        assert (job['failures'], job['checkpoint']) == (0, {**kept, 'size': 31, 'window': 31})
        job, rows = await unit(database, job, clock, took=3)
        assert (rows, sizes(job)) == (31, (31, 31))

    bounded(scenario)


def test_a_job_that_ends_with_small_units_drops_its_targets_in_full_ones(bounded, monkeypatch, clock):
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 10)

    async def scenario(database):
        await fill(database, [0] * 30)
        await ask(sample_ids=list(range(1, 31)))
        job, left = await claimed(database, size=1, window=1), []
        while job['state'] == 'running':
            job, _ = await unit(database, job, clock, took=3)
            left.append(await database.fetchval('SELECT count(*) FROM bulk_job_targets'))
        assert left == [30] * 30 + [30] + [20, 10, 0, 0]  # the units, the field no sample holds any more, the targets

    bounded(scenario)


# When the size grows.


@pytest.mark.parametrize(
    ('took', 'soy', 'kept', 'expected'),
    [
        (1.2, [], (8, 8), (16, 16)),  # under a quarter of the unit's five seconds
        (1.25, [], (8, 8), (8, 8)),
        (0, [], (40, 40), (64, 64)),  # never above the full size
        (0, [1, 2, 3, 4], (8, 8), (16, 16)),  # half of the size deleted
        (0, [1, 2, 3, 4, 5], (8, 8), (8, 16)),  # less: only more candidates next time
        (1.25, [1, 2, 3, 4, 5], (8, 8), (8, 8)),
    ],
)
def test_the_size_grows_after_a_quick_unit_that_deleted_at_least_half_of_it(
    bounded,
    monkeypatch,
    clock,
    took,
    soy,
    kept,
    expected,
):
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 64)

    async def scenario(database):
        await fill(database, [0] * 100, soy)
        await ask(filters=CORN)
        job, rows = await unit(database, await claimed(database, size=kept[0], window=kept[1]), clock, took)
        assert rows == kept[0] - len(soy)
        assert sizes(job) == expected

    bounded(scenario)


def test_a_stretch_the_filter_leaves_out_is_crossed_in_large_steps_and_leaves_the_size(
    bounded,
    monkeypatch,
    clock,
):
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 64)

    async def scenario(database):
        await fill(database, [0] * 130 + [3] * 20, soy=range(1, 131))
        await ask(filters=CORN)
        job = await claimed(database, size=4, window=4)
        crossed: list[tuple[int, int]] = []
        while not crossed or not crossed[-1][1]:
            job, rows = await unit(database, job, clock)
            crossed.append((job['checkpoint']['last_unit_rows'], rows))
        # 124 candidates, then the last six of the stretch with the first image after it, alone at the size kept.
        assert crossed == [(4, 0), (8, 0), (16, 0), (32, 0), (64, 0), (7, 4)]
        assert sizes(job) == (8, 64)

    bounded(scenario)


def test_an_edit_s_unit_takes_as_many_samples_the_filter_selects_as_its_size(bounded, clock):
    async def scenario(database):
        await fill(database, [0] * 16, soy=range(1, 17, 2))
        test_bulk_jobs.submitted(
            await datasets.bulk_tag_samples(1, datasets.BulkTagRequest(filters=CORN, add_tags=['seen']), USER),
        )
        job, _ = await unit(database, await claimed(database, size=4, window=16), clock, took=3)
        assert (job['checkpoint']['affected'], job['checkpoint']['last_unit_rows']) == (4, 9)
        assert sizes(job) == (4, 16)

    bounded(scenario)


# One image too large for a unit.


async def slow(database, table, condition, seconds=0.04):
    """Each row deleted from `table` that meets `condition` takes this long more."""
    await database.execute(
        f"""CREATE FUNCTION placed_slowdown() RETURNS trigger AS $$
            BEGIN PERFORM pg_sleep({seconds}); RETURN NULL; END; $$ LANGUAGE plpgsql;
            CREATE TRIGGER placed_slowdown AFTER DELETE ON {table}
                FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION placed_slowdown()""",
    )


async def run(database, job_id, tries=2):
    """The job in a runner's slot until it ends: its row, and the error after each failed try. It gives up after so
    many failures in a row."""
    policy = job_queue.JobPolicy(max_unit_seconds=15, max_failures=tries, retry_seconds=0.01)
    worker = await make_worker(
        database,
        {bulk_jobs.KIND: bulk_jobs.handler(database.pool)},
        policies={bulk_jobs.KIND: policy},
    )
    errors = []
    while True:
        worked = await worker.run_once()
        job = dict(await database.fetchrow('SELECT * FROM jobs WHERE id = $1', job_id))
        if worked and job['error']:
            errors.append(job['error'])
        if job['state'] not in ('queued', 'running'):
            return job, errors
        await asyncio.sleep(0.01)  # not to be claimed yet


TARGETS = {
    'an image with objects': IMAGES,
    'an image with vectors only': IMAGES,
    'images chosen by their objects': {'field': '__cg', 'operator': 'has_matching_object', 'value': RARE},
}


@pytest.mark.parametrize('case', TARGETS)
def test_a_job_stopped_by_one_image_says_which_and_the_way_out_it_names_is_true(bounded, monkeypatch, case):
    """Image 2 takes 1.6 s to delete, more than the 1 s a unit has here: each of its 40 objects, or vectors, 0.04 s."""
    monkeypatch.setattr(job_queue, 'PUBLISH_TIMEOUT_SECONDS', 1.0)
    objects = [0, 0, 0] if case == 'an image with vectors only' else [2, 40, 2]

    async def scenario(database):
        await fill(database, objects)
        if case == 'an image with vectors only':
            await database.execute(
                """INSERT INTO embeddings (dataset_id, sample_id, field_name, vector)
                   SELECT 1, 2, 'tile_' || k, '[1,0]' FROM generate_series(1, 40) k""",
            )
            await slow(database, 'embeddings', 'OLD.sample_id = 2')
        else:
            await slow(database, 'samples', 'OLD.parent_id = 2')
        job_id = await ask(filters=TARGETS[case])
        await database.execute("UPDATE jobs SET checkpoint = '{\"size\": 1, \"window\": 1}'")
        job, errors = await run(database, job_id)
        held = 'sample 2' if case == 'an image with vectors only' else 'image 2 with its 40 objects'
        # The first failed try says what it always did; the one that ends the job names the image and the way out.
        assert errors[0] == {'type': 'QueueBusy', 'message': OUT_OF_TIME}
        assert job['state'] == 'failed' and job['error'] == {
            'type': 'QueueBusy',
            'message': f'The last try held only {held} and still ran out of its 1 seconds. Delete it by itself with '
            'dataset.delete_sample(2) (DELETE /api/datasets/1/samples/2), then resume this job.',
        }
        assert await database.fetchval('SELECT count(*) FROM samples WHERE 2 IN (id, parent_id)') == 1 + objects[1]

        # That call, while the failed job stands, and Resume.
        assert (await datasets.delete_sample(1, 2, USER))['objects_deleted'] == objects[1]
        await bulk_jobs.resume(database.pool, job_id)
        job, _ = await run(database, job_id)
        # The job counts what it deleted itself.
        assert (job['state'], job['result']) == ('succeeded', {'deleted_count': 2, 'objects_deleted': objects[0] * 2})
        assert await database.fetchval('SELECT count(*) FROM samples') == 0

    bounded(scenario)


def test_a_last_failure_with_another_cause_than_time_keeps_its_error(bounded):
    async def scenario(database):
        await fill(database, [3])
        await database.execute(
            """CREATE FUNCTION placed_failure() RETURNS trigger AS $$
               BEGIN RAISE EXCEPTION 'placed by the test' USING ERRCODE = '40P01'; END; $$ LANGUAGE plpgsql;
               CREATE TRIGGER placed_failure AFTER DELETE ON samples FOR EACH ROW EXECUTE FUNCTION placed_failure()""",
        )
        job, errors = await run(database, await ask(filters=IMAGES))
        assert job['state'] == 'failed' and len(errors) == 2
        assert job['error'] == {'type': 'DeadlockDetectedError', 'message': 'placed by the test'}

    bounded(scenario)


def test_a_last_try_that_held_several_images_keeps_today_s_error_and_resume_goes_on_smaller(
    bounded,
    monkeypatch,
    clock,
):
    monkeypatch.setattr(job_queue, 'PUBLISH_TIMEOUT_SECONDS', 1.0)
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 4)

    async def scenario(database):
        await fill(database, [0] * 10)
        await slow(database, 'samples', 'TRUE', seconds=0.6)  # two or more take longer than a unit has
        job_id = await ask(filters=IMAGES)
        job, errors = await run(database, job_id)
        assert job['state'] == 'failed'
        assert errors == [{'type': 'QueueBusy', 'message': OUT_OF_TIME}] * 2  # four images, then two
        await database.execute('DROP TRIGGER placed_slowdown ON samples')
        await bulk_jobs.resume(database.pool, job_id)
        job, rows = await unit(database, await test_bulk_jobs.claim(database), clock, took=0.5)
        assert (rows, sizes(job)) == (1, (1, 1))

    bounded(scenario)


@pytest.mark.parametrize(
    ('objects', 'held'),
    [(0, 'sample 1234567'), (1, 'image 1234567 with its 1 object'), (13000, 'image 1234567 with its 13000 objects')],
)
def test_the_words_for_one_image(objects, held):
    text = bulk_jobs._over_a_unit(12, 1234567, objects)
    assert text == (
        f'The last try held only {held} and still ran out of its 5 seconds. Delete it by itself with '
        'dataset.delete_sample(1234567) (DELETE /api/datasets/12/samples/1234567), then resume this job.'
    )
    assert ('object' in text) == bool(objects)
    assert json.dumps(text).isascii()
