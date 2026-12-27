"""While a bulk job finds the samples to change, it changes none (contract g47, rule 2).

Written from the contract and from what the release before does, not from the change. A job by a filter that reads
other rows than the sample's own (test_bulk_decided_once_spec.py says which) first goes through the dataset in windows
of 50,000 candidates, in units of the job. Each window writes its matching ids down (`bulk_job_targets`) with the
checkpoint, and nothing else is written until the last window is done:

- a cancel, a failure, a lost lease or a restart in it leaves no sample changed; Resume goes on after the last window
  written; a discard removes what was written; a window that fails is tried again smaller;
- the job's message says that it is finding the samples and that nothing is changed yet, with the samples looked at
  and the dataset's samples up to the job's barrier;
- it decides when the job first runs, each window by what is there then;
- a window takes the locks a unit takes, before it reads: a delete whose map is laid out again meanwhile stops, as in a
  unit, and nothing is deleted.

On the release before there is no such phase: the first unit has already changed what it holds.

The message's exact words are not pinned: `looked_at` asks for the two things it must say and the two numbers.
"""

import os
import re
import uuid
from typing import Any, Awaitable, Callable, NamedTuple
from unittest.mock import AsyncMock

import pytest

from backend import bulk_jobs, job_queue, unlinked_objects
from backend.routers import embeddings
from backend.tests import test_bulk_decided_once_spec, test_bulk_jobs, test_bulk_rereview
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_bulk_decided_once_spec import (
    COLLAPSE,
    EDITS,
    HAS_A_VECTOR,
    VECTORS,
    Due,
    Row,
    an_image,
    an_object,
    chains,
    contents,
    copies,
    delete,
    delete_unlinked,
    delete_vectors,
    differing,
    due,
    edited,
    images_or_objects_of,
    matching,
    one_unit,
    plant,
    require_exact,
    tag,
    to_the_end,
    upkeep,
)
from backend.tests.test_bulk_delete_by_rows_spec import CORN, NO_WAITS, OUT_OF_TIME, UNDO, both
from backend.tests.test_job_runner import make_worker
from backend.tests.test_layout_coordinates import seed, upload
from backend.tests.test_stale_lasso_bulk import lasso

registry_database = registry_helpers.registry_database
spec = test_bulk_decided_once_spec.spec
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
WINDOW = 50_000  # the candidates a window looks at, until one fails


# --- What can be seen of the phase ---

FINDING = re.compile(r'\b(find|look)', re.IGNORECASE)
NOTHING_YET = re.compile(r'\b(nothing|no samples?)\b.*\byet\b', re.IGNORECASE)


def looked_at(job: dict[str, Any]) -> tuple[int, int]:
    """The two numbers of a job that is finding its samples: those looked at, and all there are to look at."""
    message = job['message'] or ''
    assert FINDING.search(message), f'the job does not say that it is finding the samples: {message!r}'
    assert NOTHING_YET.search(message), f'the job does not say that nothing is changed yet: {message!r}'
    numbers = [int(number.replace(',', '')) for number in re.findall(r'\d[\d,]*', message)]
    assert len(numbers) == 2, f'not the samples looked at and their total: {message!r}'
    return numbers[0], numbers[1]


async def written(database, job_id) -> set[int]:
    """The ids the job has written down."""
    rows = await database.fetch('SELECT sample_id FROM bulk_job_targets WHERE job_id = $1', job_id)
    return {row['sample_id'] for row in rows}


async def require_untouched(database, expected: Due, when: str) -> None:
    changed = differing(expected.before, await contents(database))
    assert not changed, f'{expected.said(changed)} are changed {when}, while the job is to find what it changes'


