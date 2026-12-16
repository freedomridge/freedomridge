"""An on-server re-fit needs no rule of its own in the queue (contract g25, rule 9): tests 9 to 11 of the contract's
section 2. Written from the contract, not from the code. By its placement ('server') alone it holds its place in its
lane as any server job (g22 rule 2 exempts only placement 'compute'), the 12-hour ending never ends it (both of
`expire_unclaimed_fits`' reads take placement 'compute'), and its waiting reason never names a compute worker. The job
is queued through the route by an administrator; the world is in run_on_server_spec_helpers.py, and g22's queue
helpers (lane_order_spec_helpers.py) queue, claim and age the other jobs.

On the code before the change the request is today's Run now, its job queued for compute: it holds nothing on
deployment (b), the 12-hour ending ends it, and there is no on-server re-fit whose reason to read, so these tests fail.
"""

import os

import pytest

from backend import map_refit
from backend.map_artifacts import LocalArtifactStore
from backend.tests import test_field_registry_postgres
from backend.tests.lane_order_spec_helpers import (
    BULK,
    PLACE,
    REFIT,
    SEPARATE_WORKERS,
    STATISTICS,
    age,
    queue,
    slot_on_record,
    started,
    take,
)
from backend.tests.run_on_server_spec_helpers import (
    ADMIN,
    DEPLOYMENTS,
    add_schedule,
    deployment,
    fit_slots,
    job_row,
    out_of_sight,
    schedules_api,
)
from backend.tests.test_job_runner import make_worker
from backend.tests.test_map_refit import seed

registry_database = test_field_registry_postgres.registry_database
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
# A slot of the server's runner with no map re-fit to take here: what it may take never changes what holds a lane.
NOT_REFITS = [PLACE, STATISTICS, BULK]


def test_09_in_its_lane_it_holds_its_place_and_a_compute_refit_beside_it_holds_nothing(
    registry_database,
    monkeypatch,
):
    """Rule 9, test 9: on deployment (b) a later maintenance job of the dataset (a placement of new samples on a map)
    does not start while the on-server re-fit is queued and never started; beside it, on another dataset, a re-fit
    queued for compute by today's Run now holds nothing (g22, unchanged): that dataset's later maintenance job
    starts."""

    async def scenario(database):
        await deployment(database, monkeypatch, 'b_server_only_no_worker_launcher_off')
        here, there = await add_schedule(database, 1), await add_schedule(database, 2)
        async with schedules_api(database, monkeypatch) as api:
            on_server = await api.run_ok(ADMIN, here, on_server=True)
            later_here = await queue(database, PLACE, 1)
            for_compute = await api.run_ok(ADMIN, there, dataset_id=2)
            later_there = await queue(database, PLACE, 2)
        refit_here = await job_row(database, on_server['job_id'])
        refit_there = await job_row(database, for_compute['job_id'])
        assert (refit_here['placement'], refit_there['placement']) == ('server', 'compute')
        taken = await take(database, kinds=NOT_REFITS)
        assert taken is not None and taken['id'] == later_there['id']
        assert await take(database, kinds=NOT_REFITS) is None
        assert await started(database, [refit_here, later_here, refit_there]) == set()

    registry_database(scenario)


async def _ended_by_the_12_hours(database):
    """The runner's pass for re-fits no compute worker took (every 10 minutes): how many it ended."""
    return await map_refit.expire_unclaimed_fits(database.pool)


def test_10_never_ended_by_the_12_hours_when_it_never_started(registry_database, monkeypatch):
    """Rule 9, test 10: where compute work is left to separate workers (deployment (b), the runner's own setting to
    match), an on-server re-fit 13 hours old that never started survives `expire_unclaimed_fits`; a re-fit queued for
    compute beside it (another dataset's, by today's Run now), as old, is ended as today."""

    async def scenario(database):
        monkeypatch.setenv('JOB_RUNNER_PLACEMENTS', 'server')
        await deployment(database, monkeypatch, 'b_server_only_no_worker_launcher_off')
        here, there = await add_schedule(database, 1), await add_schedule(database, 2)
        async with schedules_api(database, monkeypatch) as api:
            on_server = await api.run_ok(ADMIN, here, on_server=True)
            for_compute = await api.run_ok(ADMIN, there, dataset_id=2)
        kept, ended = await job_row(database, on_server['job_id']), await job_row(database, for_compute['job_id'])
        await age(database, 13, kept, ended)
        assert await _ended_by_the_12_hours(database) == 1
        assert (await job_row(database, for_compute['job_id']))['state'] == 'cancelled'
        survivor = await job_row(database, on_server['job_id'])
        assert (survivor['state'], survivor['started_at'], survivor['finished_at']) == ('queued', None, None)
        assert survivor['placement'] == 'server'

    registry_database(scenario)


