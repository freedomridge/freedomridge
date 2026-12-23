"""A compute worker computes image metrics (contract g14b), part two: every ending of an offer and the queue's hold
(rules 3.1 to 3.3 and section 4): tests T4, T5 (with T4), T6, T7, T9 to T13, T23 and T24 of the contract's section 14.
Written from the contract, not from the code; the world is in image_metrics_worker_spec_helpers.py.

The 60 seconds an offer is left to compute workers pass by moving the job's `updated_at` and `available_at` back
(16.7); the 10 minutes after an offer that ended without an accepted answer pass by setting
`image_metrics.OFFER_PAUSE_SECONDS` and waiting on the database's clock, for the wait of the one offer that needs them
passed and no longer (`pause_passes`). A lost worker is its lease run out (`lease_expires_at` moved into the past)
and its row silent.

On the code before the change no worker can register for `image_metrics` (400), so every test here fails there.
"""

import asyncio
from typing import Any, Callable, Optional

import pytest

from backend.tests import image_metrics_seams as seams
from backend.tests import test_image_metrics_spec as spec
from backend.tests.image_metrics_worker_spec_helpers import (
    COMPUTING,
    ONE_MACHINE,
    SERVER_ONLY,
    ScriptedWorker,
    answer_file,
    assert_not_offered,
    assert_offered,
    ended,
    hold_passes,
    holds_some_numbers,
    image_farm,
    job_row,
    message,
    models_dir,
    offer_made,
    pause_passes,
    ready_now,
    refused_detail,
    run_to_end,
    runner,
    scripted,
    server_slots,
    server_unit,
    started,
    step,
    step_until,
    until,
)
from backend.tests.lane_order_spec_helpers import holding
from backend.tests.test_access_rule_spec import ADMIN, POWER
from backend.tests.test_image_metrics_spec import Farm, holds_none, holds_the_numbers_of
from backend.tests.test_regions_spec import Regions

database = spec.database
regions_world = spec.regions_world
pytestmark = spec.pytestmark

NAMES = [f'p{index}.png' for index in range(6)]


async def lose_lease(r: Regions, job_id: str) -> None:
    """The worker's lease runs out (its machine is gone)."""
    await r.database.execute(
        "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1::uuid",
        job_id,
    )


async def no_samples_written(r: Regions, f: Farm, names: list[str]) -> None:
    for name in names:
        await holds_none(r, f.ids[name])


async def back_to_the_server_at_once(r: Regions, worker: ScriptedWorker, job_id: str, *, failures: int) -> None:
    """Rules 4.2 to 4.4: in the same call the job is the server's (queued, placed for the server), the worker holds
    nothing and no lease is left; `failures` failed tries counted."""
    row = await job_row(r, job_id)
    assert (row['state'], row['placement'], row['failures']) == ('queued', 'server', failures), row
    assert row['lease_token'] is None and row['lease_expires_at'] is None, row
    assert await worker.holds() is None


async def offered_run(
    r: Regions,
    names: list[str] = NAMES,
    *,
    owner: int = ADMIN,
    placements: tuple[str, ...] = ONE_MACHINE,
    one_a_unit: bool = False,
) -> tuple[Farm, ScriptedWorker, Any, str, dict[str, Any]]:
    """A farm, a free scripted worker of `owner` (who has edit), a run asked for and its first unit offered: (farm,
    worker, runner slot, job id, the unit's file)."""
    models_dir(r)
    f = await image_farm(r, names)
    if one_a_unit:
        seams.one_sample_a_unit(r)
    if owner != ADMIN:
        await r.share(f.dataset_id, owner, 'edit')
    worker = await scripted(r, owner)
    job_id = await started(r, f.dataset_id)
    slot = runner(r, placements)
    content = await offer_made(r, slot, job_id, unit=1)
    return f, worker, slot, job_id, content


