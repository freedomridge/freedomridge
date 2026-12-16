"""A never-started map re-fit that waits only for a compute worker is ended after 12 hours (contract g22, rule 8):
test 16 of the contract's section 2. Written from the contract, not from the code. The expiry is the runner's pass
for fits no compute worker claims (map_refit.expire_unclaimed_fits, every 10 minutes); each test calls it where the
runner would. The pass works the wait out from the jobs' own times (the re-fit's `available_at`, the end of the last
job that held it back), so each test moves time on by moving those times into the past (lane_order_spec_helpers.age).
The kind of deployment is the runner slots' `workers` rows (rule 6's signal, as lane_order_spec_helpers.py reads it),
with the runner's own JOB_RUNNER_PLACEMENTS set to match.

On the code before the change the re-fit that must be ended is not, so that test fails; the cases that must not be
ended pass.
"""

import os

import pytest

from backend import map_refit
from backend.tests import test_field_registry_postgres
from backend.tests.lane_order_spec_helpers import (
    ONE_MACHINE,
    PLACE,
    REFIT,
    SEPARATE_WORKERS,
    age,
    compute_worker,
    finish,
    launcher_on,
    queue,
    row,
    server_slots,
    take,
)

registry_database = test_field_registry_postgres.registry_database
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)


async def deployment(database, monkeypatch, kind):
    """The runner slots' rows of a `kind` of deployment, and the runner's setting to match."""
    if kind == 'separate_workers':
        monkeypatch.setenv('JOB_RUNNER_PLACEMENTS', 'server')
        await server_slots(database, SEPARATE_WORKERS)
    elif kind == 'one_machine':
        monkeypatch.setenv('JOB_RUNNER_PLACEMENTS', 'server,compute')
        await server_slots(database, ONE_MACHINE)
    elif kind == 'no_live_server_slot':  # unknown
        monkeypatch.setenv('JOB_RUNNER_PLACEMENTS', 'server')
        await server_slots(database, SEPARATE_WORKERS, seconds_ago=120)
    else:
        assert kind == 'no_server_slot_row'  # unknown
        monkeypatch.setenv('JOB_RUNNER_PLACEMENTS', 'server')


async def expire(database):
    """The runner's pass for re-fits no compute worker takes: how many it ended."""
    return await map_refit.expire_unclaimed_fits(database.pool)


async def still_waiting(database, refit):
    kept = await row(database, refit)
    assert (kept['state'], kept['started_at'], kept['finished_at']) == ('queued', None, None)


def test_16_a_refit_that_waited_12_hours_only_for_a_worker_is_ended_and_its_lane_goes_on(
    registry_database,
    monkeypatch,
):
    """Rule 8, test 16: where compute work is left to separate workers, a never-started re-fit held by nothing but a
    worker that may take it (the launcher on, no machine coming) is left inside the limit (at once, after 11 hours)
    and holds its lane meanwhile; after 13 hours the expiry ends it with a message that says no compute worker started
    it, and its lane's next job starts."""

    async def scenario(database):
        await deployment(database, monkeypatch, 'separate_workers')
        await launcher_on(database, monkeypatch)  # on, though no machine comes: so the re-fit holds its lane (rule 2)
        refit = await queue(database, REFIT)
        following = await queue(database, PLACE)
        assert await expire(database) == 0
        await age(database, 11, refit)
        assert await expire(database) == 0
        await still_waiting(database, refit)
        assert await take(database) is None  # the server's runner: the re-fit holds the lane (rule 2)
        await age(database, 2, refit)
        assert await expire(database) == 1
        ended = await row(database, refit)
        assert ended['state'] == 'cancelled' and ended['finished_at'] is not None
        message = (ended['message'] or '').lower()
        assert 'compute worker' in message and 'start' in message, ended['message']
        assert (await take(database))['id'] == following['id']

    registry_database(scenario)


