"""A bulk delete is sized by the rows it deletes (contract g43).

Written from the contract and from what the release before does, not from the change. The rules, by their numbers there:

1. A unit takes images in id order until the next would pass its size, counting the image and its objects, whether the
   job selected those objects itself or not. It takes one image at least. What the filter leaves out does not count.
2. The size that worked is kept in the job: a failed unit halves it, down to one image; a unit after a success, Resume
   and a restart go on from it; a job from before, which has none, goes on at 1,000 rows.
3. A unit that took under a quarter of its time doubles the size, never above 1,000 rows. (A "should":) only a unit
   that was filled does, and a stretch the filter leaves out is not crossed in small steps.
4. Every bulk job keeps its size, not only deletes.
5. and 6. The two counts and the followers' log are exact, whatever is undone or repeated.
7. The same rows go and stay as before, for every kind of target and at any size. (D4 and D5, each a test apart:)
   that holds too for images that have a matching object, or have none, or the matching objects themselves, where
   deleting an object in an earlier unit than its image changed whether the image matched.
8. The failure that ends a job whose last try held one image and ran out of time says so and names the one call that
   lets the job go on: deleting that image by itself. Every other failure keeps the text it had.
9. On a slowdown the units shrink and the job ends; the slowdown over, they grow back.
10. What a unit sends and locks, and that a cancel leaves every image whole or gone, stay as they were.

How the tests see a unit: `run_unit` lets a new runner slot do one unit and stop, so whatever one unit leaves for the
next is in the job's row and nowhere else. Triggers the tests place (`g43_pace`) write down the rows a unit deleted (or
changed), in its own transaction, and the rows it tried, which stay known when it is undone.

How they slow a unit down, none by the machine's speed: `most` cancels a unit that deletes more rows than that, with
the error its time limit gives (the server's cancel, 57014), after all its deleting; `first_sleep` keeps a unit from
being quick (1.5 s of the 5 s it has: over a quarter); `row_sleep` sleeps a little for each row. `most` holds only in
the job queue's transactions, by their statement limit: a single delete asked for by itself has the request's.
"""

import asyncio
import dataclasses
import json
import os
import random
import re
from contextlib import asynccontextmanager
from typing import Any, NamedTuple

import pytest

from backend import bulk_jobs, job_queue
from backend.routers import datasets
from backend.tests import test_access_rule_spec, test_bulk_jobs
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_access_rule_spec import POWER
from backend.tests.test_job_runner import make_worker

registry_database = registry_helpers.registry_database
world = test_access_rule_spec.world
USER = registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
CEILING_SECONDS = 180  # a ceiling on a test, to fail clearly
# The bulk jobs' own policy without its waits of 2, 4, 8 and 16 s between tries: no test here is about them.
NO_WAITS = dataclasses.replace(bulk_jobs.POLICY, retry_seconds=0.001)
OUT_OF_TIME = 'Operation exceeded its database time budget; retry this operation'  # what a failed try says today
OBJECTS_FROM = 100_000  # `uniform`'s objects have the ids above this
SLOW = 1.5  # seconds: more than a quarter of a unit's 5, far from all of them

PACE = """
CREATE TABLE g43_pace (most INTEGER, first_sleep FLOAT NOT NULL, row_sleep FLOAT NOT NULL, code TEXT, says TEXT);
INSERT INTO g43_pace VALUES (NULL, 0, 0, '57014', 'canceling statement due to statement timeout');
CREATE TABLE g43_done (unit BIGINT NOT NULL, id INTEGER NOT NULL, object BOOLEAN NOT NULL);
CREATE SEQUENCE g43_tried MINVALUE 0 START 0;
"""
# One statement trigger for each table and event it is placed on. The rows are added up over the unit's transaction, so
# a build that deletes in more than one statement is seen the same.
PACE_ON = """
CREATE FUNCTION g43_pace_{table}() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    pace RECORD;
    here INTEGER := (SELECT count(*) FROM changed);
    so_far INTEGER := here + COALESCE(NULLIF(current_setting('g43.rows', TRUE), ''), '0')::integer;
BEGIN
    IF here = 0 THEN RETURN NULL; END IF;
    PERFORM set_config('g43.rows', so_far::text, TRUE);
    PERFORM setval('g43_tried', so_far);
    INSERT INTO g43_done SELECT txid_current(), {row} FROM changed;
    SELECT * INTO pace FROM g43_pace;
    IF so_far > pace.most AND current_setting('statement_timeout') = '5s' THEN
        RAISE EXCEPTION USING ERRCODE = pace.code, MESSAGE = pace.says;
    END IF;
    PERFORM pg_sleep(CASE WHEN so_far = here THEN pace.first_sleep ELSE 0 END + pace.row_sleep * here);
    RETURN NULL;
END $$;
CREATE TRIGGER g43_pace AFTER {event} ON {table} REFERENCING {image} TABLE AS changed
    FOR EACH STATEMENT EXECUTE FUNCTION g43_pace_{table}();
"""


class Unit(NamedTuple):
    tried: int  # the rows it deleted or changed, also when it was undone
    held: bool  # they stayed deleted or changed
    images: int  # of those that held
    objects: int


async def placed(database, event='DELETE', table='samples'):
    """The recording, and the slowdowns, on `event` of `table` (none is set yet: `pace`)."""
    row = "id, media_type = 'object'" if table == 'samples' else 'sample_id, FALSE'
    image = 'OLD' if event == 'DELETE' else 'NEW'
    await database.execute(PACE)
    await database.execute(PACE_ON.format(table=table, event=event, row=row, image=image))


async def pace(database, *, most=None, first_sleep=0.0, row_sleep=0.0):
    await database.execute(
        'UPDATE g43_pace SET most = $1, first_sleep = $2, row_sleep = $3',
        most,
        first_sleep,
        row_sleep,
    )


@pytest.fixture
def spec(registry_database):
    """spec(scenario) runs `scenario(database)` with the recording placed on the samples' deletes, under a ceiling."""

    def run(scenario, *, pool_size=5, event='DELETE', table='samples', ceiling=CEILING_SECONDS):
        async def bounded(database):
            await placed(database, event, table)
            await asyncio.wait_for(scenario(database), ceiling)

        registry_database(bounded, pool_size=pool_size)

    return run


@asynccontextmanager
async def setup(database):
    """A connection for a test's rows, under a statement timeout of its own. Its statements are planned anew for each
    row, as the app's are: the suite's bulk_setup keeps the plans made while the table held a few images only, by which
    each of 60,000 objects then reads the whole growing table."""
    async with database.pool.acquire() as connection, connection.transaction():
        await connection.execute("SET LOCAL statement_timeout = '5min'")
        yield connection


async def insert(database, images, objects, dataset_id=1):
    """Images, {id: metadata}, and objects, {id: (its image's id or None, metadata)}, with exactly these ids."""
    linked = {key: {**({'parent_id': of} if of else {}), **metadata} for key, (of, metadata) in objects.items()}
    async with setup(database) as connection:
        for kind, rows in (('image', images), ('object', linked)):
            await connection.execute(
                """INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
                   SELECT id, $1, 's3://g43/' || id, $2, metadata
                     FROM unnest($3::int[], $4::jsonb[]) t(id, metadata)""",
                dataset_id,
                kind,
                list(rows),
                list(rows.values()),
            )
        await connection.execute(
            """INSERT INTO dataset_fields (dataset_id, field_name, field_type)
               VALUES ($1, 'crop', 'string'), ($1, 'label', 'string'), ($1, 'parent_id', 'number')
               ON CONFLICT DO NOTHING""",
            dataset_id,
        )
    parents = [of for of, _ in objects.values() if of]
    found = await database.fetchval('SELECT count(parent_id) FROM samples WHERE id = ANY($1::int[])', list(objects))
    assert found == len(parents), 'the objects are not linked to their images'


