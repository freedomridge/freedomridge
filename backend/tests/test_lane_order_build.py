"""A dataset lane's jobs start in the order they were queued (docs/architecture/JOBS.md, "Claiming"): the list of kinds
this release runs, the claim's plan and its second test under the lane lock, what the runner's slots record for the
Jobs panel and what it says, the index's migration, and the end of a map re-fit no compute worker starts."""

import asyncio
import inspect
import json
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from fridge import worker as sdk_worker

from backend import access, job_queue, job_service, map_refit
from backend.job_heartbeat import COMPUTE_LEFT_TO_WORKERS, worker_heartbeat
from backend.job_runner import StepResult
from backend.routers import jobs as jobs_router
from backend.routers import workers
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_job_runner import make_worker

registry_database = registry_helpers.registry_database
needs_postgres = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')
SERVER_KINDS = sorted(job_queue.RUNNABLE_KINDS['server'])
MIGRATION = Path(job_queue.__file__).parent / 'db/migrations/0048_lane_order_index.sql'
LANE_INDEX = 'idx_jobs_lane_unstarted'
# The candidate read's buffers (shared hit + read, the whole plan) on each data set: about twice what it took when
# measured on PostgreSQL 18 (B 168, C 64, D 139). Testing each waiting job instead took B 32,099, C 9,050, D 24,104.
BUFFER_BOUND = {'B': 310, 'C': 125, 'D': 265}
UNSTARTED_REASON = 'Skipped: No compute worker started the re-fit within 12 hours; the current map is unchanged'


# --- The kinds this release runs -------------------------------------------------------------------------------------


def test_the_runnable_server_kinds_are_the_runners_handlers(monkeypatch):
    """job_service.run_service's handlers are RUNNABLE_KINDS['server'] (it refuses to start otherwise)."""
    captured: dict = {}

    class Stop(Exception):
        pass

    class Runner:
        def __init__(self, dsn, handlers, **options):
            captured['handlers'] = handlers

        async def __aenter__(self):
            raise Stop()

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(job_service, 'local_runner', Runner)
    with pytest.raises(Stop):
        asyncio.run(job_service.run_service('postgres://unused'))
    assert set(captured['handlers']) == job_queue.RUNNABLE_KINDS['server']


def test_the_runnable_compute_kinds_are_what_compute_workers_take_and_the_server_runs_them_too():
    assert set(job_queue.RUNNABLE_KINDS) == {'server', 'compute'}
    assert set(workers.REMOTE_KINDS) == set(workers.COMPUTE_KINDS) == job_queue.RUNNABLE_KINDS['compute']
    assert job_queue.RUNNABLE_KINDS['compute'] <= job_queue.RUNNABLE_KINDS['server']


def test_the_restore_recovery_kinds_are_the_claims_own_list():
    source = re.sub(r'\s+', '', inspect.getsource(job_queue.claim_job))
    assert 'kindNOTIN(' + ','.join(f"'{kind}'" for kind in job_queue.RESTORE_RECOVERY_KINDS) + ')' in source


def test_runnable_kinds_are_the_one_list_at_each_placement_read_when_asked(monkeypatch):
    listed = job_queue.runnable_kinds()
    assert {'server:statistics', 'server:map_refit', 'compute:map_refit'} <= set(listed)
    assert 'compute:statistics' not in listed  # a kind queued for compute, where no worker of this release runs it
    assert len(listed) == sum(len(kinds) for kinds in job_queue.RUNNABLE_KINDS.values())
    # A test's made-up kind is one this release runs only once its setup lists it.
    monkeypatch.setitem(job_queue.RUNNABLE_KINDS, 'server', job_queue.RUNNABLE_KINDS['server'] | {'example'})
    assert set(job_queue.runnable_kinds()) - set(listed) == {'server:example'}


# --- What a waiting job says ----------------------------------------------------------------------------------------


def _queued(**fields) -> dict:
    return {
        'state': 'queued',
        'started_at': None,
        'kind': 'bulk_mutation',
        'placement': 'server',
        'resources': {},
        'error': None,
        **fields,
    }


