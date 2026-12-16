"""A job queued for compute holds its place in its lane only while something can start it (contract g22, DRAFT 9:
section 0 point 3, rule 2's compute condition): test 19 of the contract's section 2, the reviewer's five cases, and
the requirement review 6 put on a compute worker's claim. Written from the contract, not from the code.

Each case is a never-started map re-fit queued for compute at its dataset's maintenance lane's head, a later job of
the lane behind it (a placement of new samples on a map, server work), and the `workers` rows and the launcher's
setting each kind of deployment has: server slots that take compute work themselves (one machine) or leave it out;
a compute worker heard from just now (live), an hour ago (gone), or none; the on-demand launcher switched on as an
administrator saves it, or off (its default). The world, and how these tests read what the contract leaves to the
build, are in lane_order_spec_helpers.py; the claims are a slot of the server's runner (server work, every kind)
unless a case says otherwise.

On the code before the change no job holds a place, so the cases where the re-fit must hold fail, and those where it
holds nothing pass, as does the worker's first claim; rule 8's cases fail (nothing ends a never-started re-fit).
"""

import os

import pytest

from backend import map_refit
from backend.tests import test_field_registry_postgres
from backend.tests import test_map_refit_remote as remote
from backend.tests.lane_order_spec_helpers import (
    LONG_GONE_SECONDS,
    ONE_MACHINE,
    PLACE,
    REFIT,
    SEPARATE_WORKERS,
    age,
    compute_worker,
    finish,
    launcher_is_off,
    launcher_on,
    queue,
    row,
    server_slots,
    started,
    take,
)

registry_database = test_field_registry_postgres.registry_database
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)


async def deployment(database, monkeypatch, slots, *, worker=None, launcher=False):
    """The rows of a kind of deployment: three live server slots taking `slots`, and the runner's own setting to
    match; a compute worker 'live' or 'gone', or none; the launcher switched on, or left off. The worker's id, if
    any."""
    monkeypatch.setenv('JOB_RUNNER_PLACEMENTS', ','.join(slots))
    await server_slots(database, slots)
    worker_id = None
    if worker is not None:
        worker_id = await compute_worker(database, seconds_ago=0 if worker == 'live' else LONG_GONE_SECONDS)
    if launcher:
        await launcher_on(database, monkeypatch)
    else:
        assert await launcher_is_off(database)
    return worker_id


async def take_compute(database):
    """A claim by a compute claimer (compute work, the map re-fit)."""
    return await take(database, 'compute-claimer', placements=['compute'], kinds=[REFIT])


@pytest.mark.parametrize(
    'kind',
    ['one_machine', 'separate_workers_a_compute_worker_live', 'separate_workers_no_worker_the_launcher_on'],
)
def test_19_a_refit_queued_for_compute_holds_its_lane_while_something_can_start_it(
    registry_database,
    monkeypatch,
    kind,
):
    """Rule 2's compute condition, test 19's first two cases: a live server slot whose placements include compute; or
    server slots that leave it out with a live compute worker, or with no worker and the launcher on. The re-fit holds
    its lane: the later job does not start; a compute claimer takes the re-fit."""

    async def scenario(database):
        if kind == 'one_machine':
            await deployment(database, monkeypatch, ONE_MACHINE)
        elif kind == 'separate_workers_a_compute_worker_live':
            await deployment(database, monkeypatch, SEPARATE_WORKERS, worker='live')
        else:
            await deployment(database, monkeypatch, SEPARATE_WORKERS, launcher=True)
        refit = await queue(database, REFIT)
        later = await queue(database, PLACE)
        assert await take(database) is None
        assert await started(database, [refit, later]) == set()
        assert (await take_compute(database))['id'] == refit['id']

    registry_database(scenario)