async def uniform(database, images, objects=0):
    """Images 1 to `images` with `objects` objects each, whose ids come after every image's, image by image."""
    async with setup(database) as connection:
        await connection.execute(
            """INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
               SELECT g, 1, 's3://g43/' || g, 'image', '{}' FROM generate_series(1, $1::int) g""",
            images,
        )
        await connection.execute(
            """INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
               SELECT $3::int + (g - 1) * $2::int + k, 1, 's3://g43/' || g || '#' || k, 'object',
                      jsonb_build_object('parent_id', g)
                 FROM generate_series(1, $1::int) g, generate_series(1, $2::int) k""",
            images,
            objects,
            OBJECTS_FROM,
        )
    linked = await database.fetchval('SELECT count(parent_id) FROM samples')
    assert linked == images * objects, 'the objects are not linked to their images'


async def ask(**request) -> Any:
    """A bulk delete on dataset 1, asked for as the API does; its job's id."""
    return test_bulk_jobs.submitted(
        await datasets.bulk_delete_samples(1, datasets.BulkTargetRequest(**request), USER),
    )


async def job_row(database, job_id) -> dict[str, Any]:
    return dict(await database.fetchrow('SELECT * FROM jobs WHERE id = $1', job_id))


async def run_unit(database, **options) -> Unit:
    """One unit of the bulk job, in a runner slot of its own that stops after it, as a server stopped there would. A
    try put back because something held a lock for a moment is no failure of the job's: it is made again."""
    contended = "SELECT COALESCE(sum(contentions), 0) FROM jobs WHERE kind = 'bulk_mutation'"
    for _ in range(50):
        await database.execute("SELECT setval('g43_tried', 0)")
        await database.execute(
            "UPDATE jobs SET available_at = clock_timestamp() WHERE kind = 'bulk_mutation' AND state = 'queued'",
        )
        before = await database.fetchval(contended)
        newest = await database.fetchval('SELECT COALESCE(max(unit), 0) FROM g43_done')
        worker = await make_worker(
            database,
            {bulk_jobs.KIND: bulk_jobs.handler(database.pool)},
            policies={bulk_jobs.KIND: NO_WAITS},
            step_budget_seconds=1e-6,
            **options,
        )
        assert await worker.run_once(), 'the slot found no bulk job to run'
        if await database.fetchval(contended) > before:
            continue
        done = await database.fetchrow(
            """SELECT count(*) AS rows, count(*) FILTER (WHERE NOT object) AS images,
                      count(*) FILTER (WHERE object) AS objects FROM g43_done WHERE unit > $1""",
            newest,
        )
        tried = await database.fetchval('SELECT last_value FROM g43_tried')
        assert done['rows'] in (0, tried), f'a unit that tried {tried} rows left {done["rows"]} of them done'
        return Unit(tried, done['rows'] > 0, done['images'], done['objects'])
    pytest.fail('The unit stayed contended through 50 attempts')


async def tries(database, job_id, count) -> list[Unit]:
    """The next `count` units that delete or change something; fewer when the job stops before."""
    found: list[Unit] = []
    for _ in range(1000):
        if len(found) == count or (await job_row(database, job_id))['state'] not in ('queued', 'running'):
            return found
        unit = await run_unit(database)
        if unit.tried:
            found.append(unit)
    pytest.fail(f'The job neither ended nor made {count} tries in 1,000 units')


async def to_the_end(database, job_id) -> list[Unit]:
    return await tries(database, job_id, -1)


async def finished(database, job_id) -> dict[str, Any]:
    """The job run to its end, which is a success; its result."""
    await to_the_end(database, job_id)
    job = await job_row(database, job_id)
    assert job['state'] == 'succeeded', f'the job is {job["state"]}: {job["error"]}'
    return job['result']


def sizes(units) -> list[tuple[int, bool]]:
    return [(unit.tried, unit.held) for unit in units]


async def remaining(database, dataset_id=1) -> set[int]:
    return {row['id'] for row in await database.fetch('SELECT id FROM samples WHERE dataset_id = $1', dataset_id)}


async def follow(database):
    """Dataset 1 is followed from here on, with nothing logged yet."""
    await database.execute('UPDATE datasets SET followed = TRUE WHERE id = 1')
    await database.execute('DELETE FROM sample_block_changes')


async def require_exact_log(database):
    """Every deleted row's block is logged under the transaction that deleted the row, and nothing else is."""
    deleted = {tuple(row) for row in await database.fetch('SELECT DISTINCT unit, id::bigint / 4096 FROM g43_done')}
    log = await database.fetch('SELECT transaction_id, block_id FROM sample_block_changes WHERE dataset_id = 1')
    logged = {tuple(row) for row in log}
    assert deleted - logged == set(), 'blocks whose rows were deleted and not logged under that transaction'
    assert logged - deleted == set(), 'blocks logged under a transaction that deleted none of their rows'


IMAGES = {'field': 'media_type', 'operator': '!=', 'value': 'object'}
OBJECTS = {'field': 'media_type', 'operator': '=', 'value': 'object'}
CORN = {'field': 'crop', 'operator': '=', 'value': 'corn'}
WEED = {'field': 'label', 'operator': '=', 'value': 'weed'}
WITH_A_WEED = {'field': 'id', 'operator': 'has_matching_object', 'value': {'logic': 'AND', 'filters': [WEED]}}


def both(*filters, logic='AND') -> dict[str, Any]:
    return {'logic': logic, 'filters': list(filters)}


# --- Rule 1: a unit is sized by the rows it deletes ---


@pytest.mark.parametrize('target', ['the images', 'everything', 'the images by their ids', 'every row by its id'])
def test_1_a_unit_is_sized_by_the_rows_it_deletes(spec, target):
    """500 images of 5 rows each, 2,500 rows: units of 1,000, 1,000 and 500 rows, however the job was asked for. The
    objects count alike when the job selected them itself (everything; every id)."""

    async def scenario(database):
        await uniform(database, 500, 4)
        requests: dict[str, dict[str, Any]] = {
            'the images': {'filters': both(IMAGES)},
            'everything': {'filters': {}},
            'the images by their ids': {'sample_ids': list(range(1, 501))},
            'every row by its id': {'sample_ids': sorted(await remaining(database))},
        }
        job_id = await ask(**requests[target])
        assert await tries(database, job_id, 3) == [Unit(1000, True, 200, 800)] * 2 + [Unit(500, True, 100, 400)]
        selected = target in ('everything', 'every row by its id')
        counts = (2500, 0) if selected else (500, 2000)
        assert await finished(database, job_id) == dict(zip(('deleted_count', 'objects_deleted'), counts))

    spec(scenario)


def test_1_an_image_that_would_pass_the_size_is_left_for_the_next_unit_and_one_is_always_taken(spec):
    """Images of 3, 1,201, 4, 991, 9 and 6 rows: the second passes 1,000 by itself and is taken alone; the fourth fits
    with the third, and the fifth would pass."""

    async def scenario(database):
        children = {10: 2, 20: 1200, 30: 3, 40: 990, 50: 8, 60: 5}
        ids = iter(range(OBJECTS_FROM, OBJECTS_FROM + 5000))
        objects: dict[int, tuple] = {next(ids): (image, {}) for image, count in children.items() for _ in range(count)}
        await insert(database, {image: {} for image in children}, objects)
        job_id = await ask(filters=both(IMAGES))
        units = await to_the_end(database, job_id)
        assert units == [
            Unit(3, True, 1, 2),
            Unit(1201, True, 1, 1200),
            Unit(995, True, 2, 993),
            Unit(15, True, 2, 13),
        ]
        assert await finished(database, job_id) == {'deleted_count': 6, 'objects_deleted': 2208}

    spec(scenario)