def test_waiting_for_names_each_new_wait_after_todays_two(monkeypatch):
    monkeypatch.setenv('DEMO_MODE', 'true')  # a guest is a private guest on a public deployment
    admin, guest = {'id': 1, 'role': 'admin'}, {'id': 2, 'role': 'guest'}
    reason, named = jobs_router.waiting_for, jobs_router.waiting_for_kind
    earlier = 'for an earlier job on this dataset to start'
    assert reason(_queued(held_by='map_refit'), admin) == reason(_queued(held_by='map_refit'), guest) == earlier
    assert named(_queued(held_by='map_refit'), admin) == 'map_refit'  # the page names it as it names jobs
    assert named(_queued(held_by='map_refit'), guest) is None  # a private guest sees no other job
    assert reason(_queued(kind='retired_kind', held_by='map_refit'), admin) == jobs_router._CANNOT_RUN
    assert named(_queued(kind='retired_kind', held_by='map_refit'), admin) is None  # another reason names no kind
    assert reason(_queued(kind='statistics', placement='compute'), admin) == jobs_router._CANNOT_RUN
    assert reason(_queued(kind='statistics', recovering=True, held_by='x'), admin) == jobs_router._RECOVERY
    assert reason(_queued(recovering=True), admin) is None  # not a kind recovery holds back
    build = _queued(kind='ann_index_build', resources={'exclusive': 'index_build'}, held_by='x')
    assert reason({**build, 'index_builds_claimed': True}, admin) == jobs_router._WAITING_FOR['index_build']
    assert named({**build, 'index_builds_claimed': True}, admin) is None
    assert reason({**build, 'index_builds_claimed': False}, admin) == earlier
    assert named({**build, 'index_builds_claimed': False}, admin) == 'x'
    refit = _queued(
        kind='map_refit',
        placement='compute',
        ready=True,
        lane_owned=False,
        compute_left=True,
        compute_reachable=True,
    )
    assert reason(refit, admin) == reason(refit, guest) == 'for a compute worker'
    # No compute worker live and on-demand workers off: the wording says nothing will come, and when it ends.
    alone = {**refit, 'compute_reachable': False}
    assert reason(alone, admin) == reason(alone, guest) == jobs_router._NO_COMPUTE_WORKER
    assert f'within {map_refit.UNCLAIMED_FIT_HOURS} hours' in jobs_router._NO_COMPUTE_WORKER
    assert reason({**refit, 'compute_left': False}, admin) is None  # the runner takes compute work itself
    assert reason({**refit, 'compute_left': None}, admin) is None  # unknown: no live slot
    assert reason({**refit, 'lane_owned': True}, admin) is None  # behind its lane's running job
    assert reason({**refit, 'ready': False}, admin) is None
    assert named(refit, admin) is None
    assert reason({**refit, 'held_by': 'statistics'}, admin) == earlier
    assert named({**refit, 'held_by': 'statistics'}, admin) == 'statistics'
    # Ahead of it a job queued for compute holds its place only while something can start it.
    behind = _queued(held_by='map_refit', held_by_unless_compute=None)
    assert reason({**behind, 'compute_can_start': True}, admin) == earlier
    assert reason({**behind, 'compute_can_start': False}, admin) is None
    assert named({**behind, 'compute_can_start': False, 'held_by_unless_compute': 'statistics'}, admin) == 'statistics'
    owned = {**refit, 'exclusive_waiting': True, 'resources': {'exclusive': 'map_fit'}, 'held_by': 'x'}
    assert reason(owned, admin) == jobs_router._WAITING_FOR['map_fit']  # today's reasons come first
    assert named(owned, admin) is None
    held = _queued(held_by='x', error={'code': 'fields_held', 'message': 'Waiting for the bulk job'})
    assert reason(held, admin) == 'for the bulk job'
    assert reason({**refit, 'started_at': 'then'}, admin) is None
    assert reason({**refit, 'state': 'running'}, admin) is None


# --- Helpers for the claim ------------------------------------------------------------------------------------------


class _Captured(Exception):
    """Ends a claim right after its candidate read, so that nothing it read changes."""


class _Recording:
    """A pool for claim_job that records its candidate read (SQL, arguments, rows) and runs `after()` right after it,
    inside the claim's transaction."""

    def __init__(self, pool, after=None):
        self.pool, self.after = pool, after
        self.reads: list = []

    @asynccontextmanager
    async def acquire(self, timeout=None):
        async with self.pool.acquire(timeout=timeout) as connection:
            yield _RecordingConnection(connection, self)


class _RecordingConnection:
    def __init__(self, connection, recording):
        self._connection, self._recording = connection, recording

    def __getattr__(self, name):
        return getattr(self._connection, name)

    async def fetch(self, query, *args, **kwargs):
        rows = await self._connection.fetch(query, *args, **kwargs)
        if query.lstrip().startswith('WITH RECURSIVE owners AS MATERIALIZED'):
            self._recording.reads.append((query, args, rows))
            if self._recording.after is not None:
                await self._recording.after()
        return rows


async def candidate_read(database, **options):
    """claim_job's candidate read (SQL, arguments, rows) as a slot of the runner makes it, with nothing claimed."""

    async def stop():
        raise _Captured()

    recording = _Recording(database.pool, after=stop)
    pool: Any = recording
    with pytest.raises(_Captured):
        await job_queue.claim_job(
            pool,
            'plan',
            **{'placements': ('server', 'compute'), 'kinds': SERVER_KINDS, **options},
        )
    ((query, args, rows),) = recording.reads
    return query, args, rows


async def explain(database, query, args) -> dict:
    """EXPLAIN (ANALYZE, BUFFERS) of `query`, in a transaction rolled back (its row locks go with it)."""
    async with database.pool.acquire() as connection:
        transaction = connection.transaction()
        await transaction.start()
        try:
            document = await connection.fetchval('EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) ' + query, *args)
        finally:
            await transaction.rollback()
    return (json.loads(document) if isinstance(document, str) else document)[0]


def nodes(plan: dict):
    yield plan
    for child in plan.get('Plans', []):
        yield from nodes(child)


def buffers(plan: dict) -> int:
    return plan['Shared Hit Blocks'] + plan['Shared Read Blocks']


# --- The data sets of the claim's plan ------------------------------------------------------------------------------


async def ready_backlog(database, lanes=4, per_lane=1000):
    """B: ready jobs that never started, `per_lane` in each of `lanes` lanes (datasets 1 and 2, user and maintenance,
    interleaved), no owner."""
    await database.execute(
        """INSERT INTO dataset_job_lanes(dataset_id,lane)
           SELECT d,l FROM unnest(ARRAY[1,2]) d, unnest(ARRAY['user','maintenance']) l ON CONFLICT DO NOTHING""",
    )
    async with registry_helpers.bulk_setup(database) as connection:
        await connection.execute(
            f"""INSERT INTO jobs(id,kind,dataset_id,lane,available_at,created_at)
                SELECT md5('backlog-'||n::text)::uuid,
                       CASE WHEN (n/2)%2=0 THEN 'bulk_mutation' ELSE 'statistics' END,1+(n%2),
                       CASE WHEN (n/2)%2=0 THEN 'user' ELSE 'maintenance' END,
                       clock_timestamp()-interval '1 hour'+n*interval '1 millisecond',
                       clock_timestamp()-interval '1 hour'+n*interval '1 millisecond'
                FROM generate_series(0,{lanes * per_lane - 1}) AS n;
                ANALYZE jobs; ANALYZE job_controls""",
        )