async def t04_scenario(r: Regions, placements: tuple[str, ...]) -> None:
    """T4 on a runner taking `placements`."""
    f, worker, slot, job_id, _ = await offered_run(r, placements=placements, one_a_unit=True)
    async with spec.upkeep(r):
        assert not await step(slot), 'a runner took the offer within its 60 seconds'
        await assert_offered(r, job_id, unit=1)
        await hold_passes(r, job_id)
        # The server's turn (17.13, 17.14: the offer's end recorded, then its unit), however many steps it takes.
        first = [f.ids[NAMES[0]]]
        await step_until(r, slot, job_id, lambda: holds_some_numbers(r, first), 'the unit', no_offer=True)
        taken = await job_row(r, job_id)
        assert (taken['placement'], taken['failures']) == ('server', 0), taken
        await holds_the_numbers_of(r, f, NAMES[0])  # the server computed the unit from the cursor
        await holds_none(r, f.ids[NAMES[1]])
        assert taken['progress_done'] == 1, taken
        # No unit of the run is offered for the next 10 minutes: the free worker gets nothing.
        await server_unit(r, slot, job_id)
        assert await worker.claim() is None
        await server_unit(r, slot, job_id)
        # After them, an offer again.
        async with pause_passes(r, job_id):
            await offer_made(r, slot, job_id, unit=2)


def test_t04_an_offer_nobody_claims_is_the_servers_after_60_seconds_then_no_offer_for_10_minutes(regions_world):
    """T4 (rules 3.2, 4.9, 4.11), one machine: an offer nobody claims is left alone by a runner within its 60 seconds;
    after them a server runner has the job, placed for the server, and computes the unit from the cursor; no unit is
    offered for the next 10 minutes, though the worker is free; after them a unit is offered again (the run's second
    offer)."""
    regions_world(lambda r: t04_scenario(r, ONE_MACHINE))


def test_t05_t04_on_a_deployment_whose_runner_takes_server_only(regions_world):
    """T5 with T4: the same where the runner takes `server` only (3.2: after the 60 seconds the claim reads the offer
    whatever the runner's placements, and the statement that takes it places it for the server)."""

    async def scenario(r: Regions) -> None:
        await server_slots(r, SERVER_ONLY)
        await t04_scenario(r, SERVER_ONLY)

    regions_world(scenario)


def test_t06_a_runner_with_both_placements_leaves_an_offer_alone_and_a_worker_30_seconds_in_gets_it(regions_world):
    """T6 (rules 3.2, 3.3, 3.5): a runner that takes both placements releases the offer it made (3.3) and does not
    claim it during the 60 seconds; a worker that claims 30 seconds into them gets the job, which says a compute worker
    is computing, under the kind's own policy."""

    async def scenario(r: Regions) -> None:
        f, worker, slot, job_id, _ = await offered_run(r, placements=ONE_MACHINE)
        assert not await step(slot)
        await hold_passes(r, job_id, 30)
        assert not await step(slot)
        await assert_offered(r, job_id, unit=1)
        job = await worker.claimed(job_id)
        row = await job_row(r, job_id)
        assert (row['state'], row['worker_id']) == ('running', worker.id), row
        assert await message(r, job_id) == COMPUTING
        assert job['lease_token']
        # 3.5: the worker's claim gives the queue the kind's own policy (its failure limit and retry delays).
        policy = spec.kind_module().POLICY
        assert (row['max_failures'], row['retry_seconds']) == (policy.max_failures, policy.retry_seconds), row

    regions_world(scenario)


def test_t07_an_offer_put_back_with_a_delay_counts_its_60_seconds_from_the_later_of_its_two_times(regions_world):
    """T7 (rule 3.2): the 60 seconds count from the later of `available_at` and `updated_at`. Updated 120 seconds ago
    but available only 30 seconds ago (put back with a delay): no runner takes it; the other way round, neither; once
    both are over 60 seconds back, a runner takes it, placed for the server."""

    async def scenario(r: Regions) -> None:
        _, _, slot, job_id, _ = await offered_run(r)

        async def times(updated: float, available: float) -> None:
            await r.database.execute(
                """UPDATE jobs SET updated_at = clock_timestamp() - $2::float8 * interval '1 second',
                       available_at = clock_timestamp() - $3::float8 * interval '1 second' WHERE id = $1::uuid""",
                job_id,
                updated,
                available,
            )

        await times(120, 30)
        assert not await step(slot)
        await assert_offered(r, job_id, unit=1)
        await times(30, 120)
        assert not await step(slot)
        await assert_offered(r, job_id, unit=1)
        await times(61, 61)
        assert await step(slot)
        assert (await job_row(r, job_id))['placement'] == 'server'

    regions_world(scenario)


