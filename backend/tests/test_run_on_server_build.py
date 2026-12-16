"""What the contract "Run now says when nothing can run a re-fit; an administrator may run it on this server" leaves to
the build: the one definition of "nothing can run a re-fit queued now" that the job row, the Schedules list and Run
now's answer share; the re-fit handler's choice between the runner's `fits_here` and the job's own `on_server`; the
fit capability found once when the job service starts and given to every slot; and the replace's wait for a claim
holding the old row, which outlasts the queue transaction's short lock timeout."""

import asyncio
import os
import threading
from unittest.mock import Mock

import pytest

from backend import dataset_schedules, job_runner, job_service, map_refit
from backend.job_runner import StepResult
from backend.routers import jobs as jobs_router
from backend.routers import schedules
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.lane_order_spec_helpers import (
    ONE_MACHINE,
    SEPARATE_WORKERS,
    compute_worker,
    jobs_api,
    launcher_on,
    server_slots,
)
from backend.tests.test_dataset_schedules import add_schedule
from backend.tests.test_map_refit import FIELD, seed

registry_database = registry_helpers.registry_database
needs_postgres = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')
ADMIN = {'id': 1, 'role': 'admin'}
FIT = {'contained': True, 'ceiling_bytes': 3 * 1024**3}


# --- One definition of "nothing can run a re-fit queued now" ---------------------------------------------------------


@pytest.mark.parametrize(
    'compute_left, compute_reachable, nothing',
    [
        (True, False, True),
        (True, True, False),  # a compute worker is live, or on-demand workers are on
        (False, False, False),  # the server's runner takes compute work itself
        (None, False, False),  # unknown: no live server slot, or one that records no placements
        (None, None, False),  # not read (no row needed it)
    ],
)
def test_nothing_can_run_compute_is_the_job_rows_second_wording(compute_left, compute_reachable, nothing):
    status = {'compute_left': compute_left, 'compute_reachable': compute_reachable}
    assert jobs_router.nothing_can_run_compute(status) is nothing
    refit = {
        'state': 'queued',
        'started_at': None,
        'kind': 'map_refit',
        'placement': 'compute',
        'resources': {'exclusive': 'map_fit'},
        'error': None,
        'ready': True,
        'lane_owned': False,
        **status,
    }
    said = jobs_router.waiting_for(refit, ADMIN)
    assert (said == jobs_router._NO_COMPUTE_WORKER) is nothing


def test_the_warning_and_the_job_rows_wording_give_the_same_hours():
    assert f'within {map_refit.UNCLAIMED_FIT_HOURS} hours' in schedules.REFIT_WARNING
    assert f'within {map_refit.UNCLAIMED_FIT_HOURS} hours' in jobs_router._NO_COMPUTE_WORKER


@needs_postgres
def test_the_list_run_now_and_the_job_row_read_and_decide_with_one_definition(registry_database, monkeypatch):
    """The jobs router's one read stood in to say that nothing can run a re-fit (no slot is on record at all): the job
    row, the list and Run now all say so. Its one decision stood in to say the opposite: none of them says it."""
    said_so = 'SELECT TRUE AS compute_left, FALSE AS compute_reachable, FALSE AS compute_can_start'

    async def scenario(database):
        monkeypatch.setattr(schedules, 'db', database)
        monkeypatch.setattr(jobs_router, 'COMPUTE_SIGNAL', said_so)
        await seed(database, n=30)
        schedule = await add_schedule(database)
        ran = await schedules.run_schedule(1, schedule['id'], user=ADMIN)
        listed = await schedules.list_schedules(1, user=ADMIN)
        async with jobs_api(database, monkeypatch) as api:
            said = (await api.waiting_for(ADMIN))[ran['job_id']][0]
        assert said == jobs_router._NO_COMPUTE_WORKER
        assert ran['warning'] == listed['refit_warning'] == schedules.REFIT_WARNING
        monkeypatch.setattr(jobs_router, 'nothing_can_run_compute', lambda status: False)
        again = await schedules.run_schedule(1, schedule['id'], user=ADMIN)  # joins the queued one
        assert not again['created'] and again['warning'] is None
        assert (await schedules.list_schedules(1, user=ADMIN))['refit_warning'] is None
        async with jobs_api(database, monkeypatch) as api:
            said = (await api.waiting_for(ADMIN))[ran['job_id']][0]
        assert said == jobs_router._COMPUTE_WORKER

    registry_database(scenario)