def test_1_what_the_filter_leaves_out_does_not_count(spec):
    """100 images of corn, 15 rows each, between 100 of soy with 41 rows each: a unit takes 66 of corn (990 rows), as if
    the others were not there."""

    async def scenario(database):
        ids = iter(range(OBJECTS_FROM, OBJECTS_FROM + 10000))
        images = {image: {'crop': 'corn' if image % 2 else 'soy'} for image in range(1, 201)}
        objects: dict[int, tuple] = {next(ids): (image, {}) for image in images for _ in range(14 if image % 2 else 40)}
        await insert(database, images, objects)
        job_id = await ask(filters=both(IMAGES, CORN))
        assert await to_the_end(database, job_id) == [Unit(990, True, 66, 924), Unit(510, True, 34, 476)]
        assert await finished(database, job_id) == {'deleted_count': 100, 'objects_deleted': 1400}
        assert len(await remaining(database)) == 4100

    spec(scenario)


def test_1_no_unit_passes_the_size_when_the_ids_of_objects_and_images_are_mixed(spec):
    """600 images with 0 to 8 objects, their ids dealt at random, so many an object comes before its image: everything
    is asked for, and an object may go by itself or with its image. No unit deletes more than 1,000 rows."""

    async def scenario(database):
        dealt = random.Random(43)
        counts = {image: dealt.randrange(9) for image in range(600)}
        ids = list(range(1, 601 + sum(counts.values())))
        dealt.shuffle(ids)
        image_ids = {image: ids.pop() for image in counts}
        objects: dict[int, tuple] = {
            ids.pop(): (image_ids[image], {}) for image, count in counts.items() for _ in range(count)
        }
        assert not ids
        await insert(database, {key: {} for key in image_ids.values()}, objects)
        job_id = await ask(filters={})
        units = await to_the_end(database, job_id)
        assert all(unit.held for unit in units)
        assert max(unit.tried for unit in units) <= 1000, sizes(units)
        total = len(counts) + sum(counts.values())
        assert await finished(database, job_id) == {'deleted_count': total, 'objects_deleted': 0}

    spec(scenario)


def test_1_the_unlinked_objects_own_endpoint_sizes_its_units_the_same(spec):
    """2,300 objects whose image is gone, deleted by the endpoint made for them: one job, units of 1,000, 1,000 and 300
    rows, an object with no image counting as one. Objects with no parent named, and images with theirs, stay."""

    async def scenario(database):
        gone: dict[int, tuple] = {key: (None, {'parent_id': 999_999}) for key in range(1, 2301)}
        unnamed: dict[int, tuple] = {key: (None, {}) for key in range(2301, 2311)}
        linked: dict[int, tuple] = {key: (3001 + key % 5, {}) for key in range(3101, 3111)}
        await insert(database, {key: {} for key in range(3001, 3006)}, {**gone, **unnamed, **linked})
        response = await datasets.delete_unlinked_objects(1, datasets.UnlinkedObjectsDelete(), USER)
        assert json.loads(response.body)['expected'] == 2300
        job_id = test_bulk_jobs.submitted(response)
        units = await to_the_end(database, job_id)
        assert units == [Unit(1000, True, 0, 1000)] * 2 + [Unit(300, True, 0, 300)]
        assert await finished(database, job_id) == {'deleted_count': 2300, 'objects_deleted': 0}
        assert await remaining(database) == {*unnamed, *linked, *range(3001, 3006)}

    spec(scenario)


# --- Rule 2: the size that worked is kept ---


@pytest.mark.parametrize(('images', 'objects'), [(1500, 0), (300, 4)])
def test_2_a_failed_unit_halves_the_size_and_the_size_that_worked_is_kept(spec, images, objects):
    """More than 130 rows are too much for a unit, and one of fewer takes over a quarter of its time: 1,000, 500 and
    250 fail, 125 works, and the next unit takes 125 again, neither 1,000 nor 250."""

    async def scenario(database):
        await uniform(database, images, objects)
        await pace(database, most=130, first_sleep=SLOW)
        job_id = await ask(filters=both(IMAGES))
        failed = [(1000, False), (500, False), (250, False)]
        assert sizes(await tries(database, job_id, 5)) == [*failed, (125, True), (125, True)]

    spec(scenario)


def test_2_five_failures_end_the_job_with_todays_error_and_resume_goes_on_at_the_next_halving(spec):
    """No unit works, however small: 1,000, 500, 250, 125 and 62 rows end the job while a unit still holds 62 images,
    with today's error. Resume goes on at 31 and comes down to one image, and does not go below it."""

    async def scenario(database):
        await uniform(database, 1200)
        await pace(database, most=0)
        job_id = await ask(filters=both(IMAGES))
        assert sizes(await to_the_end(database, job_id)) == [(size, False) for size in (1000, 500, 250, 125, 62)]
        job = await job_row(database, job_id)
        assert (job['state'], job['failures']) == ('failed', 5)
        assert job['error'] == {'type': 'QueueBusy', 'message': OUT_OF_TIME}
        await bulk_jobs.resume(database.pool, job_id)
        assert sizes(await to_the_end(database, job_id)) == [(size, False) for size in (31, 15, 7, 3, 1)]
        assert (await job_row(database, job_id))['state'] == 'failed'
        await bulk_jobs.resume(database.pool, job_id)
        assert sizes(await tries(database, job_id, 1)) == [(1, False)]
        assert len(await remaining(database)) == 1200

    spec(scenario)


def test_2_resume_and_a_restart_go_on_from_the_size_reached(spec):
    """The size has come down to 125. The job is cancelled and resumed: 125. Then its server dies with the job in hand:
    the one after it, which finds the lease run out, goes on at 125, or at 62 when it counts the lost lease as the
    failed try the queue records it as. Never at more."""

    async def scenario(database):
        await uniform(database, 1500)
        await pace(database, most=130, first_sleep=SLOW)
        job_id = await ask(filters=both(IMAGES))
        assert sizes(await tries(database, job_id, 4))[-1] == (125, True)
        await job_queue.cancel_job(database.pool, job_id)
        assert (await job_row(database, job_id))['state'] == 'cancelled'
        await bulk_jobs.resume(database.pool, job_id)
        assert sizes(await tries(database, job_id, 1)) == [(125, True)]
        assert (await test_bulk_jobs.claim(database))['id'] == job_id
        await database.execute("UPDATE jobs SET lease_expires_at = NOW() - interval '10 minutes' WHERE id = $1", job_id)
        assert sizes(await tries(database, job_id, 1)) in ([(125, True)], [(62, True)])

    spec(scenario)


