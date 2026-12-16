"""A compute worker computes image metrics (contract g14b), part one: when a unit is offered and to whom (rules 1.1 to
1.4, 2.1 to 2.3, 3.1, 10.2, 11.1, 11.2): tests T1, T2 (a scripted worker), T3, T5 (with T2), T18, T29, T31 and T36 of
the contract's section 14. Written from the contract, not from the code; the world is in
image_metrics_worker_spec_helpers.py.

On the code before the change no worker can register for `image_metrics` (400), so every test that needs one fails
there; T1, T3's map-re-fit-only case and T29's first two cases pin what is kept and pass.
"""

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest

from backend import compute_launcher, image_metrics, job_queue
from backend.tests import image_metrics_seams as seams
from backend.tests import test_image_metrics_spec as spec
from backend.tests.image_metrics_worker_spec_helpers import (
    COMPUTING,
    FINAL,
    KIND,
    OFFERED,
    ONE_MACHINE,
    REFIT,
    SERVER_ONLY,
    TWELVE_HOURS,
    UNFINISHED,
    assert_not_offered,
    ended,
    files_named,
    hold_passes,
    holds_numbers,
    holds_some_numbers,
    image_farm,
    job_row,
    message,
    models_dir,
    numbers_of,
    offer_made,
    pinned,
    png_of,
    ready_now,
    run_to_end,
    runner,
    scripted,
    server_slots,
    shown,
    started,
    step,
    step_until,
    unit_path,
)
from backend.tests.lane_order_spec_helpers import launcher_on
from backend.tests.test_access_rule_spec import ADMIN, OTHER_ADMIN, POWER
from backend.tests.test_image_metrics_spec import FOUR, METRICS, farm, holds_none, holds_the_numbers_of
from backend.tests.test_regions_spec import Regions

database = spec.database
regions_world = spec.regions_world
pytestmark = spec.pytestmark


async def server_only_to_the_end(r: Regions, slot: Any, job_id: str, *, seconds: float = 180) -> None:
    """Steps the run to its end, every step checked: never placed for compute, no unit's file ever written."""
    deadline = time.monotonic() + seconds
    while (row := await job_row(r, job_id))['state'] in UNFINISHED:
        assert time.monotonic() < deadline, ('the run did not end in time', row)
        assert row['placement'] == 'server', row
        assert not unit_path(job_id).exists(), unit_path(job_id)
        if row['state'] == 'queued':
            await ready_now(r, job_id)
        if not await step(slot):
            await asyncio.sleep(0.05)
    assert row['placement'] == 'server', row
    assert files_named(job_id, 'unit.json') == []