async def _deployment(database, monkeypatch, name):
    if name == 'one machine':
        await server_slots(database, ONE_MACHINE)
    elif name in ('nothing can come', 'a compute worker', 'on-demand on'):
        await server_slots(database, SEPARATE_WORKERS)
    if name == 'a compute worker':
        await compute_worker(database)
    if name == 'on-demand on':
        await launcher_on(database, monkeypatch)


@needs_postgres
@pytest.mark.parametrize(
    'deployment, nothing',
    [
        ('one machine', False),
        ('nothing can come', True),
        ('a compute worker', False),
        ('on-demand on', False),
        ('no live slot', False),
    ],
)
def test_the_job_row_the_list_and_run_now_agree(registry_database, monkeypatch, deployment, nothing):
    async def scenario(database):
        monkeypatch.setattr(schedules, 'db', database)
        await seed(database, n=30)
        schedule = await add_schedule(database)
        await _deployment(database, monkeypatch, deployment)
        ran = await schedules.run_schedule(1, schedule['id'], user=ADMIN)
        assert ran['created'] and ran['replaced_job_id'] is None
        listed = await schedules.list_schedules(1, user=ADMIN)
        async with jobs_api(database, monkeypatch) as api:
            said = (await api.waiting_for(ADMIN))[ran['job_id']][0]
        assert (said == jobs_router._NO_COMPUTE_WORKER) is nothing
        assert ran['warning'] == listed['refit_warning'] == (schedules.REFIT_WARNING if nothing else None)

    registry_database(scenario)


# --- The handler's choice ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    'fits_here, on_server, here',
    [
        (False, False, False),  # a server-only runner leaves the fit to compute workers
        (False, True, True),  # unless the re-fit is run on this server
        (True, False, True),  # a runner that takes compute work fits every re-fit
        (True, True, True),
    ],
)
def test_the_handler_fits_here_when_the_runner_takes_compute_or_the_job_runs_on_the_server(
    monkeypatch,
    fits_here,
    on_server,
    here,
):
    seen = []

    def step(name):
        async def measure(pool, job, store, fits):
            seen.append((name, fits))
            return StepResult()

        return measure

    monkeypatch.setattr(map_refit, '_start', step('start'))
    monkeypatch.setattr(map_refit, '_export', step('export'))
    measure = map_refit.handler(None, store=Mock(), fits_here=fits_here)
    args = {'field': FIELD, 'schedule_id': None, 'window_end': None, **({'on_server': True} if on_server else {})}
    for phase in ('start', 'export'):
        asyncio.run(measure({'lane': 'maintenance', 'checkpoint': {'phase': phase}, 'args': args}))
    assert seen == [('start', here), ('export', here)]


# --- The fit capability: once at the service's start, to every slot --------------------------------------------------


def test_the_service_finds_the_fit_capability_once_off_its_loop_and_gives_it_to_the_runner(monkeypatch):
    """The service's real loop never runs: the runner stands in and stops it as it opens."""
    threads = []

    def capability():
        threads.append(threading.get_ident())
        return FIT

    captured: dict = {}

    class Stop(Exception):
        pass

    class Runner:
        def __init__(self, dsn, handlers, **options):
            captured.update(options)

        async def __aenter__(self):
            raise Stop()

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(map_refit, 'fit_capability', capability)
    monkeypatch.setattr(job_service, 'local_runner', Runner)
    with pytest.raises(Stop):
        asyncio.run(job_service.run_service('postgres://unused'))
    assert captured['fit'] is FIT
    assert len(threads) == 1 and threads[0] != threading.get_ident()  # found in a thread, not on the event loop