async def run_slot(database, *, put_back: bool = False) -> dict[str, Any]:
    """One unit of the bulk job in a runner slot of its own that stops after it, as a server stopped there would; the
    job's row after it. A unit put back because something held a lock for a moment is no failure: it is made again,
    but for a test that holds the lock itself (`put_back`)."""
    row = "SELECT * FROM jobs WHERE kind = 'bulk_mutation' ORDER BY created_at DESC, id LIMIT 1"
    for _ in range(50):
        before = (await database.fetchrow(row))['contentions']
        await database.execute(
            "UPDATE jobs SET available_at = clock_timestamp() WHERE kind = 'bulk_mutation' AND state = 'queued'",
        )
        worker = await make_worker(
            database,
            {bulk_jobs.KIND: bulk_jobs.handler(database.pool)},
            policies={bulk_jobs.KIND: NO_WAITS},
            step_budget_seconds=1e-6,
        )
        assert await worker.run_once(), 'the slot found no bulk job to run'
        job = dict(await database.fetchrow(row))
        if put_back or job['contentions'] <= before:
            return job
    pytest.fail('The unit stayed contended through 50 attempts')


async def slots_to_the_end(database) -> dict[str, Any]:
    for _ in range(1000):
        job = await run_slot(database)
        if job['state'] != 'queued':
            assert job['state'] == 'succeeded', job['error']
            return job
    pytest.fail('The job did not end in 1,000 units')


async def first_window(database, failed: int = 0) -> tuple[dict[str, Any], int]:
    """The job after its first unit that held, and how many samples a window looks at by then: half for each try that
    failed before it (`failed` of them already, by the test's own doing; more on a machine too loaded for 50,000 in
    time)."""
    while True:
        job = await run_slot(database)
        if not job['failures']:
            return job, WINDOW >> failed
        assert job['state'] == 'queued', job['error']
        failed = job['failures']


# --- Every kind of job, on a few rows ---


class Job(NamedTuple):
    """`planted` plants the rows and returns what is due; `ask` asks for the job; `beside`: what the runner does
    beside it; `listed`: the request names ids."""

    planted: Callable[[Any], Awaitable[Due]]
    ask: Callable[[], Awaitable[Any]]
    beside: Callable[[Any], Awaitable[None]] | None = None
    listed: bool = False


def of_rows(operation: str, rows: list[Row], node: dict[str, Any], **vectors: Any):
    async def planted(database) -> Due:
        await plant(database, rows, **vectors)
        return await due(database, operation, node)

    return planted


def an_edit(edit: str) -> Job:
    rows, node, _ = edited(edit, 'images first', 6, 2)
    return Job(of_rows(EDITS[edit].operation, rows, node), lambda: EDITS[edit].ask(filters=node, **EDITS[edit].values))


def a_delete() -> Job:
    rows, node, _ = edited('set a field', 'images first', 6, 2)
    return Job(of_rows('delete', rows, node), lambda: delete(filters=node))


def a_delete_of_vectors() -> Job:
    rows, _, _ = edited('set a field', 'images first', 6, 2)
    node = images_or_objects_of(HAS_A_VECTOR)
    return Job(
        of_rows('vectors', rows, node, vectors=VECTORS, without_vector=[5]),
        lambda: delete_vectors(VECTORS, filters=node),
    )


def a_list() -> Job:
    rows, node, _ = edited('remove a tag', 'images first', 6, 2)
    listed = {row.id for row in rows if row.id % 7}

    async def planted(database) -> Due:
        await plant(database, rows)
        return await due(database, 'tag', node, among=listed)

    return Job(planted, lambda: tag(remove=['x'], filters=node, sample_ids=sorted(listed)), listed=True)


def a_view_without_duplicates() -> Job:
    async def planted(database) -> Due:
        return await due(database, 'delete', both(COLLAPSE), await copies(database, 6))

    return Job(planted, lambda: delete(filters=both(COLLAPSE)), beside=upkeep)


def the_unlinked_objects() -> Job:
    rows, _ = chains('images first', 6)
    node = both(unlinked_objects.filter_leaf(['image_gone']))
    return Job(of_rows('delete', rows, node), lambda: delete_unlinked(['image_gone']))