def test_2_a_job_checkpointed_without_a_size_goes_on_at_1000_rows(spec):
    """A job the release before left between two units, with what that release writes down: 100 images are done, with
    their 400 objects. It goes on after them, at 1,000 rows, and its counts go on too."""

    async def scenario(database):
        await uniform(database, 400, 4)
        job_id = await ask(filters=both(IMAGES))
        await database.execute('DELETE FROM samples WHERE parent_id <= 100 OR id <= 100')
        await database.execute('DELETE FROM g43_done')
        await database.execute(
            """UPDATE jobs SET checkpoint = $2, attempt = 1, started_at = clock_timestamp(), progress_done = 100,
                               result = '{"deleted_count": 100, "objects_deleted": 400}' WHERE id = $1""",
            job_id,
            {
                'cursor': 100,
                'examined': 100,
                'last_unit_rows': 100,
                'affected': 100,
                'objects': 400,
                'removed_fields': ['parent_id'],
            },
        )
        assert sizes(await tries(database, job_id, 2)) == [(1000, True), (500, True)]
        assert await finished(database, job_id) == {'deleted_count': 400, 'objects_deleted': 1600}

    spec(scenario)


# --- Rule 3: the size grows back ---


def test_3_quick_units_double_the_size_and_never_pass_1000_rows(spec):
    """The size has come down to 62 when the slowdown ends: 124, 248 and on to 1,000 rows, where it stays. The small
    units are quick on any machine (248 rows in 1.25 s). A larger one that is not, on a loaded machine, keeps its
    size, and no more than that is allowed here. The statistics' trigger, half of a delete's time, is off."""

    async def scenario(database):
        await uniform(database, 5000)
        await database.execute('ALTER TABLE samples DISABLE TRIGGER trigger_stats_deleted')
        await pace(database, most=70)
        job_id = await ask(filters=both(IMAGES))
        assert sizes(await tries(database, job_id, 5))[-1] == (62, True)
        await pace(database)
        assert sizes(await tries(database, job_id, 2)) == [(124, True), (248, True)]
        units = await to_the_end(database, job_id)
        assert all(unit.held for unit in units), sizes(units)
        grown = [248, *(unit.tried for unit in units[:-1])]  # the last unit takes what is left
        for size, following in zip(grown, grown[1:]):
            assert following in (size, min(2 * size, 1000)), grown
        assert max(grown) == 1000, grown

    spec(scenario)


def test_3_should_a_stretch_the_filter_leaves_out_neither_raises_the_size_nor_is_crossed_in_small_steps(spec):
    """THE CONTRACT'S "SHOULD" (rule 3, D2), which the build may leave out. 124 images of corn, 3,000 of soy, 124 of
    corn; more than 62 rows are too much for a unit. The size comes down to 62 in the first stretch. Units find nothing
    to delete in the soy: they are quick, and do not send the corn after it back to failing; and they are few."""

    async def scenario(database):
        crops = ['corn'] * 124 + ['soy'] * 3000 + ['corn'] * 124
        await insert(database, {n: {'crop': crop} for n, crop in enumerate(crops, start=1)}, {})
        await pace(database, most=62, first_sleep=SLOW)
        job_id = await ask(filters=both(IMAGES, CORN))
        assert sizes(await tries(database, job_id, 5))[-1] == (62, True)
        after: list[Unit] = []
        while len(await remaining(database)) > 3000:
            assert (await job_row(database, job_id))['state'] == 'queued'
            after.append(await run_unit(database))
        empty = sum(1 for unit in after if not unit.tried)
        failed = [unit.tried for unit in after if unit.tried and not unit.held]
        assert not failed, f'units failed again after the stretch: {failed} rows, of all {sizes(after)}'
        assert empty <= 12, f'{empty} units crossed 3,000 images the filter leaves out'

    spec(scenario)


# --- Rule 4: every bulk job keeps its size ---


@pytest.mark.parametrize('operation', ['tag', 'delete_embeddings'])
def test_4_other_bulk_jobs_keep_their_size_too(spec, operation):
    """A tag job and the deleting of a field's vectors, one row a sample: the same steps as a delete's (rule 2)."""

    async def scenario(database):
        await uniform(database, 1500)
        if operation == 'tag':
            request = datasets.BulkTagRequest(filters=both(IMAGES), add_tags=['done'], background=True)
            response = await datasets.bulk_tag_samples(1, request, USER)
        else:
            await database.execute(
                "INSERT INTO embeddings (dataset_id, sample_id, field_name, vector) "
                "SELECT dataset_id, id, 'clip_obj', '[1,0]' FROM samples",
            )
            target = datasets.BulkTargetRequest(filters=both(IMAGES))
            response = await datasets.bulk_delete_embeddings(1, 'clip_obj', target, USER)
        job_id = test_bulk_jobs.submitted(response)
        await pace(database, most=130, first_sleep=SLOW)
        failed = [(1000, False), (500, False), (250, False)]
        assert sizes(await tries(database, job_id, 5)) == [*failed, (125, True), (125, True)]

    event, table = ('UPDATE', 'samples') if operation == 'tag' else ('DELETE', 'embeddings')
    spec(scenario, event=event, table=table)


# --- Rules 5 and 6: the counts and the followers' log ---

UNDO = """
CREATE SEQUENCE g43_publications;
CREATE FUNCTION g43_undo() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF nextval('g43_publications') IN (2, 4) THEN
        RAISE EXCEPTION USING ERRCODE = '57014', MESSAGE = 'canceling statement due to statement timeout';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER g43_undo BEFORE UPDATE ON jobs FOR EACH ROW
    WHEN (NEW.checkpoint IS DISTINCT FROM OLD.checkpoint) EXECUTE FUNCTION g43_undo();
"""


async def spread(database):
    """60 images over two blocks of 4,096 ids, with 4 objects each over three others; followed."""
    images: dict[int, dict] = {100 * n: {} for n in range(1, 61)}
    ids = iter(range(OBJECTS_FROM, OBJECTS_FROM + 240 * 37, 37))
    await insert(database, images, {next(ids): (image, {}) for image in images for _ in range(4)})
    await follow(database)


def counts(everything) -> dict[str, int]:
    """What the job must say it deleted of `spread`: the objects are selected too when everything is."""
    deleted, with_images = (300, 0) if everything else (60, 240)
    return {'deleted_count': deleted, 'objects_deleted': with_images}


@pytest.mark.parametrize('everything', [False, True])
def test_5_and_6_counts_and_log_are_exact_when_units_are_undone_after_all_their_work(spec, monkeypatch, everything):
    """The second and the fourth unit run out of time at their last statement, the job row's update: all they deleted
    comes back, and is deleted again. (Units are small: 50.)"""
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 50)

    async def scenario(database):
        await spread(database)
        await database.execute(UNDO)
        job_id = await ask(filters={} if everything else both(IMAGES))
        units = await to_the_end(database, job_id)
        assert any(unit.tried and not unit.held for unit in units), f'no unit was undone: {sizes(units)}'
        assert await finished(database, job_id) == counts(everything)
        assert await remaining(database) == set()
        await require_exact_log(database)

    spec(scenario)


@pytest.mark.parametrize('everything', [False, True])
def test_5_and_6_counts_and_log_are_exact_when_a_runner_loses_its_lease_after_a_unit(spec, monkeypatch, everything):
    """A runner's unit is committed, and the runner is gone before it goes on: its lease runs out with the next unit
    read and not published. Another slot takes the job on; the first runner's late unit is refused."""
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 50)

    async def scenario(database):
        await spread(database)
        job_id = await ask(filters={} if everything else both(IMAGES))
        job = await test_bulk_jobs.step(database, await test_bulk_jobs.claim(database))
        assert await database.fetchval('SELECT count(*) FROM g43_done') > 0
        late = await bulk_jobs.handler(database.pool)(job)
        await database.execute("UPDATE jobs SET lease_expires_at = NOW() - interval '10 minutes' WHERE id = $1", job_id)
        assert (await run_unit(database)).held
        with pytest.raises(job_queue.LeaseLost):
            await job_queue.publish_step(
                database.pool,
                job_id,
                job['lease_token'],
                checkpoint=late.checkpoint,
                publisher=late.publish,
            )
        assert await finished(database, job_id) == counts(everything)
        assert await remaining(database) == set()
        await require_exact_log(database)

    spec(scenario)