async def behind_exclusive_waiters(database):
    """C: dataset 2 runs an index build; dataset 1's user lane holds 64 builds waiting for it (an 8x8 patch import's),
    then 1,000 user jobs."""
    owner = await job_queue.enqueue_job(
        database.pool,
        'ann_index_build',
        dataset_id=2,
        resources={'exclusive': 'index_build'},
    )
    claimed = await job_queue.claim_job(database.pool, 'builder', kinds=['ann_index_build'])
    assert claimed is not None and claimed['id'] == owner['id']
    await database.execute("INSERT INTO dataset_job_lanes VALUES (1,'user') ON CONFLICT DO NOTHING")
    async with registry_helpers.bulk_setup(database) as connection:
        await connection.execute(
            """INSERT INTO jobs(id,kind,dataset_id,lane,resources,available_at,created_at)
               SELECT md5('build-'||n::text)::uuid,'ann_index_build',1,'user','{"exclusive":"index_build"}',
                      clock_timestamp()-interval '1 hour'+n*interval '1 millisecond',
                      clock_timestamp()-interval '1 hour'+n*interval '1 millisecond'
               FROM generate_series(0,63) AS n;
               INSERT INTO jobs(id,kind,dataset_id,lane,available_at,created_at)
               SELECT md5('user-'||n::text)::uuid,'bulk_mutation',1,'user',
                      clock_timestamp()-interval '50 minutes'+n*interval '1 millisecond',
                      clock_timestamp()-interval '50 minutes'+n*interval '1 millisecond'
               FROM generate_series(0,999) AS n;
               ANALYZE jobs; ANALYZE job_controls""",
        )


async def other_lane_in_front(database):
    """D: dataset 1's maintenance lane holds 2,000 ready jobs that never started, queued first, then its user lane
    1,000."""
    await database.execute("INSERT INTO dataset_job_lanes VALUES (1,'user'),(1,'maintenance') ON CONFLICT DO NOTHING")
    async with registry_helpers.bulk_setup(database) as connection:
        await connection.execute(
            """INSERT INTO jobs(id,kind,dataset_id,lane,available_at,created_at)
               SELECT md5('m-'||n::text)::uuid,'statistics',1,'maintenance',
                      clock_timestamp()-interval '2 hours'+n*interval '1 millisecond',
                      clock_timestamp()-interval '2 hours'+n*interval '1 millisecond'
               FROM generate_series(0,1999) AS n;
               INSERT INTO jobs(id,kind,dataset_id,lane,available_at,created_at)
               SELECT md5('u-'||n::text)::uuid,'bulk_mutation',1,'user',
                      clock_timestamp()-interval '1 hour'+n*interval '1 millisecond',
                      clock_timestamp()-interval '1 hour'+n*interval '1 millisecond'
               FROM generate_series(0,999) AS n;
               ANALYZE jobs; ANALYZE job_controls""",
        )


# Each data set: how it is made, how many candidates the read returns (B: each lane's head; C: the first user job
# behind the 64 builds, which hold nothing and wait for the other build; D: each lane's head), and the indexes its
# search for a lane's head may read. On C dataset 1 has one lane, so the dataset's partial index of queued jobs visits
# the very rows the lane's does, and the planner may take either.
DATA_SETS = {
    'B': (ready_backlog, 4, {LANE_INDEX}),
    'C': (behind_exclusive_waiters, 1, {LANE_INDEX, 'idx_jobs_queued_dataset'}),
    'D': (other_lane_in_front, 2, {LANE_INDEX}),
}


@needs_postgres
@pytest.mark.parametrize('name', sorted(DATA_SETS))
def test_the_reads_walk_of_each_lane_goes_through_the_lane_index_within_its_buffers(registry_database, name):
    """The candidate read finds each lane's head through idx_jobs_lane_unstarted, and the whole read stays under
    BUFFER_BOUND: it reads a lane up to its head and never tests the held jobs behind it one by one."""

    async def scenario(database):
        build, heads, indexes = DATA_SETS[name]
        await build(database)
        query, args, rows = await candidate_read(database)
        assert len(rows) == heads
        plan = (await explain(database, query, args))['Plan']
        earlier = [node for node in nodes(plan) if node.get('Alias') == 'earlier']
        assert earlier, 'the read walks no lane'
        for node in earlier:
            read = {inner.get('Index Name') for inner in nodes(node)} & indexes
            assert read, (node['Node Type'], node.get('Index Name'))
            print(f'[{name}] a lane is walked through {sorted(read)}')
        print(f'[{name}] candidate read: {len(rows)} rows, {buffers(plan)} buffers')
        assert buffers(plan) < BUFFER_BOUND[name]

    registry_database(scenario)


# --- What a claim takes ---------------------------------------------------------------------------------------------


