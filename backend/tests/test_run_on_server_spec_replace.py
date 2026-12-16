"""An on-server re-fit replaces a re-fit of the same map that waits for a compute worker and never started (contract
g25, rule 10): tests 12 and 13 of the contract's section 2. Written from the contract, not from the code, through the
route (POST …/schedules/{schedule_id}/run, `{"on_server": true}` by an administrator, on deployment (b) whose live
slot says it can contain a fit) and the rows it leaves. Test 13 shows the race with a claim without chance: a second
database connection holds the old job's row FOR UPDATE, as a claim holding it as one of its candidates does, and the
test waits until the request waits for that row before the holder starts the job or lets it go.

"Untouched" is read as the old job's whole row unchanged, and no cancel request is its `job_controls` row's
`cancel_requested` false. On the code before the change the request is today's Run now, which returns the job already
queued, so the replacing tests fail; the pins (today's Run now replaces nothing) pass.
"""

import asyncio
import os

import pytest

from backend import map_refit
from backend.map_artifacts import LocalArtifactStore
from backend.tests import test_field_registry_postgres
from backend.tests import test_map_refit_remote as remote
from backend.tests.lane_order_spec_helpers import (
    REFIT,
    SEPARATE_WORKERS,
    compute_worker,
    finish,
    slot_on_record,
    take,
)
from backend.tests.run_on_server_spec_helpers import (
    ADMIN,
    FIELD,
    REPLACED,
    add_schedule,
    cancel_requested,
    fit_slots,
    job_row,
    out_of_sight,
    refits,
    schedules_api,
)
from backend.tests.test_job_runner import make_worker
from backend.tests.test_map_refit import seed

registry_database = test_field_registry_postgres.registry_database
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)


async def _last_job(database, schedule_id):
    return str(await database.fetchval('SELECT last_job_id FROM dataset_job_schedules WHERE id = $1', schedule_id))


def test_12_a_compute_refit_queued_and_never_started_is_replaced(registry_database, monkeypatch):
    """Rule 10, test 12: a re-fit of the map queued for compute by today's Run now and never started is cancelled with
    the message "Replaced by a re-fit run on this server"; the on-server re-fit is queued (`created` true,
    `replaced_job_id` the old job's id), and the schedule's last job is the new one."""

    async def scenario(database):
        await fit_slots(database, SEPARATE_WORKERS)
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            old = await api.run_ok(ADMIN, schedule_id)
            new = await api.run_ok(ADMIN, schedule_id, on_server=True)
        assert (new['created'], new['replaced_job_id']) == (True, old['job_id']), new
        assert new['job_id'] != old['job_id']
        replaced = await job_row(database, old['job_id'])
        assert (replaced['state'], replaced['message'], replaced['started_at']) == ('cancelled', REPLACED, None)
        queued = await job_row(database, new['job_id'])
        assert (queued['state'], queued['placement'], queued['args'].get('on_server')) == ('queued', 'server', True)
        assert await _last_job(database, schedule_id) == new['job_id']
        assert [str(job['id']) for job in await refits(database)] == [old['job_id'], new['job_id']]

    registry_database(scenario)


async def _returned_untouched(database, api, schedule_id, existing_id):
    """An administrator's "Run on this server" returns the map's existing re-fit with `created` false and
    `replaced_job_id` null, and leaves it untouched with no cancel request; no other re-fit of the map is queued."""
    before = await job_row(database, existing_id)
    answer = await api.run_ok(ADMIN, schedule_id, on_server=True)
    assert (answer['created'], answer['job_id']) == (False, str(existing_id)), answer
    assert 'replaced_job_id' in answer and answer['replaced_job_id'] is None, answer
    assert await job_row(database, existing_id) == before
    assert await cancel_requested(database, existing_id) is False
    assert [job['id'] for job in await refits(database)] == [before['id']]


def test_12_a_running_compute_refit_is_returned_untouched(registry_database, monkeypatch):
    """Rule 10, test 12: a re-fit of the map that a compute worker started (running) is not replaced: returned with
    `created` false, untouched, and with no cancel request."""

    async def scenario(database):
        await fit_slots(database, SEPARATE_WORKERS)
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            old = await api.run_ok(ADMIN, schedule_id)
            worker_id = await compute_worker(database)  # on record, so its claim may take the re-fit (g22 test 20)
            running = await take(database, worker_id, placements=['compute'], kinds=[REFIT])
            assert running is not None and str(running['id']) == old['job_id'] and running['state'] == 'running'
            await _returned_untouched(database, api, schedule_id, running['id'])

    registry_database(scenario)


