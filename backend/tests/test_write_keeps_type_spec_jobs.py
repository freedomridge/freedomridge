"""A write keeps a field's type (contract g15, pull request A), part six: bulk jobs whose field gets another type while
they run (1.5, review 7 J1 and K1), the "(join)" pins of 1.5 (a sample id not in the dataset; a field no sample
holds when the job ends; review 8 D3, a discard while samples are being added, and asked again), a promoted number
field under every `on_duplicate`, and a clear beside an unfinished set job (1.11's withdrawn line). And the moment a
bulk delete's unit makes for a request adding samples: a sample read as stored, or as a duplicate, deleted before the
request's insert (1.8, review 8 D1; 1.5, build 2). Written from the contract, not from the code; the helpers and how
the contract is read are in test_write_keeps_type_spec.py.

How the delete is made to come between the request's read and its insert: the test's own transaction deletes the
sample and is kept open; the request, which reads the sample as it was (the delete is not committed), waits on that
row at its insert, seen through `pg_blocking_pids` as the suite's lock tests see a wait; then the delete commits, and
the insert finds no sample of that path.

How a job is run a unit at a time, with a write in between: the job is asked for through the route, its units made
one sample each (`bulk_jobs.BATCH_SIZE` set to 1, as test_bulk_jobs sets it), and run by one runner slot of the
app's own (`ServerWorker` with the bulk handler and its policy) whose time slice is shorter than any unit, so each
`run_once` claims the job, runs one unit, publishes it and gives the job back. Between two `run_once` the test
writes through the routes. A unit that fails is recorded by the slot as the runner records it; the job's answer is
read through `GET /api/jobs/{id}`.

Where the contract leaves a point open, these tests read it this way:
- "The job fails with 1.3's answer": the job's state is `failed` and what `GET /api/jobs/{id}` shows of it carries
  the code `value_does_not_fit` and the field's name. For a rename's or clone's target (K1), "names the target and
  both types": it carries the target's name and the type the job gave it, and the other type when there is one.
- "Can only be discarded, never resumed": `POST /api/jobs/{id}/resume` is refused (no 202) and
  `POST /api/jobs/{id}/discard` answers 200.
- A sample id not in the dataset is named by its id in the refusal's entry.
- The units of a job go by sample id. A set job's go through its staged targets (s1's first); a rename's or a
  clone's go through the dataset's samples by id, holding the field or not, so s0's unit (no `src`) comes first and
  changes nothing: those tests run units until s1's has run (s1 holds `dst`) before their in-between step.
"""

import asyncio
from typing import Any, Optional
from uuid import UUID

import pytest

from backend import bulk_jobs, index_jobs
from backend.job_heartbeat import heartbeat_connector
from backend.job_runner import ServerWorker
from backend.tests import job_helpers, test_regions_spec, test_upgrade_paths
from backend.tests import test_write_keeps_type_spec as spec
from backend.tests.test_access_rule_spec import ADMIN
from backend.tests.test_bulk_jobs import finish
from backend.tests.test_regions_spec import Regions, post
from backend.tests.test_write_keeps_type_spec import (
    Metadata,
    add,
    bulk_set,
    everything,
    field_type,
    held,
    make,
    patch,
    refused_for,
)
from backend.tests.test_write_keeps_type_spec import (
    bulk_jobs as job_count,
)

database = test_upgrade_paths.database
regions_world = test_regions_spec.regions_world
pytestmark = spec.pytestmark


# --- A job run a unit at a time ---


def one_unit_a_run(r: Regions) -> ServerWorker:
    """A runner slot of the app's own for bulk jobs, whose time slice ends after one unit."""
    r.monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 1)
    return ServerWorker(
        r.database.pool,
        {bulk_jobs.KIND: bulk_jobs.handler(r.database.pool)},
        heartbeat_connect=heartbeat_connector(r.url),
        policies={bulk_jobs.KIND: bulk_jobs.POLICY},
        step_budget_seconds=1e-6,
    )


async def state(r: Regions, job_id: str) -> str:
    return await r.database.fetchval('SELECT state FROM jobs WHERE id = $1', UUID(job_id))


async def unit(r: Regions, worker: ServerWorker, job_id: str) -> None:
    """One unit of the job run and published; the job is given back, still to run."""
    assert await worker.run_once(), 'no bulk job to run'
    assert await state(r, job_id) == 'queued', await state(r, job_id)


async def run_out(r: Regions, worker: ServerWorker, job_id: str) -> str:
    """The job's units run until it ends (or no slot can claim it); its state then."""
    for _ in range(100):
        if await state(r, job_id) not in ('queued', 'running') or not await worker.run_once():
            break
    return await state(r, job_id)