JOBS: dict[str, Job] = {
    'a tag removed': an_edit('remove a tag'),
    'a field set': an_edit('set a field'),
    'a delete': a_delete(),
    'a delete of vectors': a_delete_of_vectors(),
    'a list of ids with the filter': a_list(),
    'a delete of a view without duplicates': a_view_without_duplicates(),
    'the unlinked objects': the_unlinked_objects(),
}


async def the_job(database) -> uuid.UUID:
    return await database.fetchval("SELECT id FROM jobs WHERE kind = 'bulk_mutation'")


@pytest.mark.parametrize('kind', list(JOBS))
def test_2_a_cancel_after_the_first_unit_leaves_no_sample_changed_and_resume_finishes(spec, kind):
    """The job is cancelled and resumed after every unit (of 4 samples). After the first one nothing is changed, and
    the job says so. It ends with exactly what matched, each counted once."""
    asked = JOBS[kind]

    async def scenario(database):
        expected = await asked.planted(database)
        await asked.ask()
        job_id = await the_job(database)
        for unit in range(1, 200):
            job = await one_unit(database, await test_bulk_jobs.claim(database))
            if job['state'] == 'succeeded':
                break
            await job_queue.cancel_job(database.pool, job_id)
            job = await one_unit(database, job)  # the runner's next publication meets the cancel
            assert job['state'] == 'cancelled'
            if unit == 1:
                await require_untouched(database, expected, 'after its first unit and a cancel')
                looked, total = looked_at(job)
                if asked.listed:  # of what the total is then, the ids or the dataset, the contract does not say
                    assert 0 < looked <= total, (looked, total)
                else:
                    assert (looked, total) == (len(expected.before), len(expected.before))
            elif differing(expected.before, await contents(database)):
                assert not NOTHING_YET.search(job['message']), job['message']
            if asked.beside is not None:
                await asked.beside(database)
            await bulk_jobs.resume(database.pool, job_id)
        else:
            pytest.fail('The job did not end in 200 units')
        await require_exact(database, expected, job)

    spec(scenario, 4)


@pytest.mark.parametrize('kind', ['a tag removed', 'a delete', 'a list of ids with the filter'])
def test_2_a_discard_while_the_job_finds_its_samples_leaves_nothing_of_it(spec, kind):
    """Cancelled after its first unit, which has written down what it found (all of it: the rows are few), and
    discarded: the runner's cleanup removes the ids, and no sample was changed."""
    asked = JOBS[kind]

    async def scenario(database):
        expected = await asked.planted(database)
        await asked.ask()
        job_id = await the_job(database)
        await run_slot(database)
        await require_untouched(database, expected, 'after its first unit')
        assert await written(database, job_id) == expected.matched
        await job_queue.cancel_job(database.pool, job_id)
        assert (await bulk_jobs.discard(database.pool, job_id, {'id': 1, 'username': 'admin'}))['discarded']
        await test_bulk_rereview.run_cleanup(database)
        assert await written(database, job_id) == set()
        await require_untouched(database, expected, 'after a discard')

    spec(scenario, 4)


@pytest.mark.parametrize('kind', ['a tag removed', 'a delete'])
def test_2_a_job_that_fails_while_it_finds_its_samples_has_changed_none(spec, kind):
    """Its first five tries run out of time at their last statement: the job stops, with nothing changed and nothing
    written down. Resumed, it ends with exactly what matched."""
    asked = JOBS[kind]

    async def scenario(database):
        expected = await asked.planted(database)
        await asked.ask()
        job_id = await the_job(database)
        await database.execute(UNDO.replace('IN (2, 4)', 'IN (1, 2, 3, 4, 5)'))
        for failures in range(1, 6):
            job = await run_slot(database)
            assert job['failures'] == failures
        assert (job['state'], job['error']['type']) == ('failed', 'QueueBusy')
        assert await written(database, job_id) == set()
        await require_untouched(database, expected, 'after five failed tries')
        await bulk_jobs.resume(database.pool, job_id)
        await require_exact(database, expected, await slots_to_the_end(database))

    spec(scenario)


