"""The job an administrator's "Run on this server" queues, and how it runs (contract g25, rules 8 and 13): tests 5 to 8
of the contract's section 2. Written from the contract, not from the code. The job is queued through the route
(POST …/schedules/{schedule_id}/run with `{"on_server": true}`) on deployment (b), whose live slot says it can contain a
fit; it is then run as the existing re-fit tests run one (test_map_refit: the real export and publish, the fit's child
replaced by `fake_fit`) by a runner slot that takes server work only, with the re-fit handler as the job service wires
it for such a runner (`map_refit.handler(pool, fits_here=False)`, placements ('server',)), one step at a time.

On the code before the change the request is today's Run now: its job is queued for compute, which a server-only
runner never takes, so these tests fail. The pin that a re-fit that is not `on_server` still does not measure the
machine at its start passes.
"""

import os

import pytest

from backend import map_refit
from backend.map_artifacts import LocalArtifactStore
from backend.tests import test_field_registry_postgres
from backend.tests import test_map_refit_remote as remote
from backend.tests.lane_order_spec_helpers import SEPARATE_WORKERS, slot_on_record
from backend.tests.run_on_server_spec_helpers import (
    ADMIN,
    FIELD,
    add_schedule,
    fit_slots,
    job_row,
    schedules_api,
)
from backend.tests.test_job_runner import make_worker
from backend.tests.test_map_refit import OLD_X, fake_fit, map_points, map_state, seed

registry_database = test_field_registry_postgres.registry_database
__all__ = ['fake_fit', 'registry_database']
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
POINTS = 120


async def server_only_runner(database, store):
    """A slot of a runner that takes server work only (JOB_RUNNER_PLACEMENTS=server), with the re-fit handler as the
    job service wires it there, yielding after every step; on record with its placements, as its run() writes first."""
    worker = await make_worker(
        database,
        {map_refit.KIND: map_refit.handler(database.pool, store, fits_here=False)},
        policies={map_refit.KIND: map_refit.POLICY},
        placements=('server',),
        step_budget_seconds=0.001,
    )
    await slot_on_record(database, worker)
    return worker


async def queue_on_server(database, monkeypatch):
    """Deployment (b), its live slot saying it can contain a fit, and an administrator's "Run on this server" of the
    map's schedule: (the answer, the schedule's id)."""
    await fit_slots(database, SEPARATE_WORKERS)
    schedule_id = await add_schedule(database)
    async with schedules_api(database, monkeypatch) as api:
        answer = await api.run_ok(ADMIN, schedule_id, on_server=True)
    return answer, schedule_id


async def step(database, worker, job_id):
    """The job made ready now, and one claim by `worker` (one step: it yields after each)."""
    await database.execute('UPDATE jobs SET available_at = clock_timestamp() WHERE id = $1::uuid', job_id)
    await worker.run_once()


def test_05_the_jobs_row(registry_database, monkeypatch):
    """Rule 8, test 5: the job is queued with placement 'server', `args.on_server` true, in the maintenance lane,
    holding the one-fit-at-a-time resource (`map_fit`), with the schedule's id and no start window, by the
    administrator, and the schedule's last job is it."""

    async def scenario(database):
        answer, schedule_id = await queue_on_server(database, monkeypatch)
        job = await job_row(database, answer['job_id'])
        assert (job['kind'], job['placement'], job['lane'], job['resources']) == (
            map_refit.KIND,
            'server',
            'maintenance',
            {'exclusive': 'map_fit'},
        )
        assert job['args'].get('on_server') is True, job['args']
        assert (job['args'].get('field'), job['args'].get('schedule_id')) == (FIELD, schedule_id)
        assert job['args'].get('window_end') is None
        assert job['created_by'] == ADMIN['id']
        assert job['state'] == 'queued' and job['started_at'] is None
        last = await database.fetchval('SELECT last_job_id FROM dataset_job_schedules WHERE id = $1', schedule_id)
        assert str(last) == answer['job_id']

    registry_database(scenario)


def test_06_it_runs_whole_on_a_server_only_runner(registry_database, tmp_path, monkeypatch, fake_fit):
    """Rule 8, test 6: on a server-only runner every step runs in the server's runner (start, export, fit, publish,
    rank): the job succeeds, the map is re-fitted (every point moved to the new map, a new model recorded), the fit ran
    here, and at no step is its placement 'compute' (read before the first step and after each)."""
    store = LocalArtifactStore(tmp_path)

    async def scenario(database):
        await seed(database, n=POINTS)
        old = await map_points(database)
        answer, _ = await queue_on_server(database, monkeypatch)
        worker = await server_only_runner(database, store)
        phases, placements = [], []
        for _ in range(20):
            row = await job_row(database, answer['job_id'])
            placements.append(row['placement'])
            if row['state'] in ('succeeded', 'failed', 'cancelled'):
                break
            phases.append((row['checkpoint'] or {}).get('phase', 'start'))
            await step(database, worker, answer['job_id'])
        assert 'compute' not in placements, list(zip(phases, placements))
        assert row['state'] == 'succeeded', row
        assert phases == ['start', 'export', 'fit', 'publish'], phases
        assert len(fake_fit) == 1, 'the fit ran in this runner'
        new = await map_points(database)
        assert set(new) == set(old) and all(x > OLD_X + 50 for x, _ in new.values())
        assert (await map_state(database))['model_id'] is not None

    registry_database(scenario)