@needs_postgres
def test_a_held_jobs_status_names_the_earlier_kind_beside_its_reason_in_each_answer(registry_database, monkeypatch):
    """waiting_for_kind is in the single job's answer and in both lists, set only when the job waits for an earlier job
    of its lane, and left out of the answer otherwise."""

    async def scenario(database):
        for module in (jobs_router, access):
            monkeypatch.setattr(module, 'db', database)
        admin = {'id': 1, 'role': 'admin'}
        first = await job_queue.enqueue_job(database.pool, 'statistics', dataset_id=1, lane='maintenance')
        second = await job_queue.enqueue_job(database.pool, 'bulk_mutation', dataset_id=1, lane='maintenance')
        held = await jobs_router.get_job(second['id'], admin)
        assert (held.waiting_for, held.waiting_for_kind) == (
            'for an earlier job on this dataset to start',
            'statistics',
        )
        head = await jobs_router.get_job(first['id'], admin)
        assert head.waiting_for is None and 'waiting_for_kind' not in head.model_dump(exclude_unset=True)
        page = await jobs_router.list_dataset_jobs(1, limit=50, cursor=None, user=admin)
        assert {item.id: item.waiting_for_kind for item in page.items} == {
            first['id']: None,
            second['id']: 'statistics',
        }
        active = (await jobs_router.list_active_dataset_jobs(1, 25, None, admin)).waiting
        assert [(item.id, item.waiting_for_kind) for item in active] == [
            (first['id'], None),
            (second['id'], 'statistics'),
        ]
        assert 'waiting_for_kind' not in active[0].model_dump(exclude_unset=True)

    registry_database(scenario)


@needs_postgres
def test_a_job_of_a_kind_the_list_lacks_holds_nothing_and_is_still_started_by_a_claimer_that_takes_it(
    registry_database,
):
    """Nothing earlier holds it back either: a claimer that takes its kind starts it, the jobs ahead of a lane's head
    and those of a lane with no head being candidates, and the lane's next job then waits for it as for any owner."""

    async def scenario(database):
        first = await job_queue.enqueue_job(database.pool, 'example', dataset_id=1)
        await job_queue.enqueue_job(database.pool, 'example', dataset_id=1)
        later = await job_queue.enqueue_job(database.pool, 'bulk_mutation', dataset_id=1)
        query, args, rows = await candidate_read(database, kinds=['example', 'bulk_mutation'])
        assert len(rows) == 3  # none holds the others back: unlisted, the two hold nothing
        taken = await job_queue.claim_job(database.pool, 'slot', kinds=['example'])
        assert taken is not None and taken['id'] == first['id']
        assert await job_queue.claim_job(database.pool, 'slot', kinds=['bulk_mutation']) is None  # the lane is owned
        assert await database.fetchval('SELECT started_at FROM jobs WHERE id=$1', later['id']) is None

    registry_database(scenario)


@needs_postgres
def test_a_job_whose_lane_row_is_missing_is_failed_by_the_next_claim(registry_database):
    """As before the lane order: the first claim that reaches it fails it MissingLane, so it never sits queued for good;
    and the dataset's other lane is not held up by it."""

    async def scenario(database):
        lost = await job_queue.enqueue_job(database.pool, 'bulk_mutation', dataset_id=1)
        await database.execute("DELETE FROM dataset_job_lanes WHERE dataset_id=1 AND lane='user'")
        upkeep = await job_queue.enqueue_job(database.pool, 'statistics', dataset_id=1, lane='maintenance')
        claimed = await job_queue.claim_job(database.pool, 'slot', kinds=SERVER_KINDS)
        assert claimed is not None and claimed['id'] == upkeep['id']
        row = await database.fetchrow('SELECT state, error FROM jobs WHERE id=$1', lost['id'])
        assert (row['state'], row['error']['type']) == ('failed', 'MissingLane')

    registry_database(scenario)


@needs_postgres
def test_jobs_of_a_kind_the_list_lacks_are_asked_for_only_by_a_claimer_that_takes_one_and_never_when_held(
    registry_database,
):
    """The per-job clause is in the read only for a claimer that takes a kind the list lacks (or names no kinds): never
    for the runner's or a compute worker's kinds. And it never offers such a job while an earlier one holds it back."""

    async def scenario(database):
        held = await job_queue.enqueue_job(database.pool, 'bulk_mutation', dataset_id=1)
        made_up = await job_queue.enqueue_job(database.pool, 'example', dataset_id=1)
        clause = "jobs.placement||':'||jobs.kind<>ALL($7::text[])"
        for placements, kinds in ((('server', 'compute'), SERVER_KINDS), (('compute',), [map_refit.KIND])):
            query, args, rows = await candidate_read(database, placements=placements, kinds=kinds)
            assert clause not in query, (placements, kinds)
        for asked in (['example'], None):
            query, args, rows = await candidate_read(database, kinds=asked)
            assert clause in query
        query, args, rows = await candidate_read(database, kinds=['example'])
        assert rows == []  # `held` is ahead of it and holds its place
        await job_queue.cancel_job(database.pool, held['id'])
        query, args, rows = await candidate_read(database, kinds=['example'])
        assert [row['id'] for row in rows] == [made_up['id']]

    registry_database(scenario)


@needs_postgres
def test_a_head_the_claimer_cannot_take_still_holds_its_lane(registry_database):
    """A re-fit queued for compute heads its maintenance lane: the server-only runner takes no later job of that lane,
    and a compute worker takes the re-fit."""

    async def scenario(database):
        await _compute_worker(database)  # something can start it, so it holds its place
        refit = await _refit(database)
        later = await job_queue.enqueue_job(database.pool, 'map_place', dataset_id=1, lane='maintenance')
        query, args, rows = await candidate_read(database, placements=('server',))
        assert later['id'] not in [row['id'] for row in rows]
        taken = await job_queue.claim_job(database.pool, 'worker', placements=('compute',), kinds=[map_refit.KIND])
        assert taken is not None and taken['id'] == refit['id']

    registry_database(scenario)


async def _compute_worker(database, worker_id='compute-1', seconds_ago=0):
    """A compute worker's row, last heard from `seconds_ago`."""
    await database.execute(
        """INSERT INTO workers (id, placement, name, capabilities, heartbeat_at)
           VALUES ($1, 'compute', 'w', '{"kinds": ["map_refit"]}', clock_timestamp() - $2 * interval '1 second')""",
        worker_id,
        seconds_ago,
    )