def test_2_a_runner_that_loses_its_lease_while_the_job_finds_its_samples_changes_none(spec):
    """A runner has read the first window and is gone before it writes it: another takes the job on. The first one's
    late window is refused. Nothing is changed by either, and the job ends with exactly what matched."""
    asked = JOBS['a tag removed']

    async def scenario(database):
        expected = await asked.planted(database)
        await asked.ask()
        job = await test_bulk_jobs.claim(database)
        late = await bulk_jobs.handler(database.pool)(job)
        await database.execute("UPDATE jobs SET lease_expires_at = NOW() - interval '10 minutes'")
        await run_slot(database)
        await require_untouched(database, expected, "after another runner's first unit")
        with pytest.raises(job_queue.LeaseLost):
            await job_queue.publish_step(
                database.pool,
                job['id'],
                job['lease_token'],
                checkpoint=late.checkpoint,
                publisher=late.publish,
            )
        await require_untouched(database, expected, "after the first runner's late one")
        await require_exact(database, expected, await slots_to_the_end(database))

    spec(scenario, 4)


# --- More samples than one window ---

LAST_IMAGE, FIRST_OBJECT = 55_000, 100_001
WITH_OBJECTS = [7, 8, 49_999, 50_001, 54_000]  # images with one object each, whose ids come after all images'
OBJECT_OF = {image: FIRST_OBJECT + place for place, image in enumerate(WITH_OBJECTS)}
OF_CORN = {7, 49_999, 50_001, 54_000}
IN_ALL = LAST_IMAGE + len(WITH_OBJECTS)
LATER = 300_000  # an image that comes after the job was asked for


async def plant_wide(database) -> dict[str, Any]:
    """55,000 images, ids 1 to 55,000, of which four are of corn, and five objects; the filter: the images of corn, or
    the objects whose image is. The first window ends at image 50,000."""
    rows = [an_image(key, crop='corn' if key in OF_CORN else 'soy') for key in range(1, LAST_IMAGE + 1)]
    await plant(database, rows + [an_object(key, image) for image, key in OBJECT_OF.items()])
    return images_or_objects_of(CORN)


async def tagged(database) -> set[int]:
    return {row['id'] for row in await database.fetch("SELECT id FROM samples WHERE 'done' = ANY(tags)")}


async def recrop(database, crop: str, *ids: int) -> None:
    await database.execute(
        "UPDATE samples SET metadata = metadata || jsonb_build_object('crop', $1::text) WHERE id = ANY($2::int[])",
        crop,
        list(ids),
    )


def test_2_windows_of_50_000_and_resume_goes_on_after_the_last_one_written(spec):
    """The first unit looks at 50,000 samples of 55,005, writes down the two images of corn among them and changes
    nothing; the job says so. (A sample of another dataset, and one that comes after the request, are not counted.)
    While the job is cancelled, an image behind the first window is made corn, one ahead of it too, and one ahead is
    no longer: Resume goes on with the second window, which finds the samples as they are now, and the first is not
    looked at again."""

    async def scenario(database):
        node = await plant_wide(database)
        await database.execute(
            """INSERT INTO samples (id, dataset_id, filepath, media_type)
               VALUES (60000, 2, 's3://g47/elsewhere', 'image')""",
        )
        job_id = await tag(add=['done'], filters=node)
        await database.execute(
            """INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
               VALUES ($1, 1, 's3://g47/later', 'image', $2)""",
            LATER,
            {'crop': 'corn'},
        )
        job, window = await first_window(database)
        assert await tagged(database) == set(), 'samples are changed after the first unit'
        assert looked_at(job) == (window, IN_ALL)
        found = {key for key in OF_CORN if key <= window}
        assert await written(database, job_id) == found
        assert await database.fetchval('SELECT count(*) FROM dataset_tags') == 0, 'the tag is known already'

        await job_queue.cancel_job(database.pool, job_id)
        assert await tagged(database) == set()
        await recrop(database, 'corn', 30, 50_500)
        await recrop(database, 'soy', 54_000)
        found |= {key for key in await matching(database, node) if window < key < LATER}
        await bulk_jobs.resume(database.pool, job_id)
        looked = [window]
        while not await tagged(database):
            listed = await written(database, job_id)
            job = await run_slot(database)
            assert job['state'] == 'queued', job['error']
            if not job['failures'] and not await tagged(database):
                looked.append(looked_at(job)[0])
        assert looked == sorted(looked) and looked[-1] == IN_ALL, f'the samples looked at, unit by unit: {looked}'
        assert listed == found
        assert (await slots_to_the_end(database))['result']['updated_count'] == len(found)
        assert await tagged(database) == found
        if window == WINDOW:  # as it is unless the machine was too loaded for the first window
            assert found == {7, 49_999, 50_001, 50_500, *(OBJECT_OF[image] for image in (7, 49_999, 50_001))}

    spec(scenario)