def test_07_a_compute_worker_never_gets_it_at_any_phase(registry_database, tmp_path, monkeypatch, fake_fit):
    """Rule 8, test 7: at each of its phases put back to the queue (before its start, at its export, its fit and its
    publish), a compute worker's claim through the worker API returns nothing (204) and leaves the job's row as it was;
    the server-only runner then takes the next step, and the job succeeds."""
    store = LocalArtifactStore(tmp_path)

    async def scenario(database):
        await seed(database, n=POINTS)
        answer, _ = await queue_on_server(database, monkeypatch)
        job_id = answer['job_id']
        headers = await remote.setup(database, monkeypatch)
        runner = await server_only_runner(database, store)
        claimed_at = []
        async with remote.client() as api:
            worker = remote.Worker(api, headers)
            await worker.register()
            for _ in range(20):
                await database.execute('UPDATE jobs SET available_at = clock_timestamp() WHERE id = $1::uuid', job_id)
                before = await job_row(database, job_id)
                if before['state'] != 'queued':
                    break
                claimed_at.append((before['checkpoint'] or {}).get('phase', 'start'))
                claim = await worker.claim()
                assert claim.status_code == 204, claim.text
                assert await job_row(database, job_id) == before, f'the claim changed the job at {claimed_at[-1]}'
                await runner.run_once()
        assert before['state'] == 'succeeded', before
        assert claimed_at == ['start', 'export', 'fit', 'publish'], claimed_at
        assert len(fake_fit) == 1

    registry_database(scenario)


@pytest.mark.parametrize('lacking', ['memory', 'containment'])
def test_08_on_a_server_only_runner_its_start_measures_this_machine(
    registry_database,
    tmp_path,
    monkeypatch,
    fake_fit,
    lacking,
):
    """Rule 8 ("memory is the existing rule, unchanged"), test 8: on a server-only runner, with the allowance stood in
    below the map's need, the on-server job is skipped at its start with the existing "Not enough memory" reason and its
    sizes; with containment unavailable, with the existing containment reason. Projection was never paused (the map's
    `active_job_id` stays empty), no fit ran, the old map stays, and the schedule's `last_result` has the reason."""
    store = LocalArtifactStore(tmp_path)

    async def scenario(database):
        await seed(database, n=POINTS)
        answer, schedule_id = await queue_on_server(database, monkeypatch)
        if lacking == 'memory':
            monkeypatch.setattr(map_refit, 'fit_allowance', lambda: (512 * 1024**2, 128 * 1024**3))
        else:

            def unavailable(*args, **kwargs):
                raise map_refit.ContainmentUnavailable('systemd-run is not installed')

            monkeypatch.setattr(map_refit, 'containment', unavailable)
        worker = await server_only_runner(database, store)
        await step(database, worker, answer['job_id'])
        finished = await job_row(database, answer['job_id'])
        assert finished['state'] == 'succeeded', finished
        skipped = (finished['result'] or {}).get('skipped', '')
        if lacking == 'memory':
            need = map_refit.gigabytes(map_refit.minimum_fit_bytes(POINTS, 8))
            reason = f'Not enough memory to fit this map: it needs at least {need} and 0.5 GB is available'
            assert skipped.startswith(reason), skipped
            assert 'while keeping 20% of 128.0 GB RAM free' in skipped, skipped
        else:
            assert skipped == 'Memory containment is not available on this machine: systemd-run is not installed'
        assert finished['message'] == f'Skipped: {skipped}'
        assert fake_fit == []
        assert await map_refit.read_state(database, 1, FIELD) is None  # its start never marked the map active
        assert all(x < OLD_X + 50 for x, _ in (await map_points(database)).values())
        last = await database.fetchval('SELECT last_result FROM dataset_job_schedules WHERE id = $1', schedule_id)
        assert last == {'skipped': skipped}

    registry_database(scenario)


def test_08_pin_on_the_same_runner_a_refit_not_on_server_does_not_measure_the_machine(
    registry_database,
    tmp_path,
    monkeypatch,
):
    """Rule 8 (a re-fit that is not `on_server` behaves as today), test 8 (a pin): on the same server-only runner, with
    the allowance stood in below the map's need, a re-fit queued by today's Run now, its start handed to the server as
    a compute worker's claim hands it, is not skipped at its start: it pauses projection and goes on to its export."""
    store = LocalArtifactStore(tmp_path)

    async def scenario(database):
        await seed(database, n=POINTS)
        await fit_slots(database, SEPARATE_WORKERS)
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            answer = await api.run_ok(ADMIN, schedule_id)
        job = await job_row(database, answer['job_id'])
        assert job['placement'] == 'compute'
        await remote.hand_to_server(database, job)
        monkeypatch.setattr(map_refit, 'fit_allowance', lambda: (512 * 1024**2, 128 * 1024**3))
        worker = await server_only_runner(database, store)
        await step(database, worker, answer['job_id'])
        after = await job_row(database, answer['job_id'])
        assert after['state'] == 'queued' and after['result'] is None, after
        assert (after['checkpoint'] or {}).get('phase') == 'export', after
        state = await map_refit.read_state(database, 1, FIELD)
        assert state is not None and state['active_job_id'] == after['id']

    registry_database(scenario)