@pytest.mark.parametrize('first', ['the_workers_claim', 'the_runners_claim'])
def test_t09_a_workers_claim_and_a_runners_claim_at_the_same_moment_one_gets_the_job_never_both(regions_world, first):
    """T9 (rule 3.2): with the 60 seconds over, the offer's row is held by the first claim (a second connection holds
    it FOR UPDATE, as a claim holding it as its candidate does); the other claim, made at that moment, is seen waiting
    on the row or passing it by. Then the first claims. Exactly one of the two has the job, never both: the worker
    (running, its lease) or the runner (placed for the server, its step run)."""

    async def scenario(r: Regions) -> None:
        _, worker, slot, job_id, _ = await offered_run(r)
        await hold_passes(r, job_id)
        second: asyncio.Task[Any]
        async with holding(r.database, {'id': (await job_row(r, job_id))['id']}):
            if first == 'the_workers_claim':
                second = asyncio.create_task(step(slot))
            else:
                second = asyncio.create_task(worker.claim())
            await spec.blocked_or_done(r, second)
        later = await second
        if first == 'the_workers_claim':
            runner_got, worker_job = bool(later), await worker.claim()
        else:
            worker_job, runner_got = later, await step(slot)
        assert runner_got != (worker_job is not None), (runner_got, worker_job)
        row = await job_row(r, job_id)
        if worker_job is not None:
            assert (row['state'], row['worker_id']) == ('running', worker.id), row
        else:
            assert row['placement'] == 'server' and row['state'] != 'running', row

    regions_world(scenario)


def test_t10_an_offer_is_a_workers_once_after_a_lost_first_claim_the_job_is_the_servers_at_once(regions_world):
    """T10 (rule 3.1): a first worker claims the offer and is lost (its lease runs out; the expiry counts one failed
    try). A second worker's claim does not get the unit: the job is the server's at once, placed for the server, and
    a runner takes it without waiting for the 60 seconds."""

    async def scenario(r: Regions) -> None:
        _, first, slot, job_id, _ = await offered_run(r)
        second = await scripted(r, name='second')
        await first.claimed(job_id)
        await lose_lease(r, job_id)
        await first.silent()
        # A claim's sweep counts the lost lease (whichever claim comes first); the retry delay runs meanwhile.
        await swept_back(r, job_id, failures=1, claim=second.claim)
        await ready_now(r, job_id)  # the queue's retry delay, not the offer's hold
        assert await second.claim() is None
        row = await job_row(r, job_id)
        assert (row['state'], row['placement']) == ('queued', 'server'), row
        assert await step(slot), 'the server did not have the job at once'
        assert (await job_row(r, job_id))['placement'] == 'server'

    regions_world(scenario)


def test_t11_4_1_an_accepted_answer_is_written_and_the_next_unit_may_be_offered(regions_world):
    """T11, rule 4.1 (with 7.4, 17.14): an answer through the unit's second id is accepted; under the server's next
    claim, by a runner whose time slice holds the whole turn (one claim, the job never given up in between), those
    two samples are written (the rest not), no failed try is counted, and the next unit is offered from the first id
    after `through` (the run's second offer)."""

    async def scenario(r: Regions) -> None:
        f, worker, slot, job_id, content = await offered_run(r)
        ids = content['ids']
        assert len(ids) >= 3, content
        job = await worker.claimed(job_id)
        await worker.answers(job, through=ids[1])
        await back_to_the_server_at_once(r, worker, job_id, failures=0)
        await no_samples_written(r, f, NAMES)  # written by the server's step, not by `complete`
        claims = (await job_row(r, job_id))['attempt']
        # 17.14: a runner whose time slice is long enough for the whole turn writes the answer and offers the next
        # unit under one claim, the job never given up in between.
        whole_turn = runner(r, ONE_MACHINE, budget=60)
        async with spec.upkeep(r):
            assert await step(whole_turn)
        following = await assert_offered(r, job_id, unit=2)
        assert following['ids'][0] == ids[2], (ids, following)
        assert (await job_row(r, job_id))['attempt'] == claims + 1
        for name in NAMES[:2]:
            await holds_the_numbers_of(r, f, name)
        await no_samples_written(r, f, NAMES[2:])
        assert (await job_row(r, job_id))['failures'] == 0

    regions_world(scenario)