# --- Rule 7: the same rows go and stay ---

# Six images, their objects' ids before and after their own, and two objects with no image. Sample 91, an object of
# image 20, and image 90 come once the job is asked for.
FIELD_IMAGES = {10: 'corn', 20: 'soy', 30: 'corn', 40: 'corn', 50: 'soy', 60: 'soy'}
FIELD_OBJECTS = {
    1: (None, 'weed'),
    2: (50, 'plant'),
    3: (10, 'weed'),
    5: (20, 'weed'),
    11: (10, 'plant'),
    21: (20, 'weed'),
    22: (20, 'plant'),
    31: (30, 'plant'),
    51: (50, 'plant'),
    65: (None, 'plant'),
}
# What is asked for, the samples left, deleted_count and objects_deleted: as the release before does it, recorded there.
TARGETS: dict[str, tuple[dict[str, Any], set[int], int, int]] = {
    'everything': ({'filters': {}}, {90}, 16, 1),
    'images': ({'filters': both(IMAGES, CORN)}, {1, 2, 5, 20, 21, 22, 50, 51, 60, 65, 90, 91}, 3, 3),
    'objects': ({'filters': both(OBJECTS, WEED)}, {2, 10, 11, 20, 22, 30, 31, 40, 50, 51, 60, 65, 90, 91}, 4, 0),
    'images by their objects': (
        {'filters': both(IMAGES, WITH_A_WEED)},
        {1, 2, 30, 31, 40, 50, 51, 60, 65, 90},
        2,
        6,
    ),
    'images and objects': ({'filters': both(CORN, WEED, logic='OR')}, {2, 20, 22, 50, 51, 60, 65, 90, 91}, 7, 2),
    # 45 is another dataset's and 9999 nobody's; 21 is left out by name and goes with its image all the same.
    'ids with some left out': (
        {'sample_ids': [65, 3, 20, 21, 40, 60, 50, 45, 9999], 'excluded_ids': [21, 60]},
        {1, 10, 11, 30, 31, 60, 90},
        5,
        6,
    ),
}


@pytest.mark.parametrize('size', [1, 4, 1000])
@pytest.mark.parametrize('target', list(TARGETS))
def test_7_the_same_rows_go_and_stay_whatever_the_unit_size(spec, monkeypatch, target, size):
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', size)
    request, left, deleted, with_images = TARGETS[target]

    async def scenario(database):
        await insert(
            database,
            {key: {'crop': crop} for key, crop in FIELD_IMAGES.items()},
            {key: (image, {'label': label}) for key, (image, label) in FIELD_OBJECTS.items()},
        )
        await insert(database, {45: {'crop': 'corn'}}, {46: (45, {'label': 'weed'})}, dataset_id=2)
        job_id = await ask(**request)
        await insert(database, {90: {'crop': 'corn'}}, {91: (20, {'label': 'plant'})})
        await follow(database)
        result = await finished(database, job_id)
        assert await remaining(database) == left
        assert result == {'deleted_count': deleted, 'objects_deleted': with_images}
        assert await remaining(database, 2) == {45, 46}
        await require_exact_log(database)

    spec(scenario)


@pytest.mark.parametrize('size', [1, 4, 1000])
def test_7_d4_images_with_a_match_or_the_matching_objects_themselves_go_alike_at_any_unit_size(
    spec,
    monkeypatch,
    size,
):
    """THE CONTRACT'S SEVENTH KIND OF TARGET (rule 7, D4), apart from the six: images that have a weed, or the weeds
    themselves. Weed 3 has a lower id than its image 10: deleted in an earlier unit, it would take the image's match
    away, and the image would stay with its other object. It goes with its image instead, as it does when one unit
    holds both. The job is cancelled and resumed after every unit: image 10 is whole or gone each time."""
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', size)
    family = {3, 10, 11}

    async def scenario(database):
        await insert(
            database,
            {key: {'crop': crop} for key, crop in FIELD_IMAGES.items()},
            {key: (image, {'label': label}) for key, (image, label) in FIELD_OBJECTS.items()},
        )
        await follow(database)
        job_id = await ask(filters=both(WITH_A_WEED, WEED, logic='OR'))
        for _ in range(100):
            await run_unit(database)
            left = await remaining(database)
            assert left & family in (family, set()), f'image 10 lost some of its objects: {left & family} are left'
            job = await job_row(database, job_id)
            if job['state'] == 'succeeded':
                break
            await job_queue.cancel_job(database.pool, job_id)
            assert (await job_row(database, job_id))['state'] == 'cancelled'
            await bulk_jobs.resume(database.pool, job_id)
        else:
            pytest.fail('The job did not end in 100 units')
        assert left == {2, 30, 31, 40, 50, 51, 60, 65}
        assert job['result'] == {'deleted_count': 6, 'objects_deleted': 2}
        await require_exact_log(database)

    spec(scenario)


# Rule 7's eighth kind (D5). The samples by name: images A to E, an object as its image's name and its label (B has two
# weeds), and objects with no image. Four weeds stand between B's two, so that a unit of four rows, or of four samples,
# never holds both.
KINDRED = {
    'A weed': 'A',
    'A plant': 'A',
    'B weed 1': 'B',
    'B weed 2': 'B',
    'C plant': 'C',
    'E weed': 'E',
    **dict.fromkeys(['weed 1', 'weed 2', 'weed 3', 'weed 4', 'plant'], None),
}
WEEDS_APART = ['B weed 1', 'weed 1', 'weed 2', 'weed 3', 'weed 4', 'B weed 2', 'E weed']
ORDERS = {
    'objects first': [*WEEDS_APART, 'A weed', 'A plant', 'C plant', 'plant', 'A', 'B', 'C', 'D', 'E'],
    'an object a few ids before its image': [
        *WEEDS_APART,
        *('plant', 'E', 'A weed', 'A plant', 'B', 'A', 'C plant', 'C', 'D'),
    ],
    'images first': ['A', 'B', 'C', 'D', 'E', *WEEDS_APART, 'A weed', 'A plant', 'C plant', 'plant'],
}
# The filter's images, the samples that stay, deleted_count and objects_deleted: what matched when the job was asked
# for goes (all eight weeds among it), with the objects of the images that matched.
IMAGES_WITHOUT: dict[str, tuple[dict[str, Any], set[str], int, int]] = {
    'images with no weed': (WITH_A_WEED, {'A', 'A plant', 'B', 'E', 'plant'}, 10, 1),
    'images with no objects': (
        {**WITH_A_WEED, 'value': both(OBJECTS)},
        {'A', 'A plant', 'B', 'C', 'C plant', 'E', 'plant'},
        9,
        0,
    ),
}