COMPUTE_CASES: dict[str, tuple[list[tuple[str, ...]], int | None, bool, bool]] = {
    # case: (the runner slots' placements, compute worker seconds since heard from or None, launcher on, holds)
    'a slot takes compute': ([('server', 'compute')], None, False, True),
    'a live compute worker': ([('server',)], 0, False, True),
    # Idle, a worker may be heard from 45 seconds apart (a claim's wait and a pause), more with a slow answer.
    'a worker heard from just inside the window': (
        [('server',)],
        job_queue.COMPUTE_WORKER_LIVE_SECONDS - 10,
        False,
        True,
    ),
    'the launcher on': ([('server',)], None, True, True),
    'nothing': ([('server',)], None, False, False),
    'a worker not heard from for the window': ([('server',)], job_queue.COMPUTE_WORKER_LIVE_SECONDS + 5, False, False),
    'no live slot at all': ([], None, False, False),
}


@needs_postgres
@pytest.mark.parametrize('case', list(COMPUTE_CASES))
def test_a_job_queued_for_compute_holds_its_place_only_while_something_can_start_it(registry_database, case):
    """With nothing that can start it, it is no head: the lane's later job starts and it stays queued. The signal is
    the same for the server's runner and for a compute worker."""

    async def scenario(database):
        slots, worker_age, launcher, holds = COMPUTE_CASES[case]
        for number, placements in enumerate(slots):
            await worker_heartbeat(database.pool, f'slot-{number}', SERVER_KINDS, placements=placements)
        if worker_age is not None:
            await _compute_worker(database, seconds_ago=worker_age)
        if launcher:
            await database.execute('UPDATE compute_launcher SET enabled = TRUE')
        refit = await _refit(database)
        later = await job_queue.enqueue_job(database.pool, 'map_place', dataset_id=1, lane='maintenance')
        query, args, rows = await candidate_read(database, placements=('server',))
        assert ([row['id'] for row in rows] == []) is holds, [row['kind'] for row in rows]
        if not holds:
            started = await job_queue.claim_job(database.pool, 'slot', kinds=SERVER_KINDS)
            assert started is not None and started['id'] == later['id']
            state = await database.fetchval('SELECT state FROM jobs WHERE id=$1', refit['id'])
            assert state == 'queued'

    registry_database(scenario)


@needs_postgres
def test_a_job_queued_for_compute_holds_from_when_something_can_start_it_and_the_lock_sees_it(registry_database):
    """A worker that comes after the read: under the lane's lock the claim sees the re-fit hold and takes nothing of its
    lane; from then a job of the lane queued later waits for it, and the compute worker takes it."""

    async def scenario(database):
        await worker_heartbeat(database.pool, 'slot-0', SERVER_KINDS, placements=('server',))
        refit = await _refit(database)
        later = await job_queue.enqueue_job(database.pool, 'map_place', dataset_id=1, lane='maintenance')

        async def worker_comes():
            await _compute_worker(database)

        recording = _Recording(database.pool, after=worker_comes)
        pool: Any = recording
        assert await job_queue.claim_job(pool, 'slot', kinds=SERVER_KINDS) is None
        ((_, _, rows),) = recording.reads
        assert [row['id'] for row in rows] == [later['id']]  # nothing could start the re-fit when it read
        newer = await job_queue.enqueue_job(database.pool, 'statistics', dataset_id=1, lane='maintenance')
        assert await job_queue.claim_job(database.pool, 'slot', kinds=SERVER_KINDS) is None
        taken = await job_queue.claim_job(database.pool, 'worker', placements=('compute',), kinds=[map_refit.KIND])
        assert taken is not None and taken['id'] == refit['id']
        assert newer['id'] != taken['id']

    registry_database(scenario)


def test_a_compute_worker_is_live_for_twice_the_longer_of_its_two_cadences():
    """Idle: a claim waits CLAIM_WAIT_SECONDS at most, and after an error or a job given back the worker pauses
    RETRY_SECONDS before the next. Busy: its job's heartbeat. Each moves its heartbeat_at."""
    idle = workers.CLAIM_WAIT_SECONDS + sdk_worker.RETRY_SECONDS
    assert sdk_worker.CLAIM_WAIT_SECONDS == workers.CLAIM_WAIT_SECONDS
    assert job_queue.COMPUTE_WORKER_LIVE_SECONDS >= 2 * max(idle, workers.JOB_HEARTBEAT_SECONDS) == 90


@needs_postgres
def test_a_compute_workers_claim_makes_it_live_before_the_read_so_its_first_claim_gets_the_job(
    registry_database,
    monkeypatch,
):
    """Server slots that leave compute out, no live compute worker, the launcher off, a queued job for compute: it holds
    nothing and is no candidate, until a worker's claim, through the route, commits its own heartbeat first; it then
    gets the job. Its job's heartbeat keeps it live while it works."""
    from backend.tests import test_compute_worker_leases as leases

    async def scenario(database):
        headers = await leases.setup(database, monkeypatch)
        # The route test's made-up compute kind, listed so that its job holds its place as a re-fit does.
        monkeypatch.setitem(job_queue.RUNNABLE_KINDS, 'compute', job_queue.RUNNABLE_KINDS['compute'] | {leases.KIND})
        await worker_heartbeat(database.pool, 'slot-0', SERVER_KINDS, placements=('server',))
        async with leases.client() as api:
            # Registered for map re-fits too: only a worker that takes them counts as one that can start compute work
            # queued before it starts (contract g14b, 3.6); the route test's made-up kind stands for the re-fit here.
            worker = await leases.register(api, headers[13], kinds=(leases.KIND, 'map_refit'))
            stale = f"clock_timestamp() - interval '{job_queue.COMPUTE_WORKER_LIVE_SECONDS + 60} seconds'"
            await database.execute(f'UPDATE workers SET heartbeat_at = {stale} WHERE id = $1', worker)
            job = await leases.enqueue(database)
            assert await job_queue.claim_job(database.pool, 'x', placements=('compute',), kinds=[leases.KIND]) is None
            claimed = await api.post(f'/api/workers/{worker}/claim', json={}, headers=headers[13])
            assert claimed.status_code == 200, claimed.text
            assert claimed.json()['id'] == str(job['id'])
            await database.execute(f'UPDATE workers SET heartbeat_at = {stale} WHERE id = $1', worker)
            beat = await api.post(
                f'/api/workers/{worker}/jobs/{job["id"]}/heartbeat',
                json={'lease_token': claimed.json()['lease_token']},
                headers=headers[13],
            )
            assert beat.status_code == 200, beat.text
            live = f"heartbeat_at > clock_timestamp() - interval '{job_queue.COMPUTE_WORKER_LIVE_SECONDS} seconds'"
            assert await database.fetchval(f'SELECT {live} FROM workers WHERE id = $1', worker)

    registry_database(scenario)