def test_t11_4_2_a_refused_answer_is_the_servers_at_once_with_no_failed_try_and_no_offer_for_10_minutes(regions_world):
    """T11, rule 4.2 (one sample a unit): an answer with a ninth key is refused (422, 16.5) in the same call that gives
    the job to the server: placed for the server, no lease left, the worker holding nothing, no failed try. Nothing is
    written. A runner takes it at once and computes a unit; though the worker is free, no unit is offered for the next
    10 minutes (the rest of the run); the run ends with `answers_refused` counting one and naming the reason."""

    async def scenario(r: Regions) -> None:
        f, worker, slot, job_id, content = await offered_run(r, one_a_unit=True)
        ids = content['ids']
        job = await worker.claimed(job_id)
        right = await worker.right(job, ids)
        right[ids[0]]['computed']['sharpness'] = 1.0
        reason = refused_detail(await worker.answer(job, raw=answer_file(ids[-1], right)))
        await back_to_the_server_at_once(r, worker, job_id, failures=0)
        await no_samples_written(r, f, NAMES)
        async with spec.upkeep(r):
            assert await step(slot), 'the server did not have the job at once'
            await assert_not_offered(r, job_id)
            assert await run_to_end(r, slot, job_id) == 'succeeded'  # no offer occurs on the way
        found, refused = await ended(r, job_id)
        assert refused == {'count': 1, 'last_reason': reason}, refused
        assert found.computed == len(NAMES), found

    regions_world(scenario)


@pytest.mark.parametrize('retryable', [True, False], ids=['may_pass', 'may_not_pass'])
def test_t11_4_3_a_reported_failure_is_one_failed_try_and_the_unit_is_the_servers(regions_world, retryable):
    """T11, rule 4.3: a failure the worker reports, whether it says it may pass or not, never ends the run: the unit
    goes back to the server as one failed try, placed for the server in the same call (with at most the queue's retry
    delay, never the offer's 60 seconds). The server computes it; no offer for 10 minutes; the run ends."""

    async def scenario(r: Regions) -> None:
        f, worker, slot, job_id, _ = await offered_run(r, one_a_unit=True)
        job = await worker.claimed(job_id)
        failed = await worker.fail(job, retryable=retryable)
        assert failed.status_code == 200, failed.text
        await back_to_the_server_at_once(r, worker, job_id, failures=1)
        soon = await r.database.fetchval(
            "SELECT available_at <= clock_timestamp() + interval '6 seconds' FROM jobs WHERE id = $1::uuid",
            job_id,
        )
        assert soon, await job_row(r, job_id)
        await no_samples_written(r, f, NAMES)
        await ready_now(r, job_id)
        async with spec.upkeep(r):
            assert await step(slot)
            await assert_not_offered(r, job_id)
            assert await run_to_end(r, slot, job_id) == 'succeeded'
        found, refused = await ended(r, job_id)
        assert refused is None and found.computed == len(NAMES), (found, refused)

    regions_world(scenario)


def test_t11_4_4_a_release_gives_the_unit_to_the_server_at_once_with_no_failed_try(regions_world):
    """T11, rule 4.4: the worker releases the job (it is stopping): the unit is the server's at once, placed for the
    server, no failed try; a runner takes it at once; no offer for 10 minutes."""

    async def scenario(r: Regions) -> None:
        f, worker, slot, job_id, _ = await offered_run(r, one_a_unit=True)
        job = await worker.claimed(job_id)
        released = await worker.release(job)
        assert released.status_code == 200 and released.json()['state'] == 'queued', released.text
        await back_to_the_server_at_once(r, worker, job_id, failures=0)
        async with spec.upkeep(r):
            assert await step(slot), 'the server did not have the job at once'
            await assert_not_offered(r, job_id)
            assert await run_to_end(r, slot, job_id) == 'succeeded'
        await holds_the_numbers_of(r, f, NAMES[0])

    regions_world(scenario)