@pytest.mark.parametrize('size', [1, 4, 1000])
@pytest.mark.parametrize('order', list(ORDERS))
@pytest.mark.parametrize('chosen', list(IMAGES_WITHOUT))
def test_7_d5_images_without_a_match_or_the_matching_objects_themselves_are_judged_as_asked_for(
    spec,
    monkeypatch,
    chosen,
    order,
    size,
):
    """THE CONTRACT'S EIGHTH KIND OF TARGET (rule 7, D5), apart from the others: images that have no weed (or no
    objects at all), or the weeds themselves. A weed deleted in an earlier unit than its image must not make the image
    match: images A, B and E had one when the job was asked for, and stay, B though it loses its two weeds in two
    units. The job is cancelled and resumed after every unit: no image is gone that did not match."""
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', size)
    partners, stay, deleted, with_images = IMAGES_WITHOUT[chosen]
    ids = {name: place for place, name in enumerate(ORDERS[order], start=1)}
    names = {place: name for name, place in ids.items()}
    must_stay = {name for name in stay if name not in KINDRED}

    async def scenario(database):
        images: dict[int, dict] = {ids[name]: {} for name in ids if name not in KINDRED}
        objects: dict[int, tuple] = {}
        for name, image in KINDRED.items():
            label = 'weed' if 'weed' in name else 'plant'
            objects[ids[name]] = (ids[image] if image else None, {'label': label})
        await insert(database, images, objects)
        await follow(database)
        without = both(IMAGES, both(partners, logic='NOT'))
        job_id = await ask(filters=both(without, WEED, logic='OR'))
        for _ in range(100):
            await run_unit(database)
            left = {names[place] for place in await remaining(database)}
            assert must_stay <= left, f'images that did not match are gone: {sorted(must_stay - left)}'
            job = await job_row(database, job_id)
            if job['state'] == 'succeeded':
                break
            await job_queue.cancel_job(database.pool, job_id)
            assert (await job_row(database, job_id))['state'] == 'cancelled'
            await bulk_jobs.resume(database.pool, job_id)
        else:
            pytest.fail('The job did not end in 100 units')
        assert left == stay
        assert job['result'] == {'deleted_count': deleted, 'objects_deleted': with_images}
        await require_exact_log(database)

    spec(scenario)


def test_7_d5_such_an_image_stays_when_a_unit_is_undone_after_all_its_work(spec, monkeypatch):
    """D5 with rule 5: units of 4, every object before its image. The first, the third and the fifth unit run out of
    time at their last statement, so the units that delete the weeds of A, B and E are undone and done again: the
    images still stay, and the rows, the two counts and the log are right."""
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 4)
    partners, stay, deleted, with_images = IMAGES_WITHOUT['images with no weed']
    ids = {name: place for place, name in enumerate(ORDERS['objects first'], start=1)}

    async def scenario(database):
        images: dict[int, dict] = {ids[name]: {} for name in ids if name not in KINDRED}
        objects: dict[int, tuple] = {
            ids[name]: (ids[image] if image else None, {'label': 'weed' if 'weed' in name else 'plant'})
            for name, image in KINDRED.items()
        }
        await insert(database, images, objects)
        await follow(database)
        await database.execute(UNDO.replace('IN (2, 4)', 'IN (1, 3, 5)'))
        without = both(IMAGES, both(partners, logic='NOT'))
        job_id = await ask(filters=both(without, WEED, logic='OR'))
        units = await to_the_end(database, job_id)
        assert units[0].tried and not units[0].held, f'the first unit was not undone: {sizes(units)}'
        here = await remaining(database)
        left = {name for name, place in ids.items() if place in here}
        assert {'A', 'B', 'E'} <= left, f'images that did not match are gone: {sorted({"A", "B", "E"} - left)}'
        assert left == stay
        assert await finished(database, job_id) == {'deleted_count': deleted, 'objects_deleted': with_images}
        await require_exact_log(database)

    spec(scenario)


# --- Rule 8: one image that is alone too much for a unit ---


class Call(NamedTuple):
    method: str
    path: str
    body: Any


def call_named(text) -> Call | None:
    """The first HTTP call a text names: an upper-case method, a path of the API and, when one follows, a JSON body."""
    found = re.search(r'\b(GET|POST|PUT|PATCH|DELETE)\s+(/api/[\w/-]+)\s*', text)
    if found is None:
        return None
    body = json.JSONDecoder().raw_decode(text, found.end())[0] if text[found.end() :].startswith('{') else None
    return Call(found[1], found[2], body)


def whole_number(number) -> str:
    return rf'(?<![\d,.]){number}(?!\d|[,.]\d)'


DENSE, HELD_BY_DENSE = 7301, 300  # an image and the number of its objects


async def run_out(database, job_id, **options):
    """The job run until it stops failed, on a machine where it can only fail. Every failure before the last leaves the
    text it leaves today; returns the last failure's, and the tries."""
    units: list[Unit] = []
    for _ in range(50):
        unit = await run_unit(database, **options)
        units.append(unit)
        job = await job_row(database, job_id)
        if job['state'] == 'failed':
            assert job['failures'] == 5
            return job['error'], units
        assert job['state'] == 'queued', job
        # A unit that only finds the samples (contract g47) deletes nothing and has not failed: the job says so itself.
        finding = job['error'] is None and re.search(r'(?i)\b(nothing|no samples?)\b.*\byet\b', job['message'] or '')
        if not unit.held and not finding:
            assert job['error'] == {'type': 'QueueBusy', 'message': OUT_OF_TIME}, f'failure {job["failures"]} of 5'
    pytest.fail('The job did not stop')


def require_way_out(error, sample) -> Call:
    """The words of the failure that ended a job on one sample, an image nearly always, and the call they name."""
    text = error['message']
    assert re.search(whole_number(sample), text), f'the error does not name sample {sample}: {text}'
    assert error['type'] == 'QueueBusy', error
    assert f'dataset.delete_sample({sample})' in text, f'no SDK call: {text}'
    assert 'delete_samples(' not in text, f'the bulk delete, which would fail the same way, is offered: {text}'
    call = call_named(text)
    assert call == Call('DELETE', f'/api/datasets/1/samples/{sample}', None), text
    return call


async def bulk_delete_by(w, user_id, body) -> Any:
    response = await w.call(user_id, 'POST', '/api/datasets/1/samples/bulk-delete', json=body)
    assert response.status_code == 202, response.text
    return response.json()['job_id']


async def take_the_way_out(w, user_id, call, job_id):
    """The call the error named, made while the failed job stands; then Resume, and the job ends in success."""
    made = await w.call(user_id, call.method, call.path, **({} if call.body is None else {'json': call.body}))
    assert made.is_success, made.text
    assert (await job_row(w.database, job_id))['state'] == 'failed'
    resumed = await w.call(user_id, 'POST', f'/api/jobs/{job_id}/resume')
    assert resumed.status_code == 202, resumed.text
    return await finished(w.database, job_id)