@needs_postgres
def test_only_waiting_for_kind_is_left_out_when_empty_and_other_empty_fields_stay_in_each_answer(
    registry_database,
    monkeypatch,
):
    """The single job's answer, the page and the active list keep their other null fields (a queued job's finished_at
    and result, its waiting_for); only waiting_for_kind is left out when it names nothing."""

    async def scenario(database):
        for module in (jobs_router, access):
            monkeypatch.setattr(module, 'db', database)
        admin = {'id': 1, 'role': 'admin'}
        job = await job_queue.enqueue_job(database.pool, 'statistics', dataset_id=1, lane='maintenance')
        # As the routes write them: the job and the page leave unset fields out, the active list doesn't.
        answer = (await jobs_router.get_job(job['id'], admin)).model_dump(mode='json', exclude_unset=True)
        (item,) = (await jobs_router.list_dataset_jobs(1, limit=50, cursor=None, user=admin)).model_dump(
            mode='json',
            exclude_unset=True,
        )['items']
        (active,) = (await jobs_router.list_active_dataset_jobs(1, 25, None, admin)).model_dump(mode='json')['waiting']
        for shown in (answer, item):
            assert shown['finished_at'] is None and shown['result'] is None and shown['waiting_for'] is None
            assert 'waiting_for_kind' not in shown
        assert active['waiting_for'] is None and 'waiting_for_kind' not in active

    registry_database(scenario)


CLAIMERS = (['example', 'bulk_mutation'], None, ['bulk_mutation'])  # takes the kind; names no kinds; doesn't take it


@needs_postgres
def test_only_the_one_list_says_which_earlier_jobs_hold_their_place_whoever_asks(registry_database, monkeypatch):
    """An earlier job of a kind RUNNABLE_KINDS doesn't list holds nothing, whatever kinds the claimer takes or none it
    names; listed, it holds its place for every claimer, also while another claim holds its row."""

    async def scenario(database):
        first = await job_queue.enqueue_job(database.pool, 'example', dataset_id=1)
        second = await job_queue.enqueue_job(database.pool, 'bulk_mutation', dataset_id=1)
        other = await job_queue.enqueue_job(database.pool, 'bulk_mutation', dataset_id=2)
        async with database.pool.acquire() as holder, holder.transaction():
            await holder.execute('SELECT id FROM jobs WHERE id=$1 FOR UPDATE', first['id'])
            for kinds in CLAIMERS:
                query, args, rows = await candidate_read(database, kinds=kinds)
                assert [row['id'] for row in rows] == [second['id'], other['id']], kinds
            # `example` is this test's made-up kind: listed, it is one this release runs.
            monkeypatch.setitem(job_queue.RUNNABLE_KINDS, 'server', job_queue.RUNNABLE_KINDS['server'] | {'example'})
            for kinds in CLAIMERS:
                query, args, rows = await candidate_read(database, kinds=kinds)
                assert [row['id'] for row in rows] == [other['id']], kinds

    registry_database(scenario)


@needs_postgres
def test_an_earlier_job_whose_exclusive_resource_is_freed_while_a_claim_reads_holds_its_lane(registry_database):
    """Tested again with the lane locked: dataset 1's index build waits for dataset 2's (holding nothing), so the read
    passes the lane's next job; dataset 2's build finishes before the lane is locked, and the first build holds its lane
    again, so the claim takes nothing. The build then starts first."""

    async def scenario(database):
        resources = {'exclusive': 'index_build'}
        other = await job_queue.enqueue_job(database.pool, 'ann_index_build', dataset_id=2, resources=resources)
        running = await job_queue.claim_job(database.pool, 'builder', kinds=['ann_index_build'])
        assert running is not None and running['id'] == other['id']
        first = await job_queue.enqueue_job(database.pool, 'ann_index_build', dataset_id=1, resources=resources)
        second = await job_queue.enqueue_job(database.pool, 'bulk_mutation', dataset_id=1)

        async def finish_other():
            await job_queue.complete_job(database.pool, running['id'], running['lease_token'])

        recording = _Recording(database.pool, after=finish_other)
        pool: Any = recording
        assert await job_queue.claim_job(pool, 'slot', kinds=['bulk_mutation']) is None
        ((_, _, rows),) = recording.reads
        assert [row['id'] for row in rows] == [second['id']]
        started = await job_queue.claim_job(database.pool, 'slot', kinds=['ann_index_build', 'bulk_mutation'])
        assert started is not None and started['id'] == first['id']

    registry_database(scenario)


# --- What the runner's slots record ---------------------------------------------------------------------------------