async def asked(r: Regions, dataset_id: int, path: str, body: dict[str, Any]) -> str:
    """A job asked for through the route (202); its id."""
    response = await post(r, f'/api/datasets/{dataset_id}/{path}', body)
    assert response.status_code == 202, response.text
    return response.json()['job_id']


async def shown(r: Regions, job_id: str) -> str:
    """What GET /api/jobs/{id} shows of the job, as text."""
    response = await r.call(ADMIN, 'GET', f'/api/jobs/{job_id}')
    assert response.status_code == 200, response.text
    return response.text


async def failed_for_good(r: Regions, worker: ServerWorker, job_id: str, *words: str) -> None:
    """The job failed, its answer carrying `words`; it cannot be resumed, and it can be discarded."""
    assert await run_out(r, worker, job_id) == 'failed', ('the job did not fail', await shown(r, job_id))
    answer = await shown(r, job_id)
    for word in words:
        assert word in answer, (word, answer)
    resumed = await post(r, f'/api/jobs/{job_id}/resume', {})
    assert resumed.status_code != 202, ('a failed job was resumed', resumed.text)
    discarded = await post(r, f'/api/jobs/{job_id}/discard', {})
    assert discarded.status_code == 200, discarded.text


async def text_field(r: Regions) -> tuple[int, dict[str, int]]:
    """s0 (outside the jobs), s1, s2, s3: a text field `label`, a text field `code` and a `note`."""
    rows: dict[str, Metadata] = {f's{k}.jpg': {'label': f'l{k}', 'code': f'c{k}', 'note': f'n{k}'} for k in range(4)}
    dataset_id, ids = await make(r, 'jobs', rows)
    assert (await field_type(r, dataset_id, 'label'), await field_type(r, dataset_id, 'code')) == ('string', 'string')
    return dataset_id, ids


def targets(ids: dict[str, int]) -> list[int]:
    return [ids['s1.jpg'], ids['s2.jpg'], ids['s3.jpg']]


async def clear(r: Regions, dataset_id: int, name: str) -> None:
    response = await post(r, f'/api/datasets/{dataset_id}/fields/{name}/clear', {})
    assert response.status_code == 200, response.text


async def write(r: Regions, dataset_id: int, sample_id: int, body: dict[str, Any]) -> None:
    response = await patch(r, dataset_id, sample_id, body)
    assert response.status_code == 200, response.text


# --- 1.5 (review 7, J1): a set job's units judge what they write ---


def test_1_5_a_set_jobs_field_cleared_and_written_again_as_another_type_fails_the_job_at_its_next_unit(regions_world):
    """A per-sample job writes `label` "x" (a text field) and a new `other` on s1, s2, s3. After s1's unit, `label` is
    cleared and written again as a number on s0. s2's unit writes nothing and fails the job; s1's unit stays."""

    async def scenario(r):
        dataset_id, ids = await text_field(r)
        worker = one_unit_a_run(r)
        updates = [
            {'sample_id': sample_id, 'metadata': {'label': 'x', 'other': k}}
            for k, sample_id in enumerate(targets(ids), 1)
        ]
        job_id = await asked(r, dataset_id, 'samples/bulk-set', {'updates': updates, 'background': True})
        await unit(r, worker, job_id)
        assert await held(r, dataset_id, 's1.jpg', 'other') == '1'
        await clear(r, dataset_id, 'label')
        await write(r, dataset_id, ids['s0.jpg'], {'metadata': {'label': 5}})
        assert await field_type(r, dataset_id, 'label') == 'number'
        await failed_for_good(r, worker, job_id, 'value_does_not_fit', 'label')
        assert (await held(r, dataset_id, 's2.jpg', 'label'), await held(r, dataset_id, 's2.jpg', 'other')) == (
            None,
            None,
        )
        assert await held(r, dataset_id, 's3.jpg', 'other') is None
        assert await held(r, dataset_id, 's1.jpg', 'other') == '1'  # the unit before stays written

    regions_world(scenario)


def test_1_5_a_set_jobs_unit_converts_nothing_a_text_that_would_need_converting_fails_the_job(regions_world):
    """The job writes `code` "6", a text that fits the text field it was asked for. After s1's unit `code` is cleared
    and written again as a number: s2's unit does not convert "6" (that was the request's to do), it fails the job."""

    async def scenario(r):
        dataset_id, ids = await text_field(r)
        worker = one_unit_a_run(r)
        job_id = await asked(
            r,
            dataset_id,
            'samples/bulk-set',
            {'sample_ids': targets(ids), 'metadata': {'code': '6'}, 'background': True},
        )
        await unit(r, worker, job_id)
        assert await held(r, dataset_id, 's1.jpg', 'code') == '"6"'
        await clear(r, dataset_id, 'code')
        await write(r, dataset_id, ids['s0.jpg'], {'metadata': {'code': 5}})
        await failed_for_good(r, worker, job_id, 'value_does_not_fit', 'code')
        assert await held(r, dataset_id, 's2.jpg', 'code') is None
        assert await held(r, dataset_id, 's3.jpg', 'code') is None

    regions_world(scenario)