def test_t01_pin_with_no_worker_registered_for_the_kind_a_run_completes_as_today(regions_world):
    """T1 (rule 1.3), a pin: a deployment with no compute worker registered for image metrics runs a run exactly as
    today: its job never placed for compute, no unit's file written, the result today's eleven keys (no
    `answers_refused`, 16.5), the four computed."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        f = await farm(r, FOUR)
        job_id = await started(r, f.dataset_id)
        slot = runner(r, ONE_MACHINE)
        async with spec.upkeep(r):
            await server_only_to_the_end(r, slot, job_id)
        found = spec.read_result((await shown(r, job_id))['result'])  # today's keys, exactly
        assert (found.computed, found.counted) == (len(FOUR), len(FOUR)), found
        for name in FOUR:
            await holds_the_numbers_of(r, f, name)

    regions_world(scenario)


async def t02_scenario(r: Regions, placements: tuple[str, ...]) -> None:
    """T2 with a scripted worker, on a runner taking `placements`."""
    models_dir(r)
    f = await farm(r, FOUR)
    worker = await scripted(r)
    job_id = await started(r, f.dataset_id)
    slot = runner(r, placements)
    async with spec.upkeep(r):
        content = await offer_made(r, slot, job_id, unit=1)
        # 16.1: the ids to read, ascending, and what the worker needs to know (5.2).
        assert content['ids'] == sorted(f.ids[name] for name in FOUR), content
        assert content['seconds'] == pinned(image_metrics, 'WORKER_UNIT_SECONDS') == 60, content
        assert content['image_seconds'] == image_metrics.unit_deadline(), content
        assert content['memory_wait_seconds'] == image_metrics.MEMORY_WAIT_SECONDS, content
        assert content['server_reads'] == pinned(image_metrics, 'SERVER_READS'), content
        # 2.2: the offer writes nothing to samples and moves no count.
        for name in FOUR:
            await holds_none(r, f.ids[name])
        assert (await job_row(r, job_id))['progress_done'] in (0, None)
        job = await worker.claimed(job_id)
        assert await message(r, job_id) == COMPUTING
        assert await worker.unit(job) == content  # the same file, through the files route
        await worker.answers(job)
        handed = await job_row(r, job_id)
        assert (handed['state'], handed['placement'], handed['failures']) == ('queued', 'server', 0), handed
        assert await run_to_end(r, slot, job_id) == 'succeeded'
    found, refused = await ended(r, job_id)
    assert refused is None, refused
    assert (found.computed, found.counted) == (len(FOUR), len(FOUR)), found
    for name in FOUR:
        await holds_the_numbers_of(r, f, name)  # the SDK's own function's numbers, stored exactly


def test_t02_a_free_worker_gets_the_unit_and_its_answer_is_stored(regions_world):
    """T2 (rules 1.2, 2.1, 2.2, 5.1, 7.4, 7.5), a scripted worker, on one machine (a runner taking both placements):
    with a free worker that may take the run, the first unit is offered (its file names the ids and what the worker
    needs), the worker claims it (the message says a compute worker is computing), answers with the numbers the SDK's
    function gives, and the server stores them exactly; the run ends as today."""
    regions_world(lambda r: t02_scenario(r, ONE_MACHINE))


def test_t05_t02_on_a_deployment_whose_runner_takes_server_only(regions_world):
    """T5 with T2: the same on a deployment whose runner takes `server` only (JOB_RUNNER_PLACEMENTS=server, its slots
    recording so): the server still computes image metrics where needed, and a worker still gets the unit (0.1)."""

    async def scenario(r: Regions) -> None:
        await server_slots(r, SERVER_ONLY)
        await t02_scenario(r, SERVER_ONLY)

    regions_world(scenario)


NO_OFFER = (
    'owner_a_power_user_who_cannot_edit',
    'the_worker_holds_a_job',
    'registered_for_map_refits_only',
    'last_heard_from_over_60_seconds_ago',
    'owner_deactivated',
    'the_unit_has_nothing_to_read',
)


@pytest.mark.parametrize('case', NO_OFFER)
def test_t03_no_offer_without_a_free_worker_that_may_take_the_run(regions_world, case):
    """T3 (Words; rules 1.2, 10.2): no unit is offered, each case alone: the worker's owner is a power user with tag
    (not edit) on the dataset; the worker holds a job; it registered for map re-fits only (a pin); it was last heard
    from 61 seconds ago; its owner is deactivated; the unit has nothing to read (every sample has the numbers). The
    server computes, the job is never placed for compute, no unit's file is written, and the run ends as today."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        nothing = case == 'the_unit_has_nothing_to_read'
        metadata = {name: dict.fromkeys(METRICS, 1.5) for name in FOUR} if nothing else None
        f = await farm(r, FOUR, metadata=metadata)
        owner = {'owner_a_power_user_who_cannot_edit': POWER, 'owner_deactivated': OTHER_ADMIN}.get(case, ADMIN)
        if owner == POWER:
            await r.share(f.dataset_id, POWER, 'tag')
        kinds = (REFIT,) if case == 'registered_for_map_refits_only' else (KIND,)
        worker = await scripted(r, owner, kinds)
        if case == 'the_worker_holds_a_job':
            other = await job_queue.enqueue_job(r.database.pool, 'g14b_another_kind', placement='compute')
            await r.database.execute('UPDATE workers SET current_job_id = $2 WHERE id = $1', worker.id, other['id'])
        elif case == 'last_heard_from_over_60_seconds_ago':
            await worker.silent(61)
        elif case == 'owner_deactivated':
            await r.database.execute('UPDATE users SET is_active = FALSE WHERE id = $1', OTHER_ADMIN)
        job_id = await started(r, f.dataset_id)
        slot = runner(r, ONE_MACHINE)
        async with spec.upkeep(r):
            assert await step(slot)
            await assert_not_offered(r, job_id)
            assert not unit_path(job_id).exists()
            if case in ('owner_a_power_user_who_cannot_edit', 'registered_for_map_refits_only'):
                assert await worker.claim() is None
            await server_only_to_the_end(r, slot, job_id)
        found, refused = await ended(r, job_id)
        assert refused is None, refused
        if nothing:
            assert (found.had_numbers, found.computed) == (len(FOUR), 0), found
        else:
            assert (found.computed, found.counted) == (len(FOUR), len(FOUR)), found

    regions_world(scenario)


DOOMED = 'doomed.png'