def test_a_fit_capability_that_fails_never_stops_the_runner_and_every_slot_says_it_could_not_be_checked(
    monkeypatch,
    caplog,
):
    """Any failure of the record (here, reading the host's memory) is logged with its traceback; the service still
    reaches its runner (a stand-in: its real loop never runs), and every slot records that it could not be checked,
    which the server's offer reads as cannot."""

    def capability():
        raise OSError('no /proc/meminfo')

    captured: dict = {}

    class Stop(Exception):
        pass

    class Runner:
        def __init__(self, dsn, handlers, **options):
            captured.update(options, handlers=handlers)

        async def __aenter__(self):
            raise Stop()

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(map_refit, 'fit_capability', capability)
    monkeypatch.setattr(job_service, 'local_runner', Runner)
    with caplog.at_level('WARNING', logger=job_service.logger.name), pytest.raises(Stop):
        asyncio.run(job_service.run_service('postgres://unused'))
    record = {'contained': False, 'reason': 'could not be checked: no /proc/meminfo'}
    assert captured['fit'] == record
    (warning,) = [item for item in caplog.records if 'map fit' in item.getMessage()]
    assert warning.exc_info is not None and 'no /proc/meminfo' in str(warning.exc_info[1])
    # The runner the service would open gives every slot that record (local_runner passes its options on).
    options = {key: value for key, value in captured.items() if key != 'handlers'}
    runner = job_runner.JobRunner(None, captured['handlers'], heartbeat_connect=lambda: None, slots=3, **options)
    assert [worker.fit for worker in runner.workers] == [record] * 3

    class Slots:
        async def fetch(self, query):
            return [{'fit': record}]

    assert asyncio.run(map_refit.server_fit(Slots())) == ('could not be checked: no /proc/meminfo', None)


def test_every_slot_takes_the_fit_and_writes_it_where_it_writes_its_placements(monkeypatch):
    async def handler(job):
        return StepResult(finished=True)

    runner = job_runner.JobRunner(
        None,
        {'example': handler},
        heartbeat_connect=lambda: None,
        slots=3,
        placements=SEPARATE_WORKERS,
        fit=FIT,
    )
    assert [worker.fit for worker in runner.workers] == [FIT] * 3
    written = []

    async def heartbeat(source, worker_id, kinds, current_job_id=None, placements=None, fit=None):
        written.append((placements, fit))

    monkeypatch.setattr(job_runner, 'worker_heartbeat', heartbeat)
    for worker in runner.workers:
        asyncio.run(worker.heartbeat())
    assert written == [(SEPARATE_WORKERS, FIT)] * 3


# --- The replace waits for a claim holding the old row ---------------------------------------------------------------


@needs_postgres
def test_the_replace_waits_past_the_queues_lock_timeout_for_a_holder_that_lets_go(registry_database):
    """The queue transaction gives up on a lock after 100 ms; the replace's lock on the old row waits (within the
    transaction's statement timeout), so a claim holding the row for longer is waited for, not answered busy."""

    async def scenario(database):
        await seed(database, n=30)
        schedule = dict(await add_schedule(database))
        old, created = await dataset_schedules.run_now(database.pool, schedule, 1)
        assert created and old['placement'] == 'compute'
        async with database.pool.acquire() as holder:
            transaction = holder.transaction()
            await transaction.start()
            await holder.execute('SELECT 1 FROM jobs WHERE id=$1 FOR UPDATE', old['id'])
            call = asyncio.create_task(dataset_schedules.run_on_server(database.pool, schedule, 1))
            await asyncio.sleep(0.5)
            assert not call.done()
            await transaction.rollback()
        job, created, replaced = await call
        assert created and replaced == old['id'] and job['placement'] == 'server'
        row = await database.fetchrow('SELECT state, message FROM jobs WHERE id=$1', old['id'])
        assert (row['state'], row['message']) == ('cancelled', map_refit.REPLACED)

    registry_database(scenario)