def test_1_5_a_set_jobs_new_field_pruned_and_typed_otherwise_before_its_first_unit_fails_the_job(regions_world):
    """The job's request registers `fresh` (a text, "x"); before its first unit a patch removing the key from a sample
    prunes the field no sample holds, and another write makes it a number field. The first unit fails the job."""

    async def scenario(r):
        dataset_id, ids = await text_field(r)
        worker = one_unit_a_run(r)
        job_id = await asked(
            r,
            dataset_id,
            'samples/bulk-set',
            {'sample_ids': targets(ids), 'metadata': {'fresh': 'x'}, 'background': True},
        )
        await write(r, dataset_id, ids['s0.jpg'], {'remove_metadata_keys': ['fresh']})
        await write(r, dataset_id, ids['s0.jpg'], {'metadata': {'fresh': 5}})
        assert await field_type(r, dataset_id, 'fresh') == 'number'
        await failed_for_good(r, worker, job_id, 'value_does_not_fit', 'fresh')
        for name in ('s1.jpg', 's2.jpg', 's3.jpg'):
            assert await held(r, dataset_id, name, 'fresh') is None, name

    regions_world(scenario)


def test_1_5_a_set_job_whose_field_keeps_its_type_runs_to_the_end(regions_world):
    """A pin: a write of the job's field in between, of the type the field has, changes nothing for the job."""

    async def scenario(r):
        dataset_id, ids = await text_field(r)
        worker = one_unit_a_run(r)
        job_id = await asked(
            r,
            dataset_id,
            'samples/bulk-set',
            {'sample_ids': targets(ids), 'metadata': {'label': 'x'}, 'background': True},
        )
        await unit(r, worker, job_id)
        await write(r, dataset_id, ids['s0.jpg'], {'metadata': {'label': 'y'}})
        assert await run_out(r, worker, job_id) == 'succeeded'
        assert [await held(r, dataset_id, f's{k}.jpg', 'label') for k in range(4)] == ['"y"', '"x"', '"x"', '"x"']

    regions_world(scenario)


async def mirror(r: Regions) -> tuple[int, dict[str, int]]:
    """s0 to s3 in a dataset made a mirror (its `mirrors` row, its fields the primary's, as
    test_protected_metadata_keys_spec makes one), where this server's own `@local.` fields are written."""
    rows: dict[str, Metadata] = {f's{k}.jpg': {'note': f'n{k}'} for k in range(4)}
    dataset_id, ids = await make(r, 'mirror-jobs', rows)
    await r.database.execute(
        'INSERT INTO mirrors (dataset_id, origin_dataset_id, feed_cursor) VALUES ($1, 7, 0)',
        dataset_id,
    )
    await r.database.execute("UPDATE dataset_fields SET owner = 'primary' WHERE dataset_id = $1", dataset_id)
    return dataset_id, ids


async def own_score(r: Regions, sample_id: int) -> Optional[str]:
    return await r.database.fetchval("SELECT (local_metadata -> 'score')::text FROM samples WHERE id = $1", sample_id)


def test_1_5_a_set_job_on_a_mirrors_own_field_typed_otherwise_before_its_first_unit_fails_the_job(regions_world):
    """J1's "a mirror's own fields the same": a job sets `@local.score` "x"; before its first unit a patch removing
    the key from a sample prunes the field no sample holds, and another write makes it a number field. The first
    unit fails the job, naming `@local.score`, and writes nothing."""

    async def scenario(r):
        dataset_id, ids = await mirror(r)
        worker = one_unit_a_run(r)
        job_id = await asked(
            r,
            dataset_id,
            'samples/bulk-set',
            {'sample_ids': targets(ids), 'metadata': {'@local.score': 'x'}, 'background': True},
        )
        await write(r, dataset_id, ids['s0.jpg'], {'remove_metadata_keys': ['@local.score']})
        await write(r, dataset_id, ids['s0.jpg'], {'metadata': {'@local.score': 5}})
        assert await field_type(r, dataset_id, '@local.score') == 'number'
        await failed_for_good(r, worker, job_id, 'value_does_not_fit', '@local.score')
        for name in ('s1.jpg', 's2.jpg', 's3.jpg'):
            assert await own_score(r, ids[name]) is None, name

    regions_world(scenario)