def test_12_a_compute_refit_put_back_after_it_started_at_its_fit_is_returned_untouched(
    registry_database,
    tmp_path,
    monkeypatch,
):
    """Rule 10, test 12: a re-fit of the map put back after it started, at its fit, waiting for a compute worker (its
    start handed to the server as a worker's claim hands it, the server-only runner's start and export done) is not
    replaced: returned with `created` false, untouched, and with no cancel request."""
    store = LocalArtifactStore(tmp_path)

    async def scenario(database):
        await seed(database, n=60)
        await fit_slots(database, SEPARATE_WORKERS)
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            old = await api.run_ok(ADMIN, schedule_id)
            job = await job_row(database, old['job_id'])
            await remote.hand_to_server(database, job)
            runner = await make_worker(
                database,
                {map_refit.KIND: map_refit.handler(database.pool, store, fits_here=False)},
                policies={map_refit.KIND: map_refit.POLICY},
                placements=('server',),
            )
            await slot_on_record(database, runner)
            await runner.run_once()  # its start and its export; the fit is handed to compute
            await out_of_sight(database, runner.worker_id)  # a slot of the test's own: rule 7a reads only (b)'s
            put_back = await job_row(database, old['job_id'])
            assert (put_back['state'], put_back['placement']) == ('queued', 'compute')
            assert (put_back['checkpoint'] or {}).get('phase') == 'fit' and put_back['started_at'] is not None
            await _returned_untouched(database, api, schedule_id, put_back['id'])

    registry_database(scenario)


def test_12_an_on_server_refit_is_returned_untouched(registry_database, monkeypatch):
    """Rule 10, test 12: a re-fit of the map that is itself `on_server` is not replaced by a second "Run on this
    server": returned with `created` false, untouched, and with no cancel request."""

    async def scenario(database):
        await fit_slots(database, SEPARATE_WORKERS)
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            first = await api.run_ok(ADMIN, schedule_id, on_server=True)
            assert first['created'] is True
            assert (await job_row(database, first['job_id']))['placement'] == 'server'
            await _returned_untouched(database, api, schedule_id, first['job_id'])

    registry_database(scenario)


def test_12_the_on_server_refit_queues_behind_a_rank_only_heal_job(registry_database, monkeypatch):
    """Rule 10 ("a rank-only heal job does not count, as today"), test 12: with a re-rank of the map queued, the
    on-server re-fit is queued beside it (`created` true, nothing replaced), the heal job untouched, and it starts only
    after the heal job has finished (the server's runner takes the heal job first, then nothing, then the re-fit)."""

    async def scenario(database):
        await fit_slots(database, SEPARATE_WORKERS)
        schedule_id = await add_schedule(database)
        async with database.pool.acquire() as connection, connection.transaction():
            heal, _ = await map_refit.submit_rank(connection, 1, FIELD)
        before = await job_row(database, heal['id'])
        async with schedules_api(database, monkeypatch) as api:
            new = await api.run_ok(ADMIN, schedule_id, on_server=True)
        assert new['created'] is True and new['job_id'] != str(heal['id'])
        assert 'replaced_job_id' in new and new['replaced_job_id'] is None, new
        assert await job_row(database, heal['id']) == before
        assert await cancel_requested(database, heal['id']) is False
        assert (await job_row(database, new['job_id']))['placement'] == 'server'
        first = await take(database, kinds=[REFIT])
        assert first is not None and first['id'] == heal['id']
        assert await take(database, kinds=[REFIT]) is None
        await finish(database, first)
        after = await take(database, kinds=[REFIT])
        assert after is not None and str(after['id']) == new['job_id']

    registry_database(scenario)


def test_12_pin_todays_run_now_replaces_nothing(registry_database, monkeypatch):
    """Rule 10 ("today's Run now replaces nothing"), test 12 (a pin): with a compute re-fit of the map queued and never
    started, today's Run now returns it with `created` false, untouched and with no cancel request, and queues
    nothing else."""

    async def scenario(database):
        await fit_slots(database, SEPARATE_WORKERS)
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            old = await api.run_ok(ADMIN, schedule_id)
            before = await job_row(database, old['job_id'])
            again = await api.run_ok(ADMIN, schedule_id)
        assert (again['created'], again['job_id']) == (False, old['job_id'])
        assert await job_row(database, old['job_id']) == before
        assert await cancel_requested(database, old['job_id']) is False
        assert len(await refits(database)) == 1

    registry_database(scenario)