def test_2_a_window_that_fails_is_tried_again_at_half_its_size(spec):
    """The first try runs out of time at its last statement: nothing is written and nothing changed. The next one looks
    at 25,000 samples."""

    async def scenario(database):
        node = await plant_wide(database)
        matched = await matching(database, node)
        job_id = await tag(add=['done'], filters=node)
        await database.execute(UNDO.replace('IN (2, 4)', 'IN (1)'))
        job = await run_slot(database)
        assert (job['failures'], job['error']) == (1, {'type': 'QueueBusy', 'message': OUT_OF_TIME})
        assert (await tagged(database), await written(database, job_id)) == (set(), set())
        job, window = await first_window(database, failed=1)
        assert await tagged(database) == set(), 'samples are changed after the first unit'
        assert looked_at(job) == (window, IN_ALL)
        assert await written(database, job_id) == {key for key in matched if key <= window}
        assert (await slots_to_the_end(database))['result']['updated_count'] == len(matched)
        assert await tagged(database) == matched

    spec(scenario)


# --- When it decides ---


def few() -> tuple[list[Row], dict[str, Any]]:
    """Images of corn, corn, soy and corn, with an object each; the images of corn, or the objects whose image is."""
    crops = ['corn', 'corn', 'soy', 'corn']
    rows = [an_image(key, crop=crop) for key, crop in enumerate(crops, start=1)]
    return rows + [an_object(4 + key, key) for key in (1, 2, 3, 4)], images_or_objects_of(CORN)


ASK: dict[str, Callable[[dict[str, Any]], Awaitable[uuid.UUID]]] = {
    'tag': lambda node: tag(add=['done'], filters=node),
    'delete': lambda node: delete(filters=node),
}


@pytest.mark.parametrize('operation', list(ASK))
def test_2_a_job_decides_when_it_first_runs_and_not_when_it_is_asked_for(spec, operation):
    """Between the request and the job's first unit an image of corn is made soy, and one of soy corn."""
    rows, node = few()

    async def scenario(database):
        await plant(database, rows)
        await ASK[operation](node)
        await recrop(database, 'soy', 2)
        await recrop(database, 'corn', 3)
        expected = await due(database, operation, node, {1, 3, 4, 5, 7, 8})
        await require_exact(database, expected, await to_the_end(database))

    spec(scenario, 1)


@pytest.mark.parametrize('operation', list(ASK))
def test_2_d2_a_window_reads_under_its_locks(spec, operation):
    """The runner has prepared the job's first unit, and holds no lock yet, when the two images are edited: what the
    unit then finds, in its own transaction and behind its locks, is what is there."""
    rows, node = few()

    async def scenario(database):
        await plant(database, rows)
        await ASK[operation](node)
        job = await test_bulk_jobs.claim(database)
        unit = await bulk_jobs.handler(database.pool)(job)
        await recrop(database, 'soy', 2)
        await recrop(database, 'corn', 3)
        expected = await due(database, operation, node, {1, 3, 4, 5, 7, 8})
        job = await job_queue.publish_step(
            database.pool,
            job['id'],
            job['lease_token'],
            checkpoint=unit.checkpoint,
            done=unit.done,
            total=unit.total,
            message=unit.message,
            result=unit.result,
            finished=unit.finished,
            publisher=unit.publish,
        )
        await require_exact(database, expected, await to_the_end(database, job))

    spec(scenario)