def test_1_5_a_set_job_on_a_mirrors_own_field_that_keeps_its_type_runs_to_the_end(regions_world):
    """A pin: a write of the job's own field in between, of the type it has, changes nothing for the job."""

    async def scenario(r):
        dataset_id, ids = await mirror(r)
        worker = one_unit_a_run(r)
        job_id = await asked(
            r,
            dataset_id,
            'samples/bulk-set',
            {'sample_ids': targets(ids), 'metadata': {'@local.score': 'x'}, 'background': True},
        )
        await unit(r, worker, job_id)
        await write(r, dataset_id, ids['s0.jpg'], {'metadata': {'@local.score': 'y'}})
        assert await run_out(r, worker, job_id) == 'succeeded'
        assert [await own_score(r, ids[f's{k}.jpg']) for k in range(4)] == ['"y"', '"x"', '"x"', '"x"']

    regions_world(scenario)


# --- 1.5 (review 7, K1): a rename's and a clone's units read their target's record ---


async def sources(r: Regions) -> tuple[int, dict[str, int]]:
    """`src`, a number field on s1, s2, s3; s0 has neither `src` nor `dst`."""
    rows: dict[str, Metadata] = {'s0.jpg': {'note': 'n0'}, **{f's{k}.jpg': {'src': k} for k in (1, 2, 3)}}
    dataset_id, ids = await make(r, 'renames', rows)
    assert await field_type(r, dataset_id, 'src') == 'number'
    return dataset_id, ids


async def field_job(r: Regions, dataset_id: int, operation: str) -> str:
    """A rename or clone of `src` onto the new `dst`, as a job; the target has the source's type at once."""
    job_id = await asked(r, dataset_id, f'fields/src/{operation}', {'new_name': 'dst', 'background': True})
    assert await field_type(r, dataset_id, 'dst') == 'number'
    return job_id


async def through_s1(r: Regions, worker: ServerWorker, job_id: str, dataset_id: int, operation: str) -> None:
    """Units run until s1's has run (at most three: s0's, which holds no `src` and changes nothing, comes first),
    and not s2's: s1 holds `dst`; a rename took its `src`, a clone left it; s2 is as it was."""
    for _ in range(3):
        if await held(r, dataset_id, 's1.jpg', 'dst') is not None:
            break
        await unit(r, worker, job_id)
    assert await held(r, dataset_id, 's1.jpg', 'dst') == '1', "s1's unit did not run"
    assert await held(r, dataset_id, 's1.jpg', 'src') == (None if operation == 'rename' else '1')
    await untouched(r, dataset_id, 's2.jpg', 2)


async def untouched(r: Regions, dataset_id: int, filepath: str, value: int) -> None:
    """The failing unit's sample is as before: its `src`, no `dst`."""
    assert (await held(r, dataset_id, filepath, 'src'), await held(r, dataset_id, filepath, 'dst')) == (
        str(value),
        None,
    )


@pytest.mark.parametrize('operation', ['rename', 'clone'])
def test_1_5_a_field_jobs_target_cleared_between_two_units_fails_the_job(regions_world, operation):
    """Way (a): the target cleared after s1's unit, with no other write; its record is gone. s2's unit fails the job,
    naming the target and the type the job gave it, and writes nothing."""

    async def scenario(r):
        dataset_id, _ = await sources(r)
        worker = one_unit_a_run(r)
        job_id = await field_job(r, dataset_id, operation)
        await through_s1(r, worker, job_id, dataset_id, operation)
        await clear(r, dataset_id, 'dst')
        await failed_for_good(r, worker, job_id, 'dst', 'number')
        await untouched(r, dataset_id, 's2.jpg', 2)
        await untouched(r, dataset_id, 's3.jpg', 3)
        # s1's unit stays: a rename took `src` off s1 (the clear then took its `dst`); a clone left `src`.
        assert await held(r, dataset_id, 's1.jpg', 'src') == (None if operation == 'rename' else '1')

    regions_world(scenario)


@pytest.mark.parametrize('operation', ['rename', 'clone'])
def test_1_5_a_field_jobs_target_cleared_and_written_as_another_type_fails_the_job(regions_world, operation):
    """Way (b), by a clear: after s1's unit the target is cleared and written again as text on s0. s2's unit fails
    the job, naming the target and both types, and writes nothing."""

    async def scenario(r):
        dataset_id, ids = await sources(r)
        worker = one_unit_a_run(r)
        job_id = await field_job(r, dataset_id, operation)
        await through_s1(r, worker, job_id, dataset_id, operation)
        await clear(r, dataset_id, 'dst')
        await write(r, dataset_id, ids['s0.jpg'], {'metadata': {'dst': 'x'}})
        assert await field_type(r, dataset_id, 'dst') == 'string'
        await failed_for_good(r, worker, job_id, 'dst', 'number', 'string')
        await untouched(r, dataset_id, 's2.jpg', 2)
        await untouched(r, dataset_id, 's3.jpg', 3)
        assert await held(r, dataset_id, 's0.jpg', 'dst') == '"x"'
        # s1's unit stays: a rename took `src` off s1 (the clear then took its `dst`); a clone left `src`.
        assert await held(r, dataset_id, 's1.jpg', 'src') == (None if operation == 'rename' else '1')

    regions_world(scenario)


