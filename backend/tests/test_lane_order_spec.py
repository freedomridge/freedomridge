"""A lane's jobs start in the order they were queued (contract g22), as a claim returns them: tests 1 to 10 and 13 to 15
of the contract's section 2. Written from the contract, not from the code. Each holds its point by construction: a
second database connection holds a row FOR UPDATE where another claim holding it as a candidate would, and times are
set in the database, never slept for. The world, and how these tests read what the contract leaves to the build, are
in lane_order_spec_helpers.py; tests 11 and 17 are in test_lane_order_spec_waiting.py, 16 in
test_lane_order_spec_expiry.py.

A claim is a slot of the server's runner (server work, every kind) unless a test says otherwise. On the code before the
change the tests of the new order fail (1, 2, 7, 8); the pins of what stays as it is pass (3 to 6, 9, 10, 13 to 15).
"""

import ast
import asyncio
import os
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import pytest

from backend import dataset_deletion, job_queue, job_service, map_refit
from backend.tests import test_field_registry_postgres
from backend.tests import test_map_refit_remote as remote
from backend.tests.lane_order_spec_helpers import (
    BULK,
    DATA_SETS,
    INDEX_BUILD,
    PLACE,
    REFIT,
    RESCORE,
    RETIRED,
    STATISTICS,
    add_datasets,
    compute_worker,
    end_restore_recovery,
    finish,
    holding,
    queue,
    row,
    start_restore_recovery,
    started,
    take,
)

registry_database = test_field_registry_postgres.registry_database
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)


def test_01_a_lanes_first_job_held_by_another_claim_keeps_its_place(registry_database):
    """Rules 2 and 4, test 1 (the race): a second connection holds the lane's first job's row FOR UPDATE, as a claim
    holding it as a candidate does. A claim returns no job of that lane, and another lane's job that is ready;
    released, the next claim takes the first job, and the second starts only after it has finished."""

    async def scenario(database):
        first = await queue(database, BULK)
        second = await queue(database, RESCORE)
        other_lane = await queue(database, PLACE)
        async with holding(database, first):
            assert (await take(database))['id'] == other_lane['id']
            assert await take(database) is None
            assert await started(database, [first, second]) == set()
        taken = await take(database)
        assert taken['id'] == first['id']
        assert await take(database) is None
        await finish(database, taken)
        assert (await take(database))['id'] == second['id']

    registry_database(scenario)


def test_02_a_claim_reading_past_32_held_rows_takes_no_lanes_second_job(registry_database):
    """Rules 2 and 4, test 2 (more than 32 ready rows): a second connection holds the first jobs of 32 lanes, the 32
    rows a claim reads first. A claim reads past them and takes no lane's second job, but another lane's only job;
    released, the claims take the 32 first jobs and still no second one."""

    async def scenario(database):
        await add_datasets(database, 3, 17)
        lanes = [(dataset_id, lane) for dataset_id in range(1, 17) for lane in ('user', 'maintenance')]
        kinds = {'user': BULK, 'maintenance': PLACE}
        firsts = [await queue(database, kinds[lane], dataset_id, lane=lane) for dataset_id, lane in lanes]
        seconds = [await queue(database, kinds[lane], dataset_id, lane=lane) for dataset_id, lane in lanes]
        alone = await queue(database, BULK, 17)
        assert len(firsts) == 32
        async with holding(database, *firsts):
            assert (await take(database))['id'] == alone['id']
            assert await take(database) is None
        taken = [await take(database) for _ in firsts]
        assert {job['id'] for job in taken if job is not None} == {job['id'] for job in firsts}
        assert await take(database) is None
        assert await started(database, seconds) == set()

    registry_database(scenario)


def test_03_pin_a_first_job_waiting_for_an_exclusive_resource_lets_the_next_start(registry_database):
    """Rule 2's kept exclusive rule, test 3 (a pin): a lane's first job, an index build waiting for the resource
    another dataset's build owns, holds nothing: the lane's next job starts. The build starts once the owner ends."""

    async def scenario(database):
        await queue(database, INDEX_BUILD, 2)
        owner = await take(database, kinds=[INDEX_BUILD])
        assert owner['dataset_id'] == 2 and owner['state'] == 'running'
        build = await queue(database, INDEX_BUILD)
        following = await queue(database, BULK)
        taken = await take(database)
        assert taken['id'] == following['id']
        assert await started(database, [build]) == set()
        await finish(database, taken)
        assert await take(database) is None
        await finish(database, owner)
        assert (await take(database))['id'] == build['id']

    registry_database(scenario)