FIELD_DEFINITIONS, MAP_RANKS = 20261016, 20261020  # the advisory locks a unit takes, of its dataset


@pytest.mark.parametrize(
    ('operation', 'lock'),
    [('tag', FIELD_DEFINITIONS), ('delete', FIELD_DEFINITIONS), ('delete', MAP_RANKS)],
)
def test_2_d2_a_window_takes_the_locks_a_unit_takes(spec, operation, lock):
    """While a field operation holds the dataset's field definitions, or a rebuild its map ranks, the job's first unit
    is put back: no failure, nothing written, nothing changed. It goes on when they are free."""
    rows, node = few()

    async def scenario(database):
        await plant(database, rows)
        expected = await due(database, operation, node, {1, 2, 4, 5, 6, 8})
        job_id = await ASK[operation](node)
        async with database.pool.acquire() as other, other.transaction():
            await other.execute('SELECT pg_advisory_xact_lock($1::int, 1)', lock)
            job = await run_slot(database, put_back=True)
            assert (job['state'], job['contentions'], job['failures']) == ('queued', 1, 0), job['error']
            assert await written(database, job_id) == set()
            await require_untouched(database, expected, 'while its locks are held')
        await require_exact(database, expected, await slots_to_the_end(database))

    spec(scenario)


# --- D2: the map of a delete's lasso is laid out again meanwhile ---

MOMENTS = {'before its first unit': 8, 'while it finds the samples': 50_500, 'when it has found them': 8}


@pytest.mark.parametrize('moment', list(MOMENTS))
def test_2_d2_a_delete_whose_map_is_laid_out_again_stops_and_deletes_nothing(spec, monkeypatch, moment):
    """The images in a lasso, or the objects whose image is in it. The lasso may select other samples on the new
    layout: the delete stops at its next unit, with the error a unit gives, and that unit writes nothing down either.
    (Images 1 to 8 are on the map, 1 to 4 of them in the lasso, and each has an object, whose ids come last.)"""
    monkeypatch.setattr(embeddings, 'require_free_space', AsyncMock())

    async def scenario(database):
        await seed(database)
        await upload(range(1, 9))
        layout = await database.fetchval("SELECT bump_map_layout(1, 'clip')::text")
        rows = [an_image(key) for key in range(9, MOMENTS[moment] + 1)]
        await plant(database, rows + [an_object(FIRST_OBJECT + key, key) for key in range(1, 9)])
        node = images_or_objects_of(lasso(layout_id=layout))
        in_the_lasso = {1, 2, 3, 4}
        expected = await due(database, 'delete', node, in_the_lasso | {FIRST_OBJECT + key for key in in_the_lasso})
        job_id = await delete(filters=node)
        found: set[int] = set()
        if moment != 'before its first unit':
            job, window = await first_window(database)
            await require_untouched(database, expected, 'after its first unit')
            found = await written(database, job_id)
            looked, total = looked_at(job)
            assert (looked, total) == (min(window, len(expected.before)), len(expected.before))
            assert found == (in_the_lasso if looked < total else expected.matched)
        await upload([1, 2], shift=100)
        while (job := await run_slot(database))['state'] == 'queued':
            assert job['failures'], 'a unit went on after the map was laid out again'
        assert job['state'] == 'failed'
        assert 'laid out again after this delete was submitted' in job['error']['message']
        await require_untouched(database, expected, 'after the job has stopped')
        assert await written(database, job_id) == found

    spec(scenario)
