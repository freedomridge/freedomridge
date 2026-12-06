"""Image metrics as a server job (contract g14, first pull request), part two: one run a dataset (rule 1.4). Written
from the contract, not from the code; the world, the dataset and how a run is run are in test_image_metrics_spec.py.

As section 9 pins it: the other `recompute` is refused 409 `image_metrics_running` with the run's `job_id` (9.6);
another user with edit level who asks gets the run's id, 202 even when it ended within the five seconds, may follow
and cancel it, and reads no result (9.7).

Where the contract leaves a point open, these tests read it this way:
- "It answers with that run": the request's answer carries the unfinished run's id (202, the request answering at
  once); no second job of kind image_metrics is made.
- "Any user with edit level on the dataset may cancel it": POST /api/jobs/{id}/cancel answers 200 for a user with
  edit on the dataset who did not start the run, and the run is asked to stop (cancel_requested, or cancelled); a
  user with view or tag is refused (403) and the run is not asked to stop.
- "May follow it": GET /api/jobs/{id} answers that user 200 with the run's progress; "reads no result": its
  `result` is null (or absent) there.
"""

import asyncio
from uuid import UUID

import pytest

from backend import job_wait
from backend.tests import image_metrics_seams as seams
from backend.tests import test_image_metrics_spec as spec
from backend.tests.test_access_rule_spec import ADMIN, GUEST, OTHER_POWER, POWER
from backend.tests.test_image_metrics_spec import (
    FOUR,
    GRADIENT,
    PHOTO,
    RUNNING,
    add_image,
    ask,
    asked,
    blocked_or_done,
    cancel,
    farm,
    held_at,
    holds_none,
    holds_the_numbers_of,
    naming_a_job,
    ok,
    result_of,
    run_out,
    runs,
    state,
    unit,
    unit_worker,
    upkeep,
)

database = spec.database
regions_world = spec.regions_world
pytestmark = spec.pytestmark


async def asked_by(r, dataset_id: int, user: int, *, recompute: bool = False) -> str:
    return await asked(r, dataset_id, recompute=recompute, user=user)


def test_1_4_a_run_started_by_one_user_answers_another_users_request_with_the_same_recompute(regions_world):
    """Two users with edit: the second's request while the first's run is queued starts no other run and answers with
    it; with the other `recompute` it is refused (409) naming the run."""

    async def scenario(r):
        f = await farm(r, (PHOTO, GRADIENT))
        await r.share(f.dataset_id, POWER, 'edit')
        await r.share(f.dataset_id, OTHER_POWER, 'edit')
        job_id = await asked_by(r, f.dataset_id, POWER)
        assert await asked_by(r, f.dataset_id, OTHER_POWER) == job_id
        naming_a_job(await ask(r, f.dataset_id, recompute=True, user=OTHER_POWER), job_id, RUNNING)
        assert await runs(r, f.dataset_id) == [job_id]

    regions_world(scenario)


def test_1_4_a_run_asked_with_recompute_answers_the_same_and_refuses_the_default(regions_world):
    async def scenario(r):
        f = await farm(r, (PHOTO,))
        job_id = await asked(r, f.dataset_id, recompute=True)
        assert await asked(r, f.dataset_id, recompute=True) == job_id
        naming_a_job(await ask(r, f.dataset_id), job_id, RUNNING)
        assert await runs(r, f.dataset_id) == [job_id]

    regions_world(scenario)


@pytest.mark.parametrize(('level', 'may'), [('view', False), ('tag', False), ('edit', True), ('manage', True)])
def test_1_4_any_user_with_edit_level_may_cancel_the_run_whoever_started_it(regions_world, level, may):
    """The run is the dataset's, not its starter's: a user who did not start it may cancel it with edit level (or
    manage), not with view or tag."""

    async def scenario(r):
        f = await farm(r, (PHOTO,))
        await r.share(f.dataset_id, POWER, 'edit')
        await r.share(f.dataset_id, OTHER_POWER, level)
        job_id = await asked_by(r, f.dataset_id, POWER)
        response = await cancel(r, job_id, OTHER_POWER)
        stopping = await spec.asked_to_stop(r, job_id)
        if may:
            assert response.status_code == 200, response.text
            assert stopping, await spec.job(r, job_id)
        else:
            assert response.status_code == 403, response.text
            assert not stopping, await spec.job(r, job_id)

    regions_world(scenario)


def test_1_4_a_viewer_may_not_cancel_the_run(regions_world):
    async def scenario(r):
        f = await farm(r, (PHOTO,))
        await r.share(f.dataset_id, GUEST, 'view')
        job_id = await asked(r, f.dataset_id)
        response = await cancel(r, job_id, GUEST)
        assert response.status_code in (403, 404), response.text
        assert await state(r, job_id) == 'queued'

    regions_world(scenario)