@pytest.mark.parametrize('operation', ['rename', 'clone'])
def test_1_5_a_field_jobs_target_pruned_and_written_as_another_type_fails_the_job(regions_world, operation):
    """Way (b), by the prune after a key's removal: before the first unit, a patch removing `dst` from s0 prunes the
    target no sample holds, and a write makes it a text field. The job fails before it writes anything: no sample's
    `src` reaches `dst`."""

    async def scenario(r):
        dataset_id, ids = await sources(r)
        worker = one_unit_a_run(r)
        job_id = await field_job(r, dataset_id, operation)
        await write(r, dataset_id, ids['s0.jpg'], {'remove_metadata_keys': ['dst']})
        await write(r, dataset_id, ids['s0.jpg'], {'metadata': {'dst': 'x'}})
        assert await field_type(r, dataset_id, 'dst') == 'string'
        await failed_for_good(r, worker, job_id, 'dst', 'number', 'string')
        for k in (1, 2, 3):
            await untouched(r, dataset_id, f's{k}.jpg', k)

    regions_world(scenario)


@pytest.mark.parametrize('operation', ['rename', 'clone'])
def test_1_5_a_field_job_whose_target_keeps_its_record_runs_to_the_end(regions_world, operation):
    """A pin: a write of the target in between, of the type the job gave it, changes nothing for the job."""

    async def scenario(r):
        dataset_id, ids = await sources(r)
        worker = one_unit_a_run(r)
        job_id = await field_job(r, dataset_id, operation)
        await through_s1(r, worker, job_id, dataset_id, operation)
        await write(r, dataset_id, ids['s0.jpg'], {'metadata': {'dst': 7}})
        assert await run_out(r, worker, job_id) == 'succeeded'
        assert [await held(r, dataset_id, f's{k}.jpg', 'dst') for k in range(4)] == ['7', '1', '2', '3']
        assert await field_type(r, dataset_id, 'dst') == 'number'

    regions_world(scenario)


# --- 1.5 (join): every value of the request is judged; a field no sample holds is forgotten ---

MISSING = 999999
NOT_IN_THE_DATASET: dict[str, dict[str, Any]] = {
    'bulk-set-per-sample': {'updates': [{'sample_id': MISSING, 'metadata': {'n': 'cheap'}}]},
    'bulk-job-per-sample': {'updates': [{'sample_id': MISSING, 'metadata': {'n': 'cheap'}}], 'background': True},
    'bulk-set': {'sample_ids': [MISSING], 'metadata': {'n': 'cheap'}},
    'bulk-job': {'sample_ids': [MISSING], 'metadata': {'n': 'cheap'}, 'background': True},
}


@pytest.mark.parametrize('form', list(NOT_IN_THE_DATASET))
def test_1_5_a_value_for_a_sample_id_not_in_the_dataset_is_judged_too(regions_world, form):
    async def scenario(r):
        dataset_id, _ = await make(r, 'missing', {'a.jpg': {'n': 1}, 'b.jpg': {'n': 2}})
        before, jobs_before = await everything(r, dataset_id), await job_count(r)
        response = await bulk_set(r, dataset_id, NOT_IN_THE_DATASET[form])
        refused_for(response, 'n', 'number', 'cheap', {'id': MISSING})
        assert await everything(r, dataset_id) == before
        assert await job_count(r) == jobs_before

    regions_world(scenario)


def test_1_5_a_set_job_whose_filter_finds_no_sample_leaves_no_field_in_the_schema(regions_world):
    """A pin of the join: the field the job's request registered, which no sample holds when the job ends, goes."""

    async def scenario(r):
        dataset_id, _ = await make(r, 'filtered', {'a.jpg': {'n': 1, 'note': 'a'}})
        body = {'filters': {'field': 'note', 'operator': '=', 'value': 'nothing'}, 'metadata': {'fresh': 5}}
        response = await bulk_set(r, dataset_id, body)
        assert response.status_code == 202, response.text
        assert (await finish(r.database))['state'] == 'succeeded'
        assert await field_type(r, dataset_id, 'fresh') is None

    regions_world(scenario)