@pytest.mark.parametrize(
    ('limit', 'chosen'),
    [('the statement', 'as images'), ('the statement', 'by their objects'), ('the unit', 'as images')],
)
def test_8_an_image_too_large_for_a_unit_ends_the_job_with_a_way_out_that_works(world, monkeypatch, limit, chosen):
    """Images of 4, 301 and 4 rows; more than about 150 are too much for a unit. The first goes, the second fails alone
    five times, and only the last of the failures says so. `limit`: which of a unit's two limits ends it, the server's
    on the statement or the queue's own on the whole unit (made 0.6 s here, 4 ms a row)."""
    options: dict[str, Any] = {}
    if limit == 'the unit':
        monkeypatch.setattr(job_queue, 'PUBLISH_TIMEOUT_SECONDS', 0.6)
        # The slot waits a second between tries to record a failure while the unit it gave up on still holds the
        # job's row, or as long as its heartbeat when that is shorter.
        options['heartbeat_seconds'] = 0.2

    async def scenario(w):
        database = w.database
        await placed(database)
        await w.share(1, POWER, 'edit')
        ids = iter(range(OBJECTS_FROM, OBJECTS_FROM + 1000))
        children = {5101: 3, DENSE: HELD_BY_DENSE, 9207: 3}
        objects: dict[int, tuple] = {
            next(ids): (image, {'label': 'weed'}) for image, count in children.items() for _ in range(count)
        }
        await insert(database, {image: {} for image in (*children, 9999)}, objects)
        of_dense = {DENSE, *(key for key, (image, _) in objects.items() if image == DENSE)}
        await (pace(database, row_sleep=0.004) if limit == 'the unit' else pace(database, most=150))
        first_three = {'field': 'id', 'operator': '<', 'value': 9999}
        by = both(IMAGES, WITH_A_WEED) if chosen == 'by their objects' else first_three
        job_id = await bulk_delete_by(w, POWER, {'filters': by})
        error, units = await run_out(database, job_id, **options)
        call = require_way_out(error, DENSE)
        assert re.search(whole_number(HELD_BY_DENSE), error['message']), f'not its number of objects: {error}'
        assert f'image {DENSE}' in error['message'] and 'object' in error['message'], error['message']
        assert units[-1].tried == len(of_dense)
        assert [unit.images for unit in units if unit.held] == [1]
        left = await remaining(database)
        assert of_dense < left and 5101 not in left and len(left) == len(of_dense) + 5  # whole or gone
        result = await take_the_way_out(w, POWER, call, job_id)
        assert await remaining(database) == {9999}
        assert result == {'deleted_count': 2, 'objects_deleted': 6}  # the dense image was not this job's to count

    world(lambda w: asyncio.wait_for(scenario(w), CEILING_SECONDS))


@pytest.mark.parametrize('alone', ['an image', 'an object'])
def test_8_a_sample_without_objects_and_too_many_vectors_gets_the_same_way_out(world, alone):
    """A sample with 60 vectors, more than a unit can delete: the text names the same call, and says nothing of
    objects, which it has none of. (An object the job selects itself can be the one.)"""

    async def scenario(w):
        database = w.database
        await placed(database, table='embeddings')
        await w.share(1, POWER, 'edit')
        images: dict[int, dict] = {5101: {}, 9207: {}}
        if alone == 'an image':
            images[DENSE] = {}
        await insert(database, images, {} if alone == 'an image' else {DENSE: (5101, {})})
        await database.execute(
            "INSERT INTO embeddings (dataset_id, sample_id, field_name, vector) "
            "SELECT 1, $1, 'tile_' || g, '[1,0]' FROM generate_series(1, 60) g",
            DENSE,
        )
        await pace(database, most=40)
        job_id = await bulk_delete_by(w, POWER, {'sample_ids': [DENSE]})
        error, _ = await run_out(database, job_id)
        call = require_way_out(error, DENSE)
        assert 'object' not in error['message'].lower(), error['message']
        await take_the_way_out(w, POWER, call, job_id)
        assert await remaining(database) == {5101, 9207}
        assert await database.fetchval('SELECT count(*) FROM embeddings') == 0

    world(lambda w: asyncio.wait_for(scenario(w), CEILING_SECONDS))


def test_8_a_last_failure_with_another_cause_than_time_keeps_its_own_error(spec):
    """An image alone fails four times for its time and the fifth time for a deadlock: the job ends with the deadlock's
    error, and nothing is said about the image."""

    async def scenario(database):
        await uniform(database, 1, 300)
        await pace(database, most=150)
        job_id = await ask(filters=both(IMAGES))
        assert sizes(await tries(database, job_id, 4)) == [(301, False)] * 4
        await database.execute("UPDATE g43_pace SET code = '40P01', says = 'deadlock detected'")
        assert sizes(await tries(database, job_id, 1)) == [(301, False)]
        job = await job_row(database, job_id)
        assert (job['state'], job['failures']) == ('failed', 5)
        assert job['error'] == {'type': 'DeadlockDetectedError', 'message': 'deadlock detected'}

    spec(scenario)


# --- Rule 9: on a slowdown ---


def test_9_units_shrink_on_a_slowdown_and_grow_back_when_it_is_over(spec):
    """12 ms a row, slept: 1,000 rows and 500 pass the 5 seconds a unit has, and 250 take 3. The slowdown over, the
    size grows back, and the job ends."""

    async def scenario(database):
        await uniform(database, 500, 4)
        await pace(database, row_sleep=0.012)
        job_id = await ask(filters=both(IMAGES))
        slowed: list[Unit] = []
        while not slowed or not slowed[-1].held:
            slowed += await tries(database, job_id, 1)
            assert slowed[-1].tried <= 1000 // 2 ** (len(slowed) - 1), sizes(slowed)
        assert sizes(slowed[:2]) == [(1000, False), (500, False)]
        await pace(database)
        after = await to_the_end(database, job_id)
        assert all(unit.held for unit in after), sizes(after)
        grown = [slowed[-1].tried, *(unit.tried for unit in after[:-1])]
        for size, following in zip(grown, grown[1:]):
            assert size <= following <= min(2 * size + 5, 1000), grown  # an image more, where halving rounded down
        assert max(grown) > grown[0], f'the size did not grow back: {grown}'
        assert await finished(database, job_id) == {'deleted_count': 500, 'objects_deleted': 2000}

    spec(scenario)


@pytest.mark.parametrize('done', [0, 5])
def test_9_a_job_the_release_before_left_failed_finishes_when_resumed(spec, done):
    """20 images with 150 objects each, and no unit of more than 500 rows: the release before takes all of them at each
    of its five tries, and again after Resume. The job row is as it leaves one (recorded there), with no unit done and
    with five images done."""

    async def scenario(database):
        await uniform(database, 20, 150)
        job_id = await ask(filters=both(IMAGES))
        checkpoint = {
            'cursor': done,
            'examined': done,
            'last_unit_rows': done,
            'affected': done,
            'objects': 150 * done,
            'removed_fields': ['parent_id'],
        }
        await database.execute('DELETE FROM samples WHERE parent_id <= $1 OR id <= $1', done)
        await database.execute('DELETE FROM g43_done')
        await database.execute(
            """UPDATE jobs SET state = 'failed', failures = 5, attempt = $2, checkpoint = $3, progress_done = $4,
                               result = $5, error = $6, message = $7, worker_id = 'gone',
                               started_at = clock_timestamp(), finished_at = clock_timestamp() WHERE id = $1""",
            job_id,
            6 if done else 5,
            checkpoint if done else {},
            done,
            {'deleted_count': done, 'objects_deleted': 150 * done} if done else None,
            {'type': 'QueueBusy', 'message': OUT_OF_TIME},
            'Delete: examining captured samples' if done else None,
        )
        await pace(database, most=500)
        assert await bulk_jobs.resume(database.pool, job_id) == {'job_id': str(job_id), 'state': 'queued'}
        assert await finished(database, job_id) == {'deleted_count': 20, 'objects_deleted': 3000}
        assert await remaining(database) == set()

    spec(scenario)


def test_9_sixty_images_with_600_objects_each_are_deleted(spec):
    """The case the release before failed for good on, with nothing slowed down: all five of its tries took all sixty
    images, 36,060 rows. Run as a server runs it, unit after unit in one slot, with the policy's own waits after a
    failure. Its ceiling is for a hang: a loaded machine takes minutes for this."""

    async def scenario(database):
        await uniform(database, 60, 600)
        job_id = await ask(filters=both(IMAGES))
        worker = await make_worker(
            database,
            {bulk_jobs.KIND: bulk_jobs.handler(database.pool)},
            policies={bulk_jobs.KIND: bulk_jobs.POLICY},
        )
        while (job := await job_row(database, job_id))['state'] in ('queued', 'running'):
            if not await worker.run_once():
                await asyncio.sleep(0.1)  # put back, and not yet to be claimed again
        assert job['state'] == 'succeeded', f'{job["error"]}, with {len(await remaining(database))} rows left'
        assert job['result'] == {'deleted_count': 60, 'objects_deleted': 36000}
        assert await remaining(database) == set()

    spec(scenario, ceiling=600)