def test_t18_after_a_lost_server_unit_its_suspects_are_computed_alone_by_the_server_before_any_offer(regions_world):
    """T18 (rule 1.1, review 1 S2): the run's first unit (one sample a unit) is lost, its computing process killed
    once as the out-of-memory killer would; the try fails naming its suspect. Then a free worker registers. The next
    step computes the suspect alone on the server (it holds its numbers) and offers nothing; only the step after it
    offers a unit, which does not hold the suspect."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        f = await image_farm(r, [DOOMED, 'a.png', 'b.png', 'c.png'])
        seams.one_sample_a_unit(r)
        seams.computing_killed(r, DOOMED, times=1)
        job_id = await started(r, f.dataset_id)
        slot = runner(r, ONE_MACHINE)

        async def lost_once() -> bool:
            return (await job_row(r, job_id))['failures'] == 1

        async with spec.upkeep(r):
            await step_until(r, slot, job_id, lost_once, 'the lost unit')
            lost = await job_row(r, job_id)
            assert (lost['state'], lost['failures']) == ('queued', 1), lost
            assert f.ids[DOOMED] in (lost['error'] or {}).get('suspects', []), lost['error']
            await scripted(r)
            doomed = [f.ids[DOOMED]]
            await step_until(r, slot, job_id, lambda: holds_some_numbers(r, doomed), 'the suspect', no_offer=True)
            await assert_not_offered(r, job_id)
            assert not unit_path(job_id).exists()
            await holds_numbers(r, f.ids[DOOMED], numbers_of(Path(f.paths[DOOMED]).read_bytes()))
            content = await offer_made(r, slot, job_id, unit=1)
            assert f.ids[DOOMED] not in content['ids'], content

    regions_world(scenario)


@pytest.mark.parametrize(
    'case',
    ['pin_no_worker_the_launcher_on', 'pin_a_worker_for_map_refits_only', 'an_image_metrics_worker_the_launcher_on'],
)
def test_t29_a_run_is_never_among_the_launchers_waiting_jobs(regions_world, case):
    """T29 (rules 10.1, 10.2): with on-demand workers on and no worker (a pin), a run never appears among the
    launcher's waiting jobs, its waiting counted from an hour back included; with a worker registered for map re-fits
    only (a pin) it is never offered a unit; and with an image metrics worker and the launcher on, an offer that waits
    is not among them either (a run never starts a machine)."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        f = await farm(r, FOUR)
        if case != 'pin_a_worker_for_map_refits_only':
            await launcher_on(r.database, r.monkeypatch)
        worker = None
        if case == 'pin_a_worker_for_map_refits_only':
            worker = await scripted(r, kinds=(REFIT,))
        elif case == 'an_image_metrics_worker_the_launcher_on':
            worker = await scripted(r)
        job_id = await started(r, f.dataset_id)
        slot = runner(r, SERVER_ONLY)

        async def not_waiting() -> None:
            waiting = await compute_launcher.waiting_jobs(r.database.pool, {'wait_minutes': 0})
            assert job_id not in {str(row['id']) for row in waiting}, waiting

        await not_waiting()
        async with spec.upkeep(r):
            if case == 'an_image_metrics_worker_the_launcher_on':
                await offer_made(r, slot, job_id, unit=1)
                await hold_passes(r, job_id, 50)  # the offer has waited 50 seconds: still within its hold
                await not_waiting()
                assert worker is not None
                job = await worker.claimed(job_id)
                await worker.answers(job)
                assert await run_to_end(r, slot, job_id) == 'succeeded'
            else:
                assert await step(slot)
                await not_waiting()
                await r.database.execute(
                    "UPDATE jobs SET updated_at = updated_at - interval '1 hour', "
                    "available_at = available_at - interval '1 hour' WHERE id = $1::uuid",
                    job_id,
                )
                await not_waiting()
                await server_only_to_the_end(r, slot, job_id)
                if worker is not None:
                    assert await worker.claim() is None
        await not_waiting()

    regions_world(scenario)


def no_twelve_hours(found: dict[str, Any]) -> None:
    """No text of the job's row says the 12-hour rule's words (rule 11.2)."""
    shown_ = {
        'message': found['progress']['message'],
        **{key: found.get(key) for key in ('waiting_for', 'error', 'result')},
    }
    text = json.dumps(shown_).lower()
    assert not all(words in text for words in TWELVE_HOURS), found
    assert 'cancelled if none starts it' not in text, found