def test_1_5_a_set_job_cancelled_and_discarded_before_its_first_unit_leaves_no_field_in_the_schema(regions_world):
    """A pin of the join: the field the job's request registered, which no sample holds when the job is discarded,
    goes."""

    async def scenario(r):
        dataset_id, ids = await make(r, 'discarded', {'a.jpg': {'n': 1}})
        job_id = await asked(
            r,
            dataset_id,
            'samples/bulk-set',
            {'sample_ids': [ids['a.jpg']], 'metadata': {'fresh': 5}, 'background': True},
        )
        assert (await post(r, f'/api/jobs/{job_id}/cancel', {})).status_code == 200
        discarded = await post(r, f'/api/jobs/{job_id}/discard', {})
        assert discarded.status_code == 200, discarded.text
        assert await field_type(r, dataset_id, 'fresh') is None
        assert await held(r, dataset_id, 'a.jpg', 'fresh') is None

    regions_world(scenario)


async def cancelled_job_with_a_new_field(r: Regions) -> tuple[int, str]:
    """A set job whose request named the new field `fresh`, cancelled before its first unit."""
    dataset_id, ids = await make(r, 'discarded', {'a.jpg': {'n': 1}})
    job_id = await asked(
        r,
        dataset_id,
        'samples/bulk-set',
        {'sample_ids': [ids['a.jpg']], 'metadata': {'fresh': 5}, 'background': True},
    )
    assert (await post(r, f'/api/jobs/{job_id}/cancel', {})).status_code == 200
    return dataset_id, job_id


async def is_discarded(r: Regions, job_id: str) -> bool:
    """What the job's row says, read in a transaction of its own (so only what is committed)."""
    return await r.database.fetchval(
        "SELECT COALESCE(result, '{}'::jsonb) ? 'discarded' FROM jobs WHERE id = $1",
        UUID(job_id),
    )


def said_discarded(response: Any) -> None:
    assert response.status_code == 200, response.text
    assert response.json().get('discarded') is True, response.text


def test_1_5_a_discard_while_samples_are_being_added_is_committed_and_answers_discarded(regions_world):
    """(review 8, D3) The forgetting never fails a discard. A write adding samples is stood in for by a transaction of
    the test's own holding the dataset's field gate shared (as `lock_field_lifecycle` takes it) and kept open. The
    discard asked meanwhile is committed at once: the job's row says discarded while the gate is still held, the
    request either waiting for the gate (the forgetting) or already answered. Once the gate is let go the request has
    answered 200, discarded, and `fresh` is gone from the schema. Never an error for a busy gate, never a job left
    not discarded."""

    async def scenario(r):
        dataset_id, job_id = await cancelled_job_with_a_new_field(r)
        seen: dict[str, Any] = {}
        task: Optional[asyncio.Task] = None
        async with r.database.pool.acquire() as holder:
            transaction = holder.transaction()
            await transaction.start()
            try:
                await holder.execute('SELECT pg_advisory_xact_lock_shared(20261016, $1)', dataset_id)
                pid = await holder.fetchval('SELECT pg_backend_pid()')
                task = asyncio.create_task(post(r, f'/api/jobs/{job_id}/discard', {}))
                try:
                    async with asyncio.timeout(10):
                        while True:
                            seen = {
                                'discarded': await is_discarded(r, job_id),
                                'answered': task.done(),
                                'waiting for the gate': await r.database.fetchval(
                                    'SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database() '
                                    'AND $1::integer = ANY(pg_blocking_pids(pid)))',
                                    pid,
                                ),
                            }
                            if seen['answered'] and not seen['discarded']:
                                pytest.fail(f'the discard answered and the job is not discarded: {task.result().text}')
                            if seen['discarded'] and (seen['answered'] or seen['waiting for the gate']):
                                break
                            await asyncio.sleep(0.01)
                except TimeoutError:
                    pytest.fail(f'while the gate was held, for 10 seconds: {seen}')
                assert await is_discarded(r, job_id), seen  # committed while the gate is still held
            finally:
                await transaction.rollback()
        assert task is not None
        response = await asyncio.wait_for(task, 10)
        said_discarded(response)
        assert await is_discarded(r, job_id)
        assert await field_type(r, dataset_id, 'fresh') is None

    regions_world(scenario)


def test_1_5_a_discard_asked_again_of_a_discarded_job_answers_as_a_discard_does(regions_world):
    """(review 8, D3) The second discard runs the forgetting again, which changes nothing: it answers 200,
    discarded, not an error, and the field stays gone."""

    async def scenario(r):
        dataset_id, job_id = await cancelled_job_with_a_new_field(r)
        said_discarded(await post(r, f'/api/jobs/{job_id}/discard', {}))
        assert await field_type(r, dataset_id, 'fresh') is None
        said_discarded(await post(r, f'/api/jobs/{job_id}/discard', {}))
        assert await is_discarded(r, job_id)
        assert await field_type(r, dataset_id, 'fresh') is None

    regions_world(scenario)


# --- 1.5 (join): a promoted number field gives the same answers under every on_duplicate ---