@needs_postgres
def test_slots_record_their_placements_and_whether_compute_is_left_to_workers_is_read_from_the_live_ones(
    registry_database,
):
    async def scenario(database):
        async def left():
            return await database.fetchval(COMPUTE_LEFT_TO_WORKERS)

        async def capabilities(worker_id):
            return await database.fetchval('SELECT capabilities FROM workers WHERE id=$1', worker_id)

        assert await left() is None  # no live slot: unknown
        await worker_heartbeat(database.pool, 'slot-a', ['example'], placements=('server',))
        assert await capabilities('slot-a') == {'kinds': ['example'], 'placements': ['server']}
        await worker_heartbeat(database.pool, 'slot-a', ['example'])  # a lease thread's: it keeps them
        assert await capabilities('slot-a') == {'kinds': ['example'], 'placements': ['server']}
        assert await left() is True
        await worker_heartbeat(database.pool, 'slot-b', ['example'], placements=('server', 'compute'))
        assert await left() is False
        await database.execute(
            "UPDATE workers SET heartbeat_at=clock_timestamp()-interval '61 seconds' WHERE id='slot-b'",
        )
        assert await left() is True  # not heard from for a minute
        await worker_heartbeat(database.pool, 'slot-c', ['example'])  # records no placements
        assert await left() is None
        await database.execute("DELETE FROM workers WHERE id='slot-c'")
        await database.execute(
            "INSERT INTO workers (id, placement, name, capabilities) VALUES ('compute-1', 'compute', 'w', $1)",
            {'kinds': ['map_refit']},
        )
        assert await left() is True  # a compute worker's row is not a slot's

    registry_database(scenario)


@needs_postgres
def test_a_slot_records_its_placements_before_its_first_job(registry_database):
    """A slot's first job's lease thread writes the slot's row without placements; the slot wrote them first."""

    async def scenario(database):
        started, release = asyncio.Event(), asyncio.Event()

        async def handler(job):
            started.set()
            await release.wait()
            return StepResult(finished=True)

        await job_queue.enqueue_job(database.pool, 'example')
        worker = await make_worker(database, {'example': handler}, placements=('server',))
        running = asyncio.create_task(worker.run())
        try:
            await asyncio.wait_for(started.wait(), 10)
            recorded = await database.fetchval('SELECT capabilities FROM workers WHERE id=$1', worker.worker_id)
            assert recorded == {'kinds': ['example'], 'placements': ['server']}
        finally:
            release.set()
            worker.stop()
            await asyncio.wait_for(running, 10)

    registry_database(scenario)


# --- The migration --------------------------------------------------------------------------------------------------


@needs_postgres
def test_the_migration_makes_the_index_schema_sql_makes_and_runs_again(registry_database):
    async def scenario(database):
        definition = (
            "SELECT indexdef FROM pg_indexes WHERE schemaname=current_schema() AND indexname='idx_jobs_lane_unstarted'"
        )
        fresh = await database.fetchval(definition)
        assert fresh is not None and 'WHERE' in fresh
        await database.execute('DROP INDEX idx_jobs_lane_unstarted')
        for _ in range(2):  # run again, it changes nothing
            async with database.pool.acquire() as connection, connection.transaction():
                await connection.execute(MIGRATION.read_text())
        assert await database.fetchval(definition) == fresh
        assert await database.fetchval('SELECT count(*) FROM schema_migrations WHERE filename=$1', MIGRATION.name) == 1

    registry_database(scenario)


# --- The end of a re-fit no compute worker starts -------------------------------------------------------------------


async def _age(database, job, hours):
    await database.execute(
        """UPDATE jobs SET created_at=clock_timestamp()-$2*interval '1 hour',
               available_at=clock_timestamp()-$2*interval '1 hour', updated_at=clock_timestamp()-$2*interval '1 hour'
           WHERE id=$1""",
        job['id'],
        hours,
    )


async def _ended(database, job, hours_ago):
    """`job`, claimed, ends; it started 14 hours ago and ended `hours_ago`."""
    await job_queue.complete_job(database.pool, job['id'], job['lease_token'])
    await database.execute(
        """UPDATE jobs SET started_at=clock_timestamp()-interval '14 hours',
               finished_at=clock_timestamp()-$2*interval '1 hour' WHERE id=$1""",
        job['id'],
        hours_ago,
    )


async def _refit(database, dataset_id=1):
    return await job_queue.enqueue_job(
        database.pool,
        map_refit.KIND,
        dataset_id=dataset_id,
        args={'field': 'clip', 'schedule_id': None, 'window_end': None},
        placement='compute',
        lane='maintenance',
        resources=dict(map_refit.RESOURCES),
    )