def test_04_pin_a_first_job_asked_to_be_cancelled_holds_nothing(registry_database):
    """Rule 2, test 4 (a pin): the lane's first job is asked to be cancelled while another connection holds its row
    (so it is still queued when the claim reads): it holds nothing, and the lane's next job starts."""

    async def scenario(database):
        first = await queue(database, BULK)
        following = await queue(database, RESCORE)
        async with holding(database, first):
            asked = await job_queue.cancel_job(database.pool, first['id'])
            assert asked is not None and asked['state'] == 'queued' and asked['cancel_requested']
            assert (await take(database))['id'] == following['id']
            assert (await row(database, first))['state'] == 'queued'
        await take(database)  # reaps it
        assert (await row(database, first))['state'] == 'cancelled'

    registry_database(scenario)


@pytest.mark.parametrize('put_back', ['lease_expired', 'backed_off', 'step_put_back'])
def test_05_a_put_back_owner_is_taken_again_before_a_job_queued_while_it_ran(registry_database, put_back):
    """Rule 2's must, test 5: a job put back after it started (its lease expired, a back-off, a step put back) owns its
    lane and is taken again at its retry time, though its new available_at is behind a never-started job of its lane
    queued while it ran; that one starts only after it has finished."""

    async def scenario(database):
        await queue(database, BULK)
        owner = await take(database)
        waiting = await queue(database, RESCORE)
        if put_back == 'lease_expired':
            await database.execute(
                "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 millisecond' WHERE id = $1",
                owner['id'],
            )
            assert await take(database) is None  # its sweep puts the owner back, ready after its back-off
        elif put_back == 'backed_off':
            await job_queue.defer_job(
                database.pool,
                owner['id'],
                owner['lease_token'],
                {'message': 'interrupted'},
                delay_seconds=30,
            )
            assert await take(database) is None
        else:
            await job_queue.publish_step(
                database.pool,
                owner['id'],
                owner['lease_token'],
                checkpoint={'unit': 1},
                release=True,
            )
        put = await row(database, owner)
        assert put['state'] == 'queued' and put['started_at'] is not None
        assert put['available_at'] > (await row(database, waiting))['available_at']
        if put_back != 'step_put_back':
            await database.execute('UPDATE jobs SET available_at = clock_timestamp() WHERE id = $1', owner['id'])
        again = await take(database)
        assert again['id'] == owner['id']
        assert await take(database) is None
        assert await started(database, [waiting]) == set()
        await finish(database, again)
        assert (await take(database))['id'] == waiting['id']

    registry_database(scenario)


def test_06_pin_a_first_job_of_a_kind_no_handler_knows_holds_nothing(registry_database):
    """Rule 2's must, test 6 (a pin): a lane's first job is of a kind no worker of this release has a handler for (kept
    out of job_queue.RUNNABLE_KINDS: that is the point); it holds nothing, and the lane's next job starts (the slot
    claims the kinds it has handlers for)."""

    async def scenario(database):
        retired = await queue(database, RETIRED)
        following = await queue(database, BULK)
        assert (await take(database, kinds=[BULK, RESCORE, PLACE, STATISTICS]))['id'] == following['id']
        assert (await row(database, retired))['state'] == 'queued'

    registry_database(scenario)


def test_07_during_restore_recovery_a_held_kind_keeps_its_place_at_its_lanes_head(registry_database):
    """Rule 2's restore recovery, test 7: a concept's rescore, a kind recovery holds back, is its lane's first job.
    While recovery is pending a later job of its lane (a bulk edit) does not start, though another dataset's does;
    recovery over, the rescore starts first, the bulk edit after it."""

    async def scenario(database):
        head = await queue(database, RESCORE)
        later = await queue(database, BULK)
        elsewhere = await queue(database, BULK, 2)
        await start_restore_recovery(database)
        assert (await take(database))['id'] == elsewhere['id']
        assert await take(database) is None
        assert await started(database, [head, later]) == set()
        await end_restore_recovery(database)
        taken = await take(database)
        assert taken['id'] == head['id']
        assert await take(database) is None
        await finish(database, taken)
        assert (await take(database))['id'] == later['id']

    registry_database(scenario)