@pytest.mark.parametrize('worker', [None, 'gone'], ids=['no_compute_worker', 'a_compute_worker_gone_an_hour'])
def test_19_with_nothing_that_can_start_it_a_refit_queued_for_compute_holds_nothing(
    registry_database,
    monkeypatch,
    worker,
):
    """Rule 2's compute condition, test 19's third case: server slots that leave compute out, no live compute worker
    (none, or one last heard from an hour ago), the launcher off. The re-fit holds nothing: the later job starts, and
    the re-fit stays queued, never started."""

    async def scenario(database):
        await deployment(database, monkeypatch, SEPARATE_WORKERS, worker=worker)
        refit = await queue(database, REFIT)
        later = await queue(database, PLACE)
        assert (await take(database))['id'] == later['id']
        kept = await row(database, refit)
        assert (kept['state'], kept['started_at']) == ('queued', None)

    registry_database(scenario)


def test_19_a_compute_worker_arriving_later_makes_the_refit_hold_from_then(registry_database, monkeypatch):
    """Rule 2's compute condition, test 19's fourth case: with nothing that can start it the re-fit holds nothing and
    the lane's later job starts. Then a compute worker is heard from again (its row made live): the job that started
    meanwhile owns the lane as any owner does; once it ends, the re-fit holds: a job of the lane queued after that does
    not start before it, and a compute claimer takes the re-fit."""

    async def scenario(database):
        worker_id = await deployment(database, monkeypatch, SEPARATE_WORKERS, worker='gone')
        refit = await queue(database, REFIT)
        first = await queue(database, PLACE)
        meanwhile = await take(database)
        assert meanwhile['id'] == first['id']
        await database.execute('UPDATE workers SET heartbeat_at = clock_timestamp() WHERE id = $1', worker_id)
        assert await take_compute(database) is None  # the lane's owner keeps it
        await finish(database, meanwhile)
        after = await queue(database, PLACE)
        assert await take(database) is None
        assert await started(database, [refit, after]) == set()
        fit = await take_compute(database)
        assert fit['id'] == refit['id']
        assert await take(database) is None
        await finish(database, fit)
        assert (await take(database))['id'] == after['id']

    registry_database(scenario)


@pytest.mark.parametrize('held', [False, True], ids=['held_nothing', 'held_its_lane'])
def test_19_rule_8_ends_it_at_the_limit_with_no_worker_whether_or_not_it_held(registry_database, monkeypatch, held):
    """Rule 8 (DRAFT 9: now the only thing that ends a re-fit nothing can start), test 19's fifth case: compute work
    left to separate workers and no compute worker; with the launcher off the re-fit holds nothing, with it on (no
    machine comes) it holds its lane. Either way, having waited 13 hours only for a worker, the expiry ends it with its
    message, and the later job of its lane starts."""

    async def scenario(database):
        await deployment(database, monkeypatch, SEPARATE_WORKERS, launcher=held)
        refit = await queue(database, REFIT)
        later = await queue(database, PLACE)
        if held:
            assert await take(database) is None  # it holds its lane meanwhile
        assert await map_refit.expire_unclaimed_fits(database.pool) == 0
        await age(database, 13, refit)
        assert await map_refit.expire_unclaimed_fits(database.pool) == 1
        ended = await row(database, refit)
        assert ended['state'] == 'cancelled' and ended['finished_at'] is not None
        message = (ended['message'] or '').lower()
        assert 'compute worker' in message and 'start' in message, ended['message']
        assert (await take(database))['id'] == later['id']

    registry_database(scenario)


def test_19_a_compute_worker_gone_from_the_rows_gets_the_job_with_its_first_claim(registry_database, monkeypatch):
    """Rule 2, review 6's requirement (beyond test 19's five cases): a compute worker's claim moves its own
    `heartbeat_at`, committed, before the claim reads the queue. So a worker last heard from an hour ago, on a
    deployment where nothing else can start the re-fit, gets it with its first claim over the worker API (its start
    is the server's, so the worker hands it straight to the server)."""

    async def scenario(database):
        await deployment(database, monkeypatch, SEPARATE_WORKERS)
        headers = await remote.setup(database, monkeypatch)
        refit = await queue(database, REFIT)
        async with remote.client() as api:
            worker = remote.Worker(api, headers)
            await worker.register()
            await database.execute(
                "UPDATE workers SET heartbeat_at = clock_timestamp() - $2::float8 * interval '1 second' WHERE id = $1",
                worker.id,
                LONG_GONE_SECONDS,
            )
            assert (await worker.claim()).status_code == 204
        taken = await row(database, refit)
        assert taken['worker_id'] == worker.id and taken['started_at'] is not None
        assert (taken['state'], taken['placement']) == ('queued', 'server')

    registry_database(scenario)