EXPIRY_CASES: dict[str, tuple[int, list[tuple[str, ...]], bool]] = {
    # case: (hours the re-fit has been queued, the runner slots' placements, ended)
    'alone': (13, [('server',)], True),
    'inside the limit': (11, [('server',)], False),
    'on one machine': (13, [('server', 'compute')], False),
    'one slot of two takes compute': (13, [('server',), ('server', 'compute')], False),
    'no live slot': (13, [], False),
    'behind its lane owner until an hour ago': (13, [('server',)], False),
    'behind its lane owner still': (13, [('server',)], False),
    'behind another fit until an hour ago': (13, [('server',)], False),
    'behind another fit still': (13, [('server',)], False),
    'behind an earlier job cancelled an hour ago': (13, [('server',)], False),
    'a later job cancelled an hour ago': (13, [('server',)], True),
    'its own cancel asked': (13, [('server',)], False),
    # Nothing can start it, so it holds nothing: a later job of its lane runs past it, and its time counts; a job ahead
    # of it still holds it back.
    'nothing can start it: a later job ran until an hour ago': (13, [('server',)], True),
    'nothing can start it: a later job still runs': (13, [('server',)], True),
    'nothing can start it: a job queued before it ran until an hour ago': (13, [('server',)], False),
    'nothing can start it: a job queued before it, put back after it started, ran until an hour ago': (
        13,
        [('server',)],
        False,
    ),
    # Something can: its lane's owner held it back, whichever job that was.
    'a live compute worker: a later job ran until an hour ago': (13, [('server',)], False),
}
# The case's job of the re-fit's lane, run past the re-fit: (made, available_at, started, ended) in hours ago (the
# re-fit's own: 13); ended None: it still runs. A job put back after it started has a later available_at than that.
LANE_HISTORY: dict[str, tuple[int, int, int, int | None]] = {
    'nothing can start it: a later job ran until an hour ago': (3, 3, 2, 1),
    'nothing can start it: a later job still runs': (3, 3, 2, None),
    'nothing can start it: a job queued before it ran until an hour ago': (14, 14, 5, 1),
    'nothing can start it: a job queued before it, put back after it started, ran until an hour ago': (14, 3, 5, 1),
    'a live compute worker: a later job ran until an hour ago': (3, 3, 2, 1),
}


@needs_postgres
@pytest.mark.parametrize('case', list(EXPIRY_CASES))
def test_the_expiry_ends_a_refit_no_worker_started_only_after_12_hours_waiting_for_nothing_but_one(
    registry_database,
    case,
):
    """Only where compute work is left to compute workers, and counting only time spent waiting for nothing but a
    worker: since it was ready, and since the last job that held it back ended (with nothing that can start it, a job
    ahead of it; with something, its lane's owner, whichever job)."""

    async def scenario(database):
        hours, slots, ended = EXPIRY_CASES[case]
        for number, placements in enumerate(slots):
            await worker_heartbeat(database.pool, f'slot-{number}', SERVER_KINDS, placements=placements)
        owner = None
        if case.startswith('behind its lane owner'):
            await job_queue.enqueue_job(database.pool, 'statistics', dataset_id=1, lane='maintenance')
            owner = await job_queue.claim_job(database.pool, 'slot', kinds=['statistics'])
        elif case.startswith('behind another fit'):
            await _refit(database, dataset_id=2)
            # The worker that takes the other dataset's fit is live while it claims (so that fit is a head), then gone.
            await _compute_worker(database)
            owner = await job_queue.claim_job(database.pool, 'worker', placements=('compute',), kinds=[map_refit.KIND])
            await database.execute("DELETE FROM workers WHERE placement = 'compute'")
        elif case == 'behind an earlier job cancelled an hour ago':
            earlier = await job_queue.enqueue_job(database.pool, 'statistics', dataset_id=1, lane='maintenance')
            await _age(database, earlier, 14)
            await job_queue.cancel_job(database.pool, earlier['id'])
            await database.execute(
                "UPDATE jobs SET finished_at=clock_timestamp()-interval '1 hour' WHERE id=$1",
                earlier['id'],
            )
        refit = await _refit(database)
        await _age(database, refit, hours)
        if case.startswith('behind') and case.endswith('until an hour ago'):
            assert owner is not None
            await _ended(database, owner, 1)
        if case == 'behind its lane owner still':
            assert owner is not None
            # It owned the lane before the re-fit was ready (the re-fit's own times are set back 13 hours).
            await database.execute(
                "UPDATE jobs SET started_at=clock_timestamp()-interval '14 hours', "
                "created_at=clock_timestamp()-interval '14 hours' WHERE id=$1",
                owner['id'],
            )
        if case in LANE_HISTORY:
            made, available, started, ended_ago = LANE_HISTORY[case]
            await job_queue.enqueue_job(database.pool, 'statistics', dataset_id=1, lane='maintenance')
            run = await job_queue.claim_job(database.pool, 'slot', kinds=SERVER_KINDS)  # let past the re-fit
            assert run is not None and run['kind'] == 'statistics'
            if ended_ago is not None:
                await job_queue.complete_job(database.pool, run['id'], run['lease_token'])
            await database.execute(
                """UPDATE jobs SET created_at=clock_timestamp()-$2*interval '1 hour',
                       available_at=clock_timestamp()-$3*interval '1 hour',
                       started_at=clock_timestamp()-$4*interval '1 hour',
                       finished_at=clock_timestamp()-$5::int*interval '1 hour' WHERE id=$1""",
                run['id'],
                made,
                available,
                started,
                ended_ago,
            )
        if case.startswith('a live compute worker'):
            await _compute_worker(database)
        if case == 'a later job cancelled an hour ago':
            later = await job_queue.enqueue_job(database.pool, 'statistics', dataset_id=1, lane='maintenance')
            await job_queue.cancel_job(database.pool, later['id'])
            await database.execute(
                "UPDATE jobs SET finished_at=clock_timestamp()-interval '1 hour' WHERE id=$1",
                later['id'],
            )
        if case == 'its own cancel asked':
            await database.execute('UPDATE job_controls SET cancel_requested=TRUE WHERE job_id=$1', refit['id'])
        following = await job_queue.enqueue_job(database.pool, 'map_place', dataset_id=1, lane='maintenance')
        assert await map_refit.expire_unclaimed_fits(database.pool) == int(ended)
        state, message = await database.fetchrow('SELECT state, message FROM jobs WHERE id=$1', refit['id'])
        if ended:
            assert (state, message) == ('cancelled', UNSTARTED_REASON)
            if not case.endswith('still runs'):  # else the later job owns the lane
                claimed = await job_queue.claim_job(database.pool, 'slot', kinds=SERVER_KINDS)
                assert claimed is not None and claimed['id'] == following['id']
        else:
            assert state == 'queued' and message is None

    registry_database(scenario)