def test_08_a_first_job_for_another_placement_holds_its_lane_against_this_claimer(registry_database):
    """Rule 3, test 8: a lane's first job is a map re-fit queued for compute. The server's runner (server work only)
    takes no job of that lane, but another dataset's; a compute claimer takes the re-fit; the lane's next job starts
    only once the re-fit has finished."""

    async def scenario(database):
        await compute_worker(database)  # a live compute worker: the re-fit can be started, so it holds (rule 2)
        refit = await queue(database, REFIT)
        following = await queue(database, PLACE)
        elsewhere = await queue(database, BULK, 2)
        assert (await take(database))['id'] == elsewhere['id']
        assert await take(database) is None
        fit = await take(database, 'compute-worker', placements=['compute'], kinds=[REFIT])
        assert fit['id'] == refit['id']
        assert await take(database) is None
        await finish(database, fit)
        assert (await take(database))['id'] == following['id']

    registry_database(scenario)


@pytest.mark.parametrize('earlier', ['swept_by_the_claim', 'held_by_another_claim'])
def test_09_pin_a_datasets_deletion_starts_though_earlier_jobs_of_its_lane_are_queued(registry_database, earlier):
    """Rule 2, test 9 (a pin): a dataset being deleted: its deletion starts although an earlier never-started job of its
    lane is queued, whether the claim's own sweep ends that job first or another claim holds its row (so it is still
    queued when the deletion starts)."""

    async def scenario(database):
        first = await queue(database, BULK)
        async with AsyncExitStack() as stack:
            if earlier == 'held_by_another_claim':
                await stack.enter_async_context(holding(database, first))
            deletion = await dataset_deletion.submit(database.pool, 1, None)
            taken = await take(database)
            assert taken is not None and str(taken['id']) == deletion['job_id']
            assert (taken['kind'], taken['lane']) == (dataset_deletion.KIND, first['lane'])
            if earlier == 'held_by_another_claim':
                assert (await row(database, first))['state'] == 'queued'

    registry_database(scenario)


@pytest.mark.parametrize('made_earlier', ['not_ready_yet', 'ready_after_the_other'])
def test_10_pin_the_order_is_available_at_first(registry_database, made_earlier):
    """Rule 1, test 10 (a pin): a job made earlier but ready later (not ready yet; or ready, but after the other) does
    not hold a job of its lane made after it and ready before it."""

    async def scenario(database):
        earlier = await queue(database, BULK)
        later = await queue(database, RESCORE)
        if made_earlier == 'not_ready_yet':
            await database.execute(
                "UPDATE jobs SET available_at = clock_timestamp() + interval '1 hour' WHERE id = $1",
                earlier['id'],
            )
        else:
            await database.execute(
                "UPDATE jobs SET available_at = clock_timestamp() - interval '2 seconds' WHERE id = $1",
                later['id'],
            )
            await database.execute(
                "UPDATE jobs SET available_at = clock_timestamp() - interval '1 second' WHERE id = $1",
                earlier['id'],
            )
        made, then = await row(database, earlier), await row(database, later)
        assert made['created_at'] < then['created_at'] and made['available_at'] > then['available_at']
        taken = await take(database)
        assert taken['id'] == later['id']
        if made_earlier == 'ready_after_the_other':
            await finish(database, taken)
            assert (await take(database))['id'] == earlier['id']

    registry_database(scenario)


def test_13_a_first_job_queued_where_no_worker_runs_its_kind_holds_nothing(registry_database):
    """Rule 2 ("a kind at its placement"), test 13 (a pin): a lane's first job is statistics queued for compute, where
    no worker of this release has a handler for it (statistics is runnable at 'server' only, and stays so: that is the
    point); it holds nothing, and the lane's next job starts."""

    async def scenario(database):
        await compute_worker(database)  # compute work can start: only the kind's placement leaves it holding nothing
        misplaced = await queue(database, STATISTICS, placement='compute')
        following = await queue(database, PLACE)
        assert (await take(database))['id'] == following['id']
        assert (await row(database, misplaced))['state'] == 'queued'

    registry_database(scenario)


def _is_compute(value):
    return isinstance(value, ast.Constant) and value.value == 'compute'


