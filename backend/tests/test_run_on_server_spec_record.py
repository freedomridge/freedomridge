"""What a runner slot records about itself (contract g25, rule 7a, reviews 1 and 3): tests 4a and 4b of the contract's
section 2.
Written from the contract, not from the code. The record is pinned: `map_refit.fit_capability()` returns
`{"contained": true, "ceiling_bytes": N}` or `{"contained": false, "reason": "<text>", "ceiling_bytes": N}`, and
`ServerWorker` takes it as `fit=` beside `placements=` and writes it wherever it writes its placements (the key `fit`
of the slot's `workers` capabilities). What it measures is stood in with the existing functions of map_refit:
`containment()`, the host's memory (`host_memory()`) and the runner's own memory limit (`cgroup_limit()`, and the
headroom read from it, `cgroup_headroom()`).

That the service finds the record once at its start and gives it to every slot is the builder's test. Test 4b
(review 3): an error in finding the record never stops the runner from starting; the service records
`{"contained": false, "reason": "could not be checked: <error>"}`, and that reason is what an administrator is shown
(the service is started up to its runner by a stand-in runner that records what it is given and ends the service,
never its loop). On the code before the change neither `fit_capability` nor `ServerWorker(fit=…)` exists and the
service gives its runner no `fit`, so each test fails on its own.
"""

import asyncio
import inspect
import os
from contextlib import asynccontextmanager

import pytest

from backend import job_heartbeat, job_queue, job_service, map_refit
from backend.job_runner import StepResult
from backend.tests import test_field_registry_postgres
from backend.tests.lane_order_spec_helpers import SEPARATE_WORKERS
from backend.tests.run_on_server_spec_helpers import (
    ADMIN,
    REFUSAL,
    add_schedule,
    all_jobs,
    fit_slots,
    schedules_api,
)
from backend.tests.test_job_runner import make_worker

registry_database = test_field_registry_postgres.registry_database
GIB = 1024**3
TOTAL, AVAILABLE = 10 * GIB, 6 * GIB  # the host's RAM (a fifth of it a whole number of bytes) and what is available
# RAM less the 20% kept free (map_refit.KEEP_FREE_FRACTION): the most a fit can ever use without a limit of its own.
RAM_MOST = TOTAL - int(map_refit.KEEP_FREE_FRACTION * TOTAL)
LIMITS = {'no_limit': None, 'a_smaller_limit': 2 * GIB, 'a_larger_limit': 32 * GIB}
WHY = 'systemd-run --user --scope failed: Failed to connect to bus: No medium found'


def _stand_in(monkeypatch, limit, contain):
    """The host's memory, the runner's limit (None: none) and containment() (`contain(allowance)`), stood in."""
    monkeypatch.setattr(map_refit, 'host_memory', lambda: (TOTAL, AVAILABLE))
    monkeypatch.setattr(map_refit, 'cgroup_limit', lambda: limit)
    monkeypatch.setattr(map_refit, 'cgroup_headroom', lambda: limit)  # nothing used within the limit yet
    monkeypatch.setattr(map_refit, 'containment', contain)


def _most(limit):
    """The most a fit can ever use: RAM less the 20% kept free, and no more than the runner's own limit (if any)."""
    return RAM_MOST if limit is None else min(RAM_MOST, limit)


def _record():
    """map_refit.fit_capability()'s record (it may block: called as a plain function, as the service calls it once)."""
    record = getattr(map_refit, 'fit_capability')()  # pinned by the contract (rule 7a); absent before the build
    if inspect.isawaitable(record):
        record = asyncio.run(record)
    return record


@pytest.mark.parametrize('limit', sorted(LIMITS))
def test_04a_contained_and_the_most_is_ram_less_20_percent_and_never_above_the_runners_limit(monkeypatch, limit):
    """Rule 7a, test 4a: with containment() available the record says it can contain a fit, and the most a fit can
    ever use is RAM less the 20% kept free without a limit of the runner's own, and the limit where it is smaller."""

    def available(*args, **kwargs):
        return []  # an empty prefix: the fit shares the runner's own limit

    _stand_in(monkeypatch, LIMITS[limit], available)
    assert _record() == {'contained': True, 'ceiling_bytes': _most(LIMITS[limit])}


@pytest.mark.parametrize('limit', sorted(LIMITS))
def test_04a_not_contained_with_the_reason_containment_gives(monkeypatch, limit):
    """Rule 7a, test 4a: where containment() refuses, the record says it cannot contain a fit, with the reason
    containment() gives, and the same most."""

    def unavailable(*args, **kwargs):
        raise map_refit.ContainmentUnavailable(WHY)

    _stand_in(monkeypatch, LIMITS[limit], unavailable)
    record = _record()
    assert set(record) == {'contained', 'reason', 'ceiling_bytes'}, record
    assert record['contained'] is False
    assert WHY in record['reason'], record
    assert record['ceiling_bytes'] == _most(LIMITS[limit])


@pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
def test_04a_a_slot_given_fit_has_it_in_its_row_before_its_first_claim_and_a_heartbeat_that_does_not_name_it_keeps_it(
    registry_database,
    monkeypatch,
):
    """Rule 7a, test 4a: a ServerWorker given `fit=` has the record in its `workers` row, beside its placements, before
    its first claim (read when it first claims); a heartbeat that names neither (its job's lease thread's) keeps both,
    and so does its own telemetry after the job."""
    record = {'contained': False, 'reason': WHY, 'ceiling_bytes': 3 * GIB}

    async def scenario(database):
        started, release = asyncio.Event(), asyncio.Event()

        async def handler(job):
            started.set()
            await release.wait()
            return StepResult(finished=True)

        async def capabilities(worker_id):
            return await database.fetchval('SELECT capabilities FROM workers WHERE id = $1', worker_id)

        await job_queue.enqueue_job(database.pool, 'example')
        worker = await make_worker(database, {'example': handler}, placements=('server',), fit=record)
        at_first_claim: list = []
        claim = job_queue.claim_job

        async def first_claim_reads_the_row(pool, worker_id, **options):
            if worker_id == worker.worker_id and not at_first_claim:
                at_first_claim.append(await capabilities(worker_id))
            return await claim(pool, worker_id, **options)

        monkeypatch.setattr(job_queue, 'claim_job', first_claim_reads_the_row)
        running = asyncio.create_task(worker.run())
        try:
            await asyncio.wait_for(started.wait(), 30)
            assert len(at_first_claim) == 1
            assert at_first_claim[0] is not None, 'no row before the first claim'
            assert (at_first_claim[0].get('fit'), at_first_claim[0].get('placements')) == (record, ['server'])
            await job_heartbeat.worker_heartbeat(database.pool, worker.worker_id, worker.handlers)  # names neither
            kept = await capabilities(worker.worker_id)
            assert (kept.get('fit'), kept.get('placements')) == (record, ['server'])
        finally:
            release.set()
            worker.stop()
            await asyncio.wait_for(running, 30)
        after = await capabilities(worker.worker_id)
        assert (after.get('fit'), after.get('placements')) == (record, ['server'])

    registry_database(scenario)


# Test 4b's error in finding the record (not ContainmentUnavailable), and the record the service makes of it.
NO_MEMINFO = 'no meminfo'
UNCHECKED_REASON = f'could not be checked: {NO_MEMINFO}'
UNCHECKED = {'contained': False, 'reason': UNCHECKED_REASON}


class _RunnerStarted(Exception):
    """Raised by the stand-in runner once the service has started it: it ends the service there."""


def test_04b_an_error_in_finding_the_record_never_stops_the_runner(monkeypatch):
    """Rule 7a (review 3), test 4b: with map_refit.fit_capability raising an error that is not ContainmentUnavailable
    (reading the host's memory failed), the job service still starts its runner, and gives it `fit` = `{"contained":
    false, "reason": "could not be checked: <the error's text>"}` beside its placements."""
    given: dict = {}

    def cannot_read_memory(*args, **kwargs):
        raise OSError(NO_MEMINFO)

    @asynccontextmanager
    async def local_runner(*args, **options):
        given.update(options, started=True)
        raise _RunnerStarted
        yield  # an async context manager's shape; never reached

    async def start():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, 'add_signal_handler', lambda *args: None)
        monkeypatch.setattr(loop, 'remove_signal_handler', lambda *args: None)
        with pytest.raises(_RunnerStarted):
            await asyncio.wait_for(job_service.run_service('unused'), 60)

    monkeypatch.delenv('JOB_RUNNER_PLACEMENTS', raising=False)
    monkeypatch.setattr(map_refit, 'fit_capability', cannot_read_memory, raising=False)
    monkeypatch.setattr(job_service, 'local_runner', local_runner)
    asyncio.run(start())
    assert given.get('started') is True
    assert given.get('placements') == ('server', 'compute')
    assert given.get('fit') == UNCHECKED, given.get('fit')


@pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
def test_04b_a_slot_whose_record_could_not_be_checked_refuses_with_that_reason(registry_database, monkeypatch):
    """Rule 7a (review 3), test 4b: a live server-only slot on record carrying that record, on a deployment that leaves
    compute work to separate workers: an administrator's list has `can_run_on_server` false and
    `run_on_server_refusal` "This server cannot run a map re-fit: could not be checked: <the error's text>", and an
    administrator's `on_server` is refused 409 `server_cannot_fit` with it; nothing is queued."""

    async def scenario(database):
        await fit_slots(database, SEPARATE_WORKERS, fit=UNCHECKED)
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            listed = await api.listed(ADMIN)
            refused = await api.run(ADMIN, schedule_id, on_server=True)
        expected = REFUSAL + UNCHECKED_REASON
        assert (listed.get('can_run_on_server'), listed.get('run_on_server_refusal')) == (False, expected), listed
        assert refused.status_code == 409, refused.text
        assert (refused.json().get('code'), refused.json().get('detail')) == ('server_cannot_fit', expected)
        assert await all_jobs(database) == []

    registry_database(scenario)