async def hours_ago(database, job, *, queued, started=None, finished=None):
    """Sets when `job` was queued and made ready, and (if given) started and finished, so many hours ago; a running
    job's lease stays live."""
    await database.execute(
        """UPDATE jobs SET created_at = clock_timestamp() - $2::float8 * interval '1 hour',
               available_at = clock_timestamp() - $2::float8 * interval '1 hour',
               started_at = COALESCE(clock_timestamp() - $3::float8 * interval '1 hour', started_at),
               finished_at = COALESCE(clock_timestamp() - $4::float8 * interval '1 hour', finished_at),
               updated_at = clock_timestamp() - COALESCE($4::float8, $3::float8, $2::float8) * interval '1 hour'
           WHERE id = $1""",
        job['id'],
        queued,
        started,
        finished,
    )


@pytest.mark.parametrize(
    'case,ended',
    [
        ('nothing_can_start_it_a_later_job_ran_until_an_hour_ago', True),
        ('nothing_can_start_it_a_later_job_still_running', True),
        ('nothing_can_start_it_a_job_ahead_ended_an_hour_ago', False),
        ('a_live_compute_worker_a_later_job_ran_until_an_hour_ago', False),
    ],
)
def test_19_rule_8_counts_by_whether_anything_can_start_the_refit(registry_database, monkeypatch, case, ended):
    """Rule 8's count (review 7), on a deployment that leaves compute work to workers, the re-fit ready one hour past
    the limit. With nothing that can start it, jobs behind it in the lane did not hold it back: one that ran until an
    hour ago, or is still running, does not restart the count, and the re-fit is ended (even while that job owns the
    lane); a job AHEAD of it that ended an hour ago does, and it is not ended. With a live compute worker the count
    runs from the end of the lane's last owner, whichever job: the first history is not ended."""

    async def scenario(database):
        await deployment(database, monkeypatch, SEPARATE_WORKERS)  # nothing can start it: no worker, launcher off
        ready = map_refit.UNCLAIMED_FIT_HOURS + 1
        if 'job_ahead' in case:
            other = await queue(database, PLACE)
            refit = await queue(database, REFIT)
        else:
            refit = await queue(database, REFIT)
            other = await queue(database, PLACE)
        running = await take(database, kinds=[PLACE])
        assert running['id'] == other['id']  # ahead of it, or let past it while nothing can start it
        if 'still_running' not in case:
            await finish(database, running)
        if 'job_ahead' in case:
            await hours_ago(database, other, queued=ready + 0.2, started=ready + 0.1, finished=1)
        elif 'still_running' in case:
            await hours_ago(database, other, queued=ready - 0.1, started=ready - 0.2)
        else:
            await hours_ago(database, other, queued=ready - 0.1, started=ready - 0.2, finished=1)
        await hours_ago(database, refit, queued=ready)
        if case.startswith('a_live_compute_worker'):
            await compute_worker(database)  # a worker that has just come: the re-fit is not ended under it
        assert await map_refit.expire_unclaimed_fits(database.pool) == (1 if ended else 0)
        after = await row(database, refit)
        if ended:
            assert after['state'] == 'cancelled' and after['finished_at'] is not None
            message = (after['message'] or '').lower()
            assert 'compute worker' in message and 'start' in message, after['message']
        else:
            assert (after['state'], after['started_at'], after['finished_at']) == ('queued', None, None)
        if 'still_running' in case:
            assert (await row(database, other))['state'] == 'running'

    registry_database(scenario)