async def promoted(r: Regions) -> int:
    """a.jpg and b.jpg with the number field `n`, indexed through the app's route."""
    dataset_id, _ = await make(r, 'indexed', {'a.jpg': {'n': 1, 'note': 'a'}, 'b.jpg': {'n': 2, 'note': 'b'}})
    response = await r.call(ADMIN, 'POST', f'/api/datasets/{dataset_id}/fields/n/promote', params={'wait': 'false'})
    assert response.status_code in (200, 202), response.text
    assert (await job_helpers.finish(r.database, index_jobs.FIELD_KIND))['state'] == 'succeeded'
    schema = (await r.call(ADMIN, 'GET', f'/api/datasets/{dataset_id}/schema')).json()
    assert [item['is_promoted'] for item in schema if item['name'] == 'n'] == [True], schema
    return dataset_id


PROMOTED_CASES: dict[str, tuple[Any, Optional[str]]] = {
    'no-number': ('abc', None),
    'leading-zero': ('07', None),
    'converts': ('4', '4'),
    'fits': (5, '5'),
}


@pytest.mark.parametrize('case', list(PROMOTED_CASES))
@pytest.mark.parametrize('mode', ['skip', 'update'])
def test_1_5_a_promoted_number_field_answers_a_new_sample_as_any_number_field_under_every_on_duplicate(
    regions_world,
    mode,
    case,
):
    """With `skip` and with `update` (`error` is test_write_keeps_type_spec_routes'): a text that is no number and
    "07" get 1.3's 422, never the index's own error; "4" is stored as the number 4; 5 as 5."""

    async def scenario(r):
        dataset_id = await promoted(r)
        sent, stored = PROMOTED_CASES[case]
        response = await add(r, dataset_id, {'new.jpg': {'n': sent}}, on_duplicate=mode)
        if stored is None:
            refused_for(response, 'n', 'number', sent, {'filepath': 'new.jpg'})
            assert await held(r, dataset_id, 'new.jpg', 'n') is None
        else:
            assert response.status_code == 200, response.text
            assert await held(r, dataset_id, 'new.jpg', 'n') == stored

    regions_world(scenario)


@pytest.mark.parametrize(('sent', 'stored'), [('4', '4'), ('abc', None)], ids=['converts', 'no-number'])
def test_1_5_a_promoted_number_field_answers_an_update_of_a_sample_it_has_as_any_number_field(
    regions_world,
    sent,
    stored,
):
    async def scenario(r):
        dataset_id = await promoted(r)
        response = await add(r, dataset_id, {'b.jpg': {'n': sent, 'note': 'b'}}, on_duplicate='update')
        if stored is None:
            refused_for(response, 'n', 'number', sent, {'filepath': 'b.jpg'})
            assert await held(r, dataset_id, 'b.jpg', 'n') == '2'
        else:
            assert response.status_code == 200, response.text
            assert await held(r, dataset_id, 'b.jpg', 'n') == stored

    regions_world(scenario)


@pytest.mark.parametrize('mode', ['skip', 'error'])
def test_1_5_a_promoted_fields_duplicate_not_written_is_not_judged(regions_world, mode):
    """A pin: b.jpg is there already; sent again with "abc" under skip (or error) it is not written, not judged, and
    the request passes (error: the duplicates' 409), the new sample beside it added."""

    async def scenario(r):
        dataset_id = await promoted(r)
        rows: dict[str, Metadata] = {'b.jpg': {'n': 'abc'}, 'c.jpg': {'n': 3}}
        response = await add(r, dataset_id, rows, on_duplicate=mode)
        assert response.status_code == (200 if mode == 'skip' else 409), response.text
        assert await held(r, dataset_id, 'b.jpg', 'n') == '2'
        assert await held(r, dataset_id, 'c.jpg', 'n') == '3'

    regions_world(scenario)


# --- 1.11: a clear is as today beside an unfinished set job ---


@pytest.mark.parametrize('name', ['n', 'k'], ids=['the-jobs-field', 'another-field'])
def test_1_11_a_clear_is_not_refused_while_a_set_job_on_the_dataset_is_unfinished(regions_world, name):
    """A pin: the line that refused it was withdrawn (review 7)."""

    async def scenario(r):
        dataset_id, ids = await make(r, 'clearing', {'a.jpg': {'n': 1, 'k': 10}, 'b.jpg': {'n': 2, 'k': 20}})
        await asked(
            r,
            dataset_id,
            'samples/bulk-set',
            {'sample_ids': [ids['a.jpg']], 'metadata': {'n': 3}, 'background': True},
        )
        response = await post(r, f'/api/datasets/{dataset_id}/fields/{name}/clear', {})
        assert response.status_code == 200, response.text
        assert await held(r, dataset_id, 'b.jpg', name) is None

    regions_world(scenario)