@pytest.mark.parametrize('kind', ['one_machine', 'no_live_server_slot', 'no_server_slot_row'])
def test_16_a_refit_is_never_ended_unless_compute_work_is_left_to_separate_workers(
    registry_database,
    monkeypatch,
    kind,
):
    """Rule 8's must, test 16: only where rule 6's signal says compute work is left to separate workers; on one machine,
    and where it is unknown (no server slot heard from in the last 60 seconds), never: a never-started re-fit held by
    nothing for 13 hours is not ended."""

    async def scenario(database):
        await deployment(database, monkeypatch, kind)
        refit = await queue(database, REFIT)
        assert await expire(database) == 0
        await age(database, 13, refit)
        assert await expire(database) == 0
        await still_waiting(database, refit)

    registry_database(scenario)


def test_16_one_machine_a_refit_13_hours_behind_another_datasets_fit_is_not_ended(registry_database, monkeypatch):
    """Rule 8's must, test 16: on one machine a re-fit queued 13 hours behind another dataset's fit (one fit at a time,
    hours each) is not ended."""

    async def scenario(database):
        await deployment(database, monkeypatch, 'one_machine')
        await queue(database, REFIT, 2)
        fit = await take(database, placements=['server', 'compute'], kinds=[REFIT])  # the runner takes compute work
        assert fit['dataset_id'] == 2 and fit['state'] == 'running'
        refit = await queue(database, REFIT)
        assert await expire(database) == 0
        await age(database, 13, fit, refit)
        assert await expire(database) == 0
        await still_waiting(database, refit)

    registry_database(scenario)


def test_16_a_refit_for_the_servers_own_runner_is_never_ended_by_it(registry_database, monkeypatch):
    """Rule 8, test 16: a never-started re-fit queued for the server's own runner (a map's re-rank, placement 'server')
    is never ended by the expiry, after 13 hours on a deployment that leaves compute work to separate workers."""

    async def scenario(database):
        await deployment(database, monkeypatch, 'separate_workers')
        refit = await queue(
            database,
            REFIT,
            placement='server',
            resources={},
            args={'field': 'clip', 'schedule_id': None, 'window_end': None, 'rank_only': True},
        )
        assert await expire(database) == 0
        await age(database, 13, refit)
        assert await expire(database) == 0
        await still_waiting(database, refit)

    registry_database(scenario)


@pytest.mark.parametrize('behind', ['its_lanes_owner', 'another_datasets_fit', 'an_earlier_job'])
def test_16_time_behind_other_jobs_does_not_count_toward_the_12_hours(registry_database, monkeypatch, behind):
    """Rule 8's must, test 16: where compute work is left to separate workers, a never-started re-fit that waited 12
    hours behind its lane's owner (the contract's case), behind another dataset's fit, or behind an earlier job of its
    lane, and then 1 hour only for a worker, is not ended: only time spent waiting for nothing but a worker counts."""

    async def scenario(database):
        await deployment(database, monkeypatch, 'separate_workers')
        if behind == 'its_lanes_owner':
            await queue(database, PLACE)
            holder = await take(database, kinds=[PLACE])
            assert holder['state'] == 'running'
        elif behind == 'another_datasets_fit':
            await compute_worker(database)  # the worker fitting dataset 2's map: compute work can start (rule 2)
            await queue(database, REFIT, 2)
            holder = await take(database, 'compute-worker', placements=['compute'], kinds=[REFIT])
            assert holder['dataset_id'] == 2 and holder['state'] == 'running'
        else:
            holder = await queue(database, PLACE)
        refit = await queue(database, REFIT)
        assert await expire(database) == 0
        await age(database, 12, holder, refit)
        if behind == 'an_earlier_job':
            holder = await take(database, kinds=[PLACE])  # it starts only now, after 12 hours
            assert holder['state'] == 'running'
        await finish(database, holder)
        assert await expire(database) == 0
        await age(database, 1, holder, refit)
        assert await expire(database) == 0
        await still_waiting(database, refit)

    registry_database(scenario)