def test_t31_the_jobs_row_says_offered_and_computing_and_never_the_12_hour_sentence(regions_world):
    """T31 (rules 11.1, 11.2, 16.6), on a deployment where nothing can run compute work (its runner takes server only,
    no map re-fit worker, on-demand off): queued, the run says nothing of a compute worker; while its offer waits the
    message is exactly 'Offered to a compute worker'; from the worker's claim on, 'A compute worker is computing' (the
    scripted worker sends no message); a worker's own heartbeat message replaces it while it waits; at no moment does
    the job's row say the 12-hour sentence."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        await server_slots(r, SERVER_ONLY)
        f = await image_farm(r, [f'p{index}.png' for index in range(4)])
        seams.one_sample_a_unit(r)
        worker = await scripted(r)
        job_id = await started(r, f.dataset_id)
        no_twelve_hours(await shown(r, job_id))
        slot = runner(r, SERVER_ONLY)
        async with spec.upkeep(r):
            await offer_made(r, slot, job_id, unit=1)
            no_twelve_hours(await shown(r, job_id))
            job = await worker.claimed(job_id)
            assert await message(r, job_id) == COMPUTING
            no_twelve_hours(await shown(r, job_id))
            waiting = (
                f"Image metrics: 0 of 4 samples examined; waiting for memory for sample {f.ids['p0.png']}: it needs "
                '2048 MiB; 1024 MiB were free when it began to wait'
            )
            beat = await worker.heartbeat(job, waiting)
            assert beat.status_code == 200, beat.text
            assert await message(r, job_id) == waiting
            await worker.answers(job)
            no_twelve_hours(await shown(r, job_id))
            deadline = time.monotonic() + 180
            while (await job_row(r, job_id))['state'] not in FINAL:
                assert time.monotonic() < deadline, await shown(r, job_id)
                no_twelve_hours(await shown(r, job_id))
                row = await job_row(r, job_id)
                if row['state'] == 'queued' and row['placement'] == 'compute':
                    assert await message(r, job_id) == OFFERED
                    await worker.answers(await worker.claimed(job_id))
                    continue
                await ready_now(r, job_id)
                if not await step(slot):
                    await asyncio.sleep(0.05)
        no_twelve_hours(await shown(r, job_id))
        assert (await shown(r, job_id))['state'] == 'succeeded'

    regions_world(scenario)


def test_t36_an_offer_made_while_the_server_waits_for_memory_on_a_sample_starts_at_it_and_drops_the_wait(
    regions_world,
):
    """T36 (rule 1.4, 17.16): the server's memory (g14's seams) leaves 1 MiB free of a most of 64 MiB, and big.png
    needs about 7 MB: the run's first unit computes p0.png and ends before big.png, the server waiting for memory on
    it (g14 10.1's `waiting` in the checkpoint, its message saying so). A free worker then registers: the next unit
    is offered, starting at big.png, and the server's wait record is gone; the worker's answer is written and the run
    ends without waiting."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        f = await image_farm(r, ['p0.png', 'big.png', 'p2.png'])
        Path(f.paths['big.png']).write_bytes(png_of(size=(512, 512)))  # 512 x 512 x 26 bytes: about 6.8 MB
        seams.memory_budget(r, 64 * 1024 * 1024)
        seams.memory_free(r, 1024 * 1024)
        job_id = await started(r, f.dataset_id)
        slot = runner(r)

        async def waits() -> bool:
            return 'waiting' in ((await job_row(r, job_id))['checkpoint'] or {})

        async with spec.upkeep(r):
            await step_until(r, slot, job_id, waits, "the server's wait for memory")
            waiting = (await job_row(r, job_id))['checkpoint'] or {}
            assert (waiting.get('waiting') or {}).get('id') == f.ids['big.png'], waiting
            assert f"waiting for memory for sample {f.ids['big.png']}" in (await message(r, job_id) or '')
            await holds_the_numbers_of(r, f, 'p0.png')
            worker = await scripted(r)
            await ready_now(r, job_id)
            content = await offer_made(r, slot, job_id, unit=1)
            assert content['ids'][0] == f.ids['big.png'], content
            assert 'waiting' not in ((await job_row(r, job_id))['checkpoint'] or {})
            await worker.answers(await worker.claimed(job_id))
            assert await run_to_end(r, slot, job_id, worker=worker, on_offer=worker.answers) == 'succeeded'
        found, refused = await ended(r, job_id)
        assert refused is None and (found.computed, found.short_of_memory) == (3, 0), found
        await holds_the_numbers_of(r, f, 'big.png')

    regions_world(scenario)