# --- Rule 10: nothing else changes ---

# The unit's second read of the rows it has just locked, in a fresh snapshot and without a lock (D7): it returns the
# sample's id, alone or with its image's.
SECOND_READ = 'SELECT id, or id,parent_id, FROM samples'
# What a delete's unit sends in its transaction, in order, as the release before sends it (recorded there): each
# statement's first words, and after the dots the lock it takes on rows. The twelfth, which of the objects the job
# selects itself, is sent only when the unit's images have objects.
UNIT_SENDS = (
    'BEGIN',
    "SET LOCAL lock_timeout='100ms'; SET LOCAL statement_timeout='5s'; "
    "SET LOCAL idle_in_transaction_session_timeout='10000ms'",
    'SELECT jobs.*, controls.cancel_requested FROM jobs ... FOR NO KEY UPDATE',
    'SELECT clock_timestamp()',
    'SELECT require_writable_dataset(',
    'SELECT pg_try_advisory_xact_lock_shared(20261016,',
    'SELECT pg_try_advisory_xact_lock_shared(20261020,',
    'SET LOCAL plan_cache_mode = force_custom_plan',
    'SELECT id FROM samples ... FOR UPDATE',
    SECOND_READ,
    'SELECT id FROM samples ... FOR UPDATE',
    'SELECT id FROM samples',
    'DELETE FROM samples',
    'SELECT field_name, field_type, is_promoted FROM dataset_fields',
    'SELECT field_name, unique_values FROM dataset_field_stats',
    'SELECT field_name, field_type, is_promoted FROM dataset_fields',
    'SELECT field_name, unique_values FROM dataset_field_stats',
    'SELECT field_name FROM dataset_field_stats ... FOR UPDATE',
    'INSERT INTO dataset_field_stats',
    'UPDATE dataset_field_stats SET values_complete = FALSE',
    'SELECT cancel_requested FROM job_controls',
    'UPDATE jobs SET checkpoint=',
    'COMMIT',
)
OWN_OBJECTS = 11  # the twelfth's place
SENT_BEFORE = 4  # what the release before sends to choose a unit's samples: BEGIN, its limits, one read, COMMIT
MORE_AT_MOST = 3


def row_lock(statement) -> str:
    found = re.search(r'\bFOR (NO KEY UPDATE|UPDATE|SHARE|KEY SHARE)\b', statement)
    return found[0] if found else ''


def is_expected(statement, expected) -> bool:
    if expected == SECOND_READ:
        return re.match(r'SELECT id( ?, ?parent_id)? FROM samples\b', statement) is not None and not row_lock(statement)
    first_words, _, lock = expected.partition(' ... ')
    return statement.startswith(first_words) and row_lock(statement) == lock


def only_reads(statement) -> bool:
    return statement.startswith('SELECT ') and not row_lock(statement) and '_lock' not in statement


@pytest.mark.parametrize('objects', [0, 4])
def test_10_a_unit_sends_and_locks_what_it_did_in_the_same_order(spec, objects):
    """A unit's statements, read with the connection's query logger: those of its transaction are as before and in the
    same order. A unit may send at most three more in all, reads that lock nothing."""
    assert (job_queue.PUBLISH_TIMEOUT_SECONDS, job_queue.QUEUE_TRANSACTION_SECONDS) == (5, 10)
    assert bulk_jobs.POLICY == job_queue.JobPolicy(max_unit_seconds=15, max_failures=5, retry_seconds=2)
    expected = [each for place, each in enumerate(UNIT_SENDS) if objects or place != OWN_OBJECTS]

    async def scenario(database):
        await uniform(database, 40, objects)
        await ask(filters=both(IMAGES))
        job = await test_bulk_jobs.claim(database)
        logged: list[Any] = []
        async with database.pool.acquire() as connection:  # the pool's one connection: the unit's too
            connection.add_query_logger(logged.append)

        async def sent() -> list[str]:
            await asyncio.sleep(0)  # not a wait: the query logger's callbacks run on the loop's next turn
            statements = [' '.join(record.query.split()) for record in logged]
            logged.clear()
            # Without what the pool sends when a connection goes back to it.
            return [statement for statement in statements if not statement.startswith('SELECT pg_advisory_unlock_all')]

        await sent()
        unit = await bulk_jobs.handler(database.pool)(job)
        before = await sent()
        await job_queue.publish_step(
            database.pool,
            job['id'],
            job['lease_token'],
            checkpoint=unit.checkpoint,
            done=unit.done,
            result=unit.result,
            publisher=unit.publish,
        )
        inside = await sent()
        assert await remaining(database) == set()

        lists = 'expected:\n  {}\nsent:\n  {}\nsent before it:\n  {}'.format(
            '\n  '.join(expected),
            '\n  '.join(f'{statement[:100]} {row_lock(statement)}' for statement in inside),
            '\n  '.join(f'{statement[:100]} {row_lock(statement)}' for statement in before),
        )
        more: list[str] = []
        still = list(expected)
        for statement in inside:
            if still and is_expected(statement, still[0]):
                still.pop(0)
            else:
                more.append(statement)
        assert not still, f'not sent, or not in this order: {still[0]}\n{lists}'
        assert all(only_reads(statement) for statement in more), f'more than reads: {more}\n{lists}'
        ends = ('BEGIN', 'SET LOCAL ', 'COMMIT')
        assert all(statement.startswith(ends) or only_reads(statement) for statement in before), lists
        assert len(before) - SENT_BEFORE + len(more) <= MORE_AT_MOST, lists

    spec(scenario, pool_size=1)


def test_10_a_cancel_leaves_every_image_whole_or_gone(spec, monkeypatch):
    """Asked for while a unit is being published: the unit stays, the job stops, and no image has lost some of its
    objects. Resume deletes the rest, and the counts are the whole job's. (Units are small: 50.)"""
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 50)

    async def scenario(database):
        await uniform(database, 120, 4)
        job_id = await ask(filters=both(IMAGES))
        job = await test_bulk_jobs.claim(database)
        unit = await bulk_jobs.handler(database.pool)(job)
        work = unit.publish
        assert work is not None

        async def publish(connection):
            await work(connection)
            await job_queue.cancel_job(database.pool, job_id)

        stopped = await job_queue.publish_step(
            database.pool,
            job_id,
            job['lease_token'],
            checkpoint=unit.checkpoint,
            done=unit.done,
            result=unit.result,
            publisher=publish,
        )
        assert stopped['state'] == 'cancelled'
        held = dict.fromkeys(range(1, 121), 0)
        left = await remaining(database)
        for key in left:
            if key > OBJECTS_FROM:
                held[(key - OBJECTS_FROM - 1) // 4 + 1] += 1
        assert held == {image: 4 if image in left else 0 for image in held}
        gone = [image for image in held if image not in left]
        assert 0 < len(gone) < 120
        assert stopped['result'] == {'deleted_count': len(gone), 'objects_deleted': 4 * len(gone)}
        await bulk_jobs.resume(database.pool, job_id)
        assert await finished(database, job_id) == {'deleted_count': 120, 'objects_deleted': 480}
        assert await remaining(database) == set()

    spec(scenario)