# --- A sample deleted between the request's read and its insert (1.8, review 8 D1; 1.5, build 2) ---


async def with_a_delete_in_flight(r: Regions, sample_id: int, send: Any) -> Any:
    """`send()`'s answer when the sample's delete is in flight as it runs: deleted by a transaction of the test's own,
    which commits once the request waits on it."""
    async with r.database.pool.acquire() as holder:
        transaction = holder.transaction()
        await transaction.start()
        try:
            await holder.execute('DELETE FROM samples WHERE id = $1', sample_id)
            pid = await holder.fetchval('SELECT pg_backend_pid()')
            task = asyncio.create_task(send())
            async with asyncio.timeout(10):
                while not await r.database.fetchval(
                    'SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database() '
                    'AND $1::integer = ANY(pg_blocking_pids(pid)))',
                    pid,
                ):
                    if task.done():
                        pytest.fail(f'the request answered without waiting on the delete: {task.result().text}')
                    await asyncio.sleep(0.01)
        except BaseException:
            await transaction.rollback()
            raise
        await transaction.commit()
    return await asyncio.wait_for(task, 10)


async def none_written(r: Regions, dataset_id: int, *filepaths: str) -> None:
    present = await spec.ids_of(r, dataset_id)
    assert not set(filepaths) & set(present), ('written', sorted(present))


D1_CASES: dict[str, tuple[Any, Optional[str]]] = {'misfit': ('cheap', None), 'number-text': ('4', '4')}


@pytest.mark.parametrize('case', list(D1_CASES))
def test_1_8_a_stored_value_sent_back_while_its_sample_is_deleted_gets_the_409_and_the_retry_is_judged(
    regions_world,
    case,
):
    """(review 8, D1) b.jpg holds, put in by SQL, a value its number field does not take ("cheap", or the text "4").
    Added again with update, the value sent back unchanged passes by 1.8; the sample is deleted before the insert,
    which would add it as a new sample. The request writes nothing (neither b.jpg nor c.jpg beside it) and answers
    the 409 `sample_deleted_meanwhile` with `Retry-After: 1`. Sent again, it meets no stored sample: "cheap" gets
    1.3's 422, and "4" is added as the number 4."""

    async def scenario(r):
        dataset_id, ids = await make(r, 'deleted', {'a.jpg': {'n': 1, 'note': 'a'}, 'b.jpg': {'n': 2, 'note': 'b'}})
        stored, converted = D1_CASES[case]
        await spec.plant(r, ids['b.jpg'], 'n', stored)
        rows: dict[str, Metadata] = {'b.jpg': {'n': stored, 'note': 'changed'}, 'c.jpg': {'n': 3}}

        def send() -> Any:
            return add(r, dataset_id, rows, on_duplicate='update')

        response = await with_a_delete_in_flight(r, ids['b.jpg'], send)
        assert response.status_code == 409, response.text
        assert response.json().get('code') == 'sample_deleted_meanwhile', response.text
        assert response.headers.get('Retry-After') == '1', dict(response.headers)
        await none_written(r, dataset_id, 'b.jpg', 'c.jpg')
        retried = await send()
        if converted is None:
            refused_for(retried, 'n', 'number', stored, {'filepath': 'b.jpg'})
            await none_written(r, dataset_id, 'b.jpg', 'c.jpg')
        else:
            assert retried.status_code == 200, retried.text
            assert await held(r, dataset_id, 'b.jpg', 'n') == converted
            assert await held(r, dataset_id, 'c.jpg', 'n') == '3'

    regions_world(scenario)


@pytest.mark.parametrize('mode', ['skip', 'error'])
def test_1_5_a_duplicate_deleted_before_the_insert_is_judged_after_all(regions_world, mode):
    """(build 2) b.jpg is stored, so the request takes it for a duplicate and does not judge its "cheap" (a plain
    number field, not an indexed one, so no index can answer first). The sample is deleted before the insert, which
    then writes it after all: the request looks once more, rolls back, and answers 1.3's 422 naming `n` and b.jpg;
    nothing is written (nor c.jpg beside it)."""

    async def scenario(r):
        dataset_id, ids = await make(r, 'deleted', {'a.jpg': {'n': 1}, 'b.jpg': {'n': 2}})
        rows: dict[str, Metadata] = {'b.jpg': {'n': 'cheap'}, 'c.jpg': {'n': 3}}

        def send() -> Any:
            return add(r, dataset_id, rows, on_duplicate=mode)

        response = await with_a_delete_in_flight(r, ids['b.jpg'], send)
        refused_for(response, 'n', 'number', 'cheap', {'filepath': 'b.jpg'})
        await none_written(r, dataset_id, 'b.jpg', 'c.jpg')

    regions_world(scenario)