class _LetGo(Exception):
    """The holder lets the row go without starting the job (its transaction rolls back)."""


async def _waiting_for(database, holder_pid, request):
    """Until the request waits for a lock the holder's connection holds (True), or ends first (False)."""

    async def blocked():
        while not request.done():
            if await database.fetchval(
                'SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE $1 = ANY(pg_blocking_pids(pid)))',
                holder_pid,
            ):
                return True
            await asyncio.sleep(0.02)
        return False

    return await asyncio.wait_for(blocked(), 60)  # only ends a hung test


@pytest.mark.parametrize('holder', ['starts_it', 'lets_it_go'])
def test_13_replace_against_a_claim_holding_the_old_jobs_row(registry_database, monkeypatch, holder):
    """Rule 10 (review 1), test 13, without chance: a second connection holds the old compute re-fit's row FOR UPDATE,
    as a claim holding it as a candidate does, while an administrator's "Run on this server" comes; the request waits
    for that row (FOR UPDATE, not SKIP LOCKED) and decides from `started_at` only then. The holder then starts it: the
    call returns the started job, `created` false, nothing cancelled and no on-server re-fit queued. Or the holder lets
    it go without starting it: it is replaced (cancelled with the message) and a compute worker's claim does not get it.
    Never a started compute re-fit and a queued on-server re-fit of one map."""

    async def scenario(database):
        await fit_slots(database, SEPARATE_WORKERS)
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            old = await api.run_ok(ADMIN, schedule_id)
            async with database.pool.acquire() as connection:
                try:
                    async with connection.transaction():
                        pid = await connection.fetchval('SELECT pg_backend_pid()')
                        held = await connection.fetch(
                            'SELECT id FROM jobs WHERE id = $1::uuid FOR UPDATE',
                            old['job_id'],
                        )
                        assert len(held) == 1
                        request = asyncio.create_task(api.run(ADMIN, schedule_id, on_server=True))
                        waited = await _waiting_for(database, pid, request)
                        if holder == 'lets_it_go':
                            raise _LetGo
                        await connection.execute(  # as a claim starts it, then commits
                            """UPDATE jobs SET state = 'running', worker_id = 'compute-claimer',
                                   lease_token = gen_random_uuid(),
                                   lease_expires_at = clock_timestamp() + interval '60 seconds',
                                   heartbeat_at = clock_timestamp(), updated_at = clock_timestamp(),
                                   attempt = attempt + 1, started_at = COALESCE(started_at, clock_timestamp())
                               WHERE id = $1::uuid""",
                            old['job_id'],
                        )
                except _LetGo:
                    pass  # rolled back: the row let go, never started
            response = await asyncio.wait_for(request, 60)
        assert waited, 'the request did not wait for the row the claim held'
        assert response.status_code == 202, response.text
        answer = response.json()
        jobs_of_the_map = await refits(database)
        if holder == 'starts_it':
            assert (answer['created'], answer['job_id'], answer['state']) == (False, old['job_id'], 'running'), answer
            assert ('replaced_job_id' in answer, answer.get('replaced_job_id')) == (True, None), answer
            started = await job_row(database, old['job_id'])
            assert (started['state'], started['worker_id']) == ('running', 'compute-claimer')
            assert await cancel_requested(database, old['job_id']) is False
            assert [str(job['id']) for job in jobs_of_the_map] == [old['job_id']]
        else:
            assert (answer['created'], answer['replaced_job_id']) == (True, old['job_id']), answer
            replaced = await job_row(database, old['job_id'])
            assert (replaced['state'], replaced['message'], replaced['started_at']) == ('cancelled', REPLACED, None)
            await compute_worker(database)  # a live worker: a compute claim could take a compute re-fit now
            assert await take(database, 'compute-claimer', placements=['compute'], kinds=[REFIT]) is None
            assert [str(job['id']) for job in jobs_of_the_map] == [old['job_id'], answer['job_id']]
            assert (await job_row(database, answer['job_id']))['placement'] == 'server'

    registry_database(scenario, pool_size=8)