def _compute(keyword):
    """A `placement` keyword that is the constant 'compute', or a conditional expression with that constant in either
    branch (an on-server re-fit's placement, contract g25 rule 8: 'server' if on the server, else 'compute')."""
    if keyword.arg != 'placement':
        return False
    value = keyword.value
    if isinstance(value, ast.IfExp):
        return _is_compute(value.body) or _is_compute(value.orelse)
    return _is_compute(value)


class _RunnerHandlers(Exception):
    """Raised by the stand-in runner once it has the handlers the job service gives it."""


def test_13_pin_every_kind_queued_for_compute_today_is_one_the_server_runner_runs(monkeypatch):
    """Rule 2, test 13's pin, the server's side: the only code that queues work for compute (a `placement='compute'`
    in a call) is the map re-fit's and the image metrics run's (contract g14b, rule 2.2 and 17.17: a run places its
    offers for compute), and the server's runner has a handler for both kinds (the handlers the job service starts
    its runner with)."""
    backend = Path(job_queue.__file__).parent
    queuing = set()
    for path in sorted(backend.rglob('*.py')):
        where = path.relative_to(backend)
        if where.parts[0] == 'tests':
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and any(_compute(keyword) for keyword in node.keywords):
                queuing.add(where.as_posix())
    assert queuing == {Path(map_refit.__file__).name, 'image_metrics.py'}

    given = {}

    @asynccontextmanager
    async def local_runner(*args, **options):
        given['handlers'] = dict(options['handlers'] if 'handlers' in options else args[1])
        raise _RunnerHandlers
        yield  # an async context manager's shape; never reached

    async def start():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, 'add_signal_handler', lambda *args: None)
        monkeypatch.setattr(loop, 'remove_signal_handler', lambda *args: None)
        with pytest.raises(_RunnerHandlers):
            await job_service.run_service('unused')

    monkeypatch.delenv('JOB_RUNNER_PLACEMENTS', raising=False)
    monkeypatch.setattr(job_service, 'local_runner', local_runner)
    asyncio.run(start())
    assert {REFIT, 'image_metrics'} <= set(given['handlers'])


def test_13_pin_a_compute_worker_takes_a_map_refit_queued_for_compute(registry_database, monkeypatch):
    """Rule 2, test 13's pin, the compute side: a compute worker (over the worker API) takes a map re-fit queued for
    compute; its start being the server's, the worker hands it to the server."""

    async def scenario(database):
        headers = await remote.setup(database, monkeypatch)
        refit = await queue(database, REFIT)
        async with remote.client() as api:
            worker = remote.Worker(api, headers)
            await worker.register()
            assert (await worker.claim()).status_code == 204
        taken = await row(database, refit)
        assert taken['worker_id'] == worker.id and taken['started_at'] is not None
        assert (taken['state'], taken['placement']) == ('queued', 'server')

    registry_database(scenario)


def test_14_pin_jobs_of_a_lane_made_in_one_transaction_start_in_the_order_made(registry_database):
    """Section 4, test 14 (a pin): jobs of one lane made one after the other in one transaction (as due schedules and a
    patch import's index builds make them) do not tie: their created_at and available_at are the clock's, not the
    transaction's, and they start in the order they were made."""

    async def scenario(database):
        async with database.pool.acquire() as connection, connection.transaction():
            began = await connection.fetchval('SELECT now()')
            made = [await job_queue.enqueue_job(connection, kind, dataset_id=1) for kind in (BULK, RESCORE, BULK)]
        rows = [await row(database, job) for job in made]
        for column in ('created_at', 'available_at'):
            times = [item[column] for item in rows]
            assert began < times[0] < times[1] < times[2], column
        for job in made:
            taken = await take(database)
            assert taken['id'] == job['id']
            await finish(database, taken)
        assert await take(database) is None

    registry_database(scenario)


@pytest.mark.parametrize('data_set', sorted(DATA_SETS))
def test_15_on_data_sets_b_c_and_d_each_claim_takes_a_lanes_first_job(registry_database, data_set):
    """Rule 5, test 15 (the data sets and which job each claim returns; the plan and buffer bound are the builder's):
    on each of B, C and D successive claims take, in the queue's order, each lane's first job that can start, and then
    nothing (lane_order_spec_helpers.py has the data sets)."""

    async def scenario(database):
        expected = await DATA_SETS[data_set](database)
        for job_id in expected:
            taken = await take(database)
            assert taken is not None and taken['id'] == job_id
        assert await take(database) is None

    registry_database(scenario)