def test_10_never_ended_by_the_12_hours_at_its_fit(registry_database, tmp_path, monkeypatch):
    """Rule 9, test 10: an on-server re-fit put back at its fit (by a server-only runner, after its start and export),
    13 hours there, survives `expire_unclaimed_fits`; a re-fit whose fit was handed to compute workers 13 hours ago
    beside it (another dataset's) is ended as today."""
    store = LocalArtifactStore(tmp_path)

    async def scenario(database):
        monkeypatch.setenv('JOB_RUNNER_PLACEMENTS', 'server')
        await seed(database, n=60)
        await fit_slots(database, SEPARATE_WORKERS)
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            on_server = await api.run_ok(ADMIN, schedule_id, on_server=True)
        runner = await make_worker(
            database,
            {map_refit.KIND: map_refit.handler(database.pool, store, fits_here=False)},
            policies={map_refit.KIND: map_refit.POLICY},
            placements=('server',),
            step_budget_seconds=0.001,
        )
        await slot_on_record(database, runner)
        for _ in range(4):
            at = await job_row(database, on_server['job_id'])
            if (at['checkpoint'] or {}).get('phase') == 'fit':
                break
            await database.execute('UPDATE jobs SET available_at = clock_timestamp() WHERE id = $1', at['id'])
            await runner.run_once()
        assert (at['state'], at['placement'], (at['checkpoint'] or {}).get('phase')) == ('queued', 'server', 'fit')
        assert at['started_at'] is not None
        # Another dataset's re-fit at its fit, handed to compute workers and not claimed since (its row as the hand-off
        # leaves it).
        handed = await queue(database, REFIT, 2)
        await database.execute(
            """UPDATE jobs SET started_at = clock_timestamp(), attempt = 1,
                   checkpoint = '{"phase": "fit", "rows": 60, "dimension": 8}'::jsonb
               WHERE id = $1""",
            handed['id'],
        )
        await age(database, 13, at, handed)
        assert await _ended_by_the_12_hours(database) == 1
        assert (await job_row(database, handed['id']))['state'] == 'cancelled'
        survivor = await job_row(database, on_server['job_id'])
        assert (survivor['state'], (survivor['checkpoint'] or {}).get('phase')) == ('queued', 'fit')
        assert survivor['finished_at'] is None

    registry_database(scenario)


@pytest.mark.parametrize('name', DEPLOYMENTS)
def test_11_its_waiting_reason_never_names_a_compute_worker(registry_database, monkeypatch, name):
    """Rule 9, test 11: on each of test 1's deployments the on-server re-fit, queued and never started, does not say it
    waits for a compute worker (the jobs API's `waiting_for`, as the Jobs panel reads it). It is queued first where the
    server can contain a fit (a live slot that says so), then that slot is no longer heard from and the deployment's
    rows are set."""

    async def scenario(database):
        await fit_slots(database, SEPARATE_WORKERS, prefix='queuer')
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            on_server = await api.run_ok(ADMIN, schedule_id, on_server=True)
            await out_of_sight(database, 'runner-host:queuer:%')
            await deployment(database, monkeypatch, name)
            reasons = await api.jobs.waiting_for(ADMIN)
        job = await job_row(database, on_server['job_id'])
        assert (job['state'], job['started_at'], job['placement']) == ('queued', None, 'server')
        said = reasons[on_server['job_id']][0] or ''
        assert 'compute worker' not in said, said

    registry_database(scenario)