async def swept_back(r: Regions, job_id: str, *, failures: int, claim: Callable[[], Any]) -> dict[str, Any]:
    """Waits, with a deadline, until the expired lease has been swept back to the queue with `failures` failed tries,
    calling `claim()` (a claim, which sweeps expired leases first) at each look. The sweep is whichever claim comes
    first (any slot's, `SKIP LOCKED`), so no single call is held to have made it. The row then."""

    async def back() -> Optional[dict[str, Any]]:
        row = await job_row(r, job_id)
        if (row['state'], row['failures']) == ('queued', failures):
            return row
        await claim()
        return None

    return await until(back, 'the lost lease swept back to the queue', seconds=30)


async def lost_and_taken_back(r: Regions, slot: Any, job_id: str) -> None:
    """Rules 4.5 and 4.9: once the lease ran out, the expiry counts one failed try; no runner takes the job within the
    60 seconds counted from its later time; after them one does, places it for the server, and computes a unit."""
    await swept_back(r, job_id, failures=1, claim=lambda: step(slot))
    assert (await job_row(r, job_id))['placement'] == 'compute'  # within the 60 seconds no runner took it
    await hold_passes(r, job_id, 70)
    assert await step(slot), 'no runner took the lost unit back after the 60 seconds'
    assert (await job_row(r, job_id))['placement'] == 'server'


def test_t11_4_5_a_lease_that_runs_out_is_one_failed_try_and_the_server_has_the_unit_after_60_seconds(regions_world):
    """T11, rule 4.5: the worker's lease runs out (the machine is gone): one failed try, as a lost server unit costs;
    after the 60 seconds a runner has the unit; nothing of it was written by the worker; no offer for 10 minutes."""

    async def scenario(r: Regions) -> None:
        f, worker, slot, job_id, _ = await offered_run(r, one_a_unit=True)
        await worker.claimed(job_id)
        await lose_lease(r, job_id)
        await worker.silent()
        async with spec.upkeep(r):
            await lost_and_taken_back(r, slot, job_id)
            await assert_not_offered(r, job_id)
            await worker.heard_now()
            assert await run_to_end(r, slot, job_id) == 'succeeded'  # no offer occurs on the way
        await holds_the_numbers_of(r, f, NAMES[0])

    regions_world(scenario)


@pytest.mark.parametrize('stopping', ['reports_a_failure', 'stops_silently'])
def test_t11_4_6_the_owner_losing_edit_refuses_the_workers_calls_and_costs_one_failed_try(regions_world, stopping):
    """T11, rule 4.6: the worker's owner (a power user with edit) loses edit on the dataset mid-unit: its calls are
    refused (409). It stops, reporting a failure (4.3: the server's at once) or not (4.5: after the lease and the 60
    seconds); either way one failed try, the unit is the server's, nothing of the worker's written."""

    async def scenario(r: Regions) -> None:
        f, worker, slot, job_id, content = await offered_run(r, owner=POWER, one_a_unit=True)
        job = await worker.claimed(job_id)
        revoked = await r.call(ADMIN, 'DELETE', f'/api/datasets/{f.dataset_id}/access/{POWER}')
        assert revoked.status_code == 204, revoked.text
        assert (await worker.links(job, content['ids'][:1])).status_code == 409
        assert (await worker.read(job, content['ids'][0])).status_code == 409
        async with spec.upkeep(r):
            if stopping == 'reports_a_failure':
                assert (await worker.fail(job, retryable=False)).status_code == 200
                await back_to_the_server_at_once(r, worker, job_id, failures=1)
                await ready_now(r, job_id)
                assert await step(slot)
            else:
                await lose_lease(r, job_id)
                await worker.silent()
                await lost_and_taken_back(r, slot, job_id)
            assert await run_to_end(r, slot, job_id) == 'succeeded'
        await holds_the_numbers_of(r, f, NAMES[0])

    regions_world(scenario)