def test_1_4_a_request_while_the_run_is_started_answers_with_it_and_after_its_end_starts_another(regions_world):
    """A run that has done a unit and been given back is unfinished (started): a request answers with it. Once it has
    ended, a request starts a new run."""

    async def scenario(r):
        f = await farm(r, (PHOTO, GRADIENT))
        seams.one_sample_a_unit(r)
        job_id = await asked(r, f.dataset_id)
        worker = unit_worker(r)
        await unit(r, worker, job_id)
        assert await r.database.fetchval('SELECT started_at IS NOT NULL FROM jobs WHERE id = $1', UUID(job_id))
        assert await asked(r, f.dataset_id) == job_id
        async with upkeep(r):
            assert await run_out(r, worker, job_id) == 'succeeded'
        second = await asked(r, f.dataset_id)
        assert second != job_id
        assert await runs(r, f.dataset_id) == [job_id, second]

    regions_world(scenario)


def test_1_4_a_request_after_a_sample_was_added_answers_with_the_unfinished_run_and_the_next_run_takes_it(
    regions_world,
):
    """A sample added while the run is queued: a request answers with that run, which does not take the new sample
    (2.1). The sample lacks the numbers when the run ends; the next run computes it."""

    async def scenario(r):
        f = await farm(r, FOUR)
        job_id = await asked(r, f.dataset_id)
        added = await add_image(r, f, 'late.png')
        assert await asked(r, f.dataset_id) == job_id
        worker = unit_worker(r)
        async with upkeep(r):
            assert await run_out(r, worker, job_id) == 'succeeded'
            assert (await result_of(r, job_id)).computed == len(FOUR)
            await holds_none(r, added)
            second = await asked(r, f.dataset_id)
            assert second != job_id
            assert await run_out(r, worker, second) == 'succeeded'
        found = await result_of(r, second)
        assert (found.computed, found.had_numbers) == (1, len(FOUR)), found
        await holds_the_numbers_of(r, f, 'late.png')

    regions_world(scenario)


def test_1_4_on_cue_two_requests_at_the_same_moment_make_one_run(regions_world):
    """The first request is held after its checks, under the lock of 1.4; the second, sent meanwhile, waits for that
    lock. Once the first goes on, both answer with the one run."""

    async def scenario(r):
        f = await farm(r, (PHOTO,))
        spec.answer_at_once(r)
        async with seams.paused(r, seams.RUN_REQUEST) as pause:
            first = asyncio.create_task(ask(r, f.dataset_id))
            await held_at(pause, first)
            second = asyncio.create_task(ask(r, f.dataset_id, user=ADMIN))
            await blocked_or_done(r, second)
            assert not second.done(), ('the second request did not wait for the first', second.result().text)
            pause.go.set()
            answers = await asyncio.wait_for(asyncio.gather(first, second), 60)
        ids = [str((await ok(answer, 202))['job_id']) for answer in answers]
        assert ids[0] == ids[1], ids
        assert await runs(r, f.dataset_id) == [ids[0]]

    regions_world(scenario)


def test_1_4_on_cue_two_requests_at_the_same_moment_with_different_recompute_make_one_run_and_one_refusal(
    regions_world,
):
    async def scenario(r):
        f = await farm(r, (PHOTO,))
        spec.answer_at_once(r)
        async with seams.paused(r, seams.RUN_REQUEST) as pause:
            first = asyncio.create_task(ask(r, f.dataset_id))
            await held_at(pause, first)
            second = asyncio.create_task(ask(r, f.dataset_id, recompute=True))
            await blocked_or_done(r, second)
            pause.go.set()
            accepted, refused = await asyncio.wait_for(asyncio.gather(first, second), 60)
        job_id = str((await ok(accepted, 202))['job_id'])
        naming_a_job(refused, job_id, RUNNING)
        assert await runs(r, f.dataset_id) == [job_id]

    regions_world(scenario)


def test_9_7_another_editor_follows_the_run_reads_no_result_and_gets_its_id_even_when_it_ends_in_the_wait(
    regions_world,
):
    """A run started by one user with edit; another with edit asks while it is queued, that request held after its
    check (it found the run unfinished) while a runner runs the run to its end; the request then goes on, within its
    five seconds (made long here): the answer is 202 with the run's id, not its end. That user may follow the run and
    reads no result; its starter reads it."""

    async def scenario(r):
        f = await farm(r, (PHOTO, GRADIENT))
        await r.share(f.dataset_id, POWER, 'edit')
        await r.share(f.dataset_id, OTHER_POWER, 'edit')
        job_id = await asked_by(r, f.dataset_id, POWER)
        r.monkeypatch.setattr(job_wait, 'ANSWER_SECONDS', 120)
        async with seams.paused(r, seams.RUN_REQUEST) as pause:
            asking = asyncio.create_task(ask(r, f.dataset_id, user=OTHER_POWER))
            await held_at(pause, asking)
            async with upkeep(r, runs_too=True):
                for _ in range(2400):
                    if await state(r, job_id) not in ('queued', 'running'):
                        break
                    await asyncio.sleep(0.05)
            assert await state(r, job_id) == 'succeeded'
            pause.go.set()
            answer = await asyncio.wait_for(asking, 60)
        assert answer.status_code == 202 and str(answer.json()['job_id']) == job_id, answer.text
        assert await runs(r, f.dataset_id) == [job_id]
        followed = await spec.job(r, job_id, OTHER_POWER)
        assert followed['state'] == 'succeeded' and followed.get('result') is None, followed
        assert followed['progress']['done'] == followed['progress']['total'] == 2, followed
        started = await spec.job(r, job_id, POWER)
        assert spec.read_result(started['result']).computed == 2

    regions_world(scenario)