@pytest.mark.parametrize('when', ['while_the_offer_waits_unclaimed', 'an_answer_before_the_worker_hears'])
def test_t11_4_7_a_cancel_ends_the_run_cancelled_with_nothing_of_the_unit_written(regions_world, when):
    """T11, rule 4.7: a cancel while the offer waits unclaimed ends the run at once, by the cancel itself; an answer
    that arrives after the cancel but before the worker hears of it also ends the run cancelled, nothing of it
    written."""

    async def scenario(r: Regions) -> None:
        f, worker, slot, job_id, content = await offered_run(r)
        if when == 'while_the_offer_waits_unclaimed':
            assert (await spec.cancel(r, job_id)).status_code in (200, 202)
            assert (await job_row(r, job_id))['state'] == 'cancelled'
            assert await worker.claim() is None
        else:
            job = await worker.claimed(job_id)
            right = await worker.right(job, content['ids'])  # read and computed before the cancel
            assert (await spec.cancel(r, job_id)).status_code in (200, 202)
            done = await worker.answer(job, raw=answer_file(content['ids'][-1], right))
            assert done.status_code in (200, 409), done.text
            assert (await job_row(r, job_id))['state'] == 'cancelled'
        await no_samples_written(r, f, NAMES)

    regions_world(scenario)


def test_t11_4_8_deleting_the_dataset_asks_the_run_to_cancel_and_an_unclaimed_offer_ends_at_once(regions_world):
    """T11, rule 4.8: deleting the dataset while an offer waits unclaimed asks the run to cancel, as for every job of
    the dataset, and the run ends cancelled at once; no worker gets the unit."""

    async def scenario(r: Regions) -> None:
        f, worker, _, job_id, _ = await offered_run(r)
        deleting = await r.call(ADMIN, 'DELETE', f'/api/datasets/{f.dataset_id}')
        assert deleting.status_code == 202, deleting.text
        assert await spec.asked_to_stop(r, job_id)

        async def ended_cancelled() -> bool:
            # By the cancel itself, or else by whichever claim sweeps it first: a claim of the worker's at each look.
            if (await job_row(r, job_id))['state'] == 'cancelled':
                return True
            assert await worker.claim() is None
            return False

        await until(ended_cancelled, 'the run ended cancelled', seconds=30)

    regions_world(scenario)


def test_t12_six_workers_each_lose_the_same_runs_units_in_turn_and_the_run_finishes_on_the_server(regions_world):
    """T12 (rules 4.10, 4.11): six workers, one after another, each claim the run's offer and are lost. Each costs one
    failed try; a unit of the server's comes between them and its publication resets the count, so the failed tries
    never pass one and the run never ends for them; it finishes on the server, every sample counted."""

    async def scenario(r: Regions) -> None:
        names = [f'p{index}.png' for index in range(9)]
        f, worker, slot, job_id, _ = await offered_run(r, names, one_a_unit=True)
        async with spec.upkeep(r):
            for turn in range(6):
                if turn:
                    async with pause_passes(r, job_id):
                        worker = await scripted(r, name=f'lost-{turn}')
                        await offer_made(r, slot, job_id, unit=turn + 1)
                await worker.claimed(job_id)
                await lose_lease(r, job_id)
                await worker.silent()
                await lost_and_taken_back(r, slot, job_id)
                row = await job_row(r, job_id)
                assert (row['state'], row['failures']) == ('queued', 0), row
            assert await run_to_end(r, slot, job_id) == 'succeeded'
        found, _ = await ended(r, job_id)
        assert found.computed == len(names), found

    regions_world(scenario)


def test_t13_a_failure_reported_as_one_that_may_not_pass_does_not_end_the_run(regions_world):
    """T13 (rule 4.3, review 1 M2): `fail` with `retryable` false, which ends a map re-fit, does not end a run: it is
    queued for the server and the run goes on, on the server, to its end."""

    async def scenario(r: Regions) -> None:
        f, worker, slot, job_id, _ = await offered_run(r)
        job = await worker.claimed(job_id)
        failed = await worker.fail(job, retryable=False, error_type='ValueError', text='the worker gives up')
        assert failed.status_code == 200 and failed.json()['state'] == 'queued', failed.text
        assert (await job_row(r, job_id))['state'] == 'queued'
        await ready_now(r, job_id)
        async with spec.upkeep(r):
            assert await run_to_end(r, slot, job_id) == 'succeeded'
        found, _ = await ended(r, job_id)
        assert found.computed == len(NAMES), found

    regions_world(scenario)


async def earlier_unit_written(
    r: Regions,
    f: Farm,
    worker: ScriptedWorker,
    slot: Any,
    job_id: str,
    ids: list[int],
) -> dict[str, Any]:
    """The first unit answered through its second id and written; the second offer claimed: its job."""
    await worker.answers(await worker.claimed(job_id), through=ids[1])
    await offer_made(r, slot, job_id, unit=2)
    for name in NAMES[:2]:
        await holds_the_numbers_of(r, f, name)
    return await worker.claimed(job_id)


@pytest.mark.parametrize('ending', ['a_cancel', 'the_dataset_deleted'])
def test_t23_a_cancel_or_the_datasets_deletion_during_a_workers_unit_keeps_the_earlier_units(regions_world, ending):
    """T23 (rules 4.7, 4.8): during the worker's second unit the run is cancelled, or its dataset deleted (which asks
    it to cancel). The worker hears it at its next heartbeat and releases: the run ends cancelled, nothing of that
    unit written, the earlier unit's numbers kept."""

    async def scenario(r: Regions) -> None:
        f, worker, slot, job_id, content = await offered_run(r)
        async with spec.upkeep(r):
            job = await earlier_unit_written(r, f, worker, slot, job_id, content['ids'])
            if ending == 'a_cancel':
                assert (await spec.cancel(r, job_id)).status_code in (200, 202)
            else:
                assert (await r.call(ADMIN, 'DELETE', f'/api/datasets/{f.dataset_id}')).status_code == 202
            beat = await worker.heartbeat(job)
            assert beat.status_code == 200 and beat.json()['cancel_requested'] is True, beat.text
            released = await worker.release(job)
            assert released.status_code == 200 and released.json()['state'] == 'cancelled', released.text
        assert (await job_row(r, job_id))['state'] == 'cancelled'
        if ending == 'a_cancel':
            for name in NAMES[:2]:
                await holds_the_numbers_of(r, f, name)
            await no_samples_written(r, f, NAMES[2:])

    regions_world(scenario)


def test_t24_the_owner_losing_edit_refuses_links_reads_and_complete_and_the_run_finishes_on_the_server(regions_world):
    """T24 (rules 4.6, 8.2, 9.1): the worker's owner loses edit during a unit: links, reads through the server and
    `complete` (with its answer uploaded before) are refused with 409; nothing of the unit is written; the run
    finishes on the server."""

    async def scenario(r: Regions) -> None:
        f, worker, slot, job_id, content = await offered_run(r, owner=POWER)
        job = await worker.claimed(job_id)
        right = await worker.right(job, content['ids'])
        assert (await worker.upload(job, answer_file(content['ids'][-1], right))).status_code == 200
        revoked = await r.call(ADMIN, 'DELETE', f'/api/datasets/{f.dataset_id}/access/{POWER}')
        assert revoked.status_code == 204, revoked.text
        assert (await worker.links(job, content['ids'][:1])).status_code == 409
        assert (await worker.read(job, content['ids'][0])).status_code == 409
        assert (await worker.complete(job)).status_code == 409
        await no_samples_written(r, f, NAMES)
        await lose_lease(r, job_id)
        await worker.silent()
        async with spec.upkeep(r):
            await lost_and_taken_back(r, slot, job_id)
            assert await run_to_end(r, slot, job_id) == 'succeeded'
        found, refused = await ended(r, job_id)
        assert found.computed == len(NAMES) and refused is None, (found, refused)

    regions_world(scenario)
