"""The shared world of the lane-order spec tests (contract g22: a lane's jobs start in the order they were queued).

Written from the contract, not from the code. The tests: test_lane_order_spec.py (what a claim returns: tests 1 to 10
and 13 to 15), test_lane_order_spec_waiting.py (what a waiting job says it waits for: tests 11 and 17) and
test_lane_order_spec_expiry.py (a re-fit no compute worker starts: test 16). Test 12 is
test_job_lane_ownership.py::test_three_real_slots_never_interleave_same_lane_operations, its assertions unchanged.

The jobs are of kinds this release runs, queued at the placement and in the lane the release queues them with: a
bulk edit and a concept's rescore in the user lane, statistics and the placing of new samples on a map in the
maintenance lane, a field's index build (user lane, holding the one-build-at-a-time resource) and a map re-fit
(maintenance lane, queued for compute, holding the one-fit-at-a-time resource). Rule 2 makes a job of a kind no worker
of this release runs, at its placement, hold nothing (the one list of them: job_queue.RUNNABLE_KINDS, a mapping of
each placement to its kinds), so a made-up kind holds no lane: it is used only where that is the point (`RETIRED`,
kept out of the list). A test whose made-up kind must keep its place adds it to the list for itself (`runnable`).

Where the contract leaves the means to the build, these tests read it as follows (the join matches them):
- Rule 6's signal that compute work is left to separate workers: each of the runner's slots records its placements in
  its `workers` row (placement 'server'), in `capabilities` beside `kinds`, as `{"placements": [...]}`, a JSON list of
  'server' and 'compute' as JOB_RUNNER_PLACEMENTS names them (['server'] when compute work is left to separate
  workers, ['server', 'compute'] on one machine). Only rows heard from in the last 60 seconds count (`server_slots`).
- Rule 6's first reason: its text is exactly `EARLIER`, and the earlier job's kind is the status's `waiting_for_kind`
  (null for every other reason, and for a private guest).
- Rule 8's wait: worked out from the jobs' own times, the re-fit's `available_at` (ready since) and the end of the
  last job that held it back; time goes by in these tests by moving those times into the past (`age`).
- Rule 2's compute condition (DRAFT 9): a job queued for compute holds its place only while something can start it:
  a live server slot whose placements include compute, a live compute worker, or the on-demand launcher switched on.
  A compute worker is its `workers` row (placement 'compute', a power user's, its kinds the map re-fit), live when
  heard from just now and gone when heard from an hour ago (`compute_worker`: nothing in between, which is the
  build's window); the launcher is switched on as an administrator saves it (`launcher_on`), and is off by default.
"""

import copy
import json
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI

from backend import access, bulk_jobs, concept_jobs, index_jobs, job_queue, map_placement, map_refit, statistics
from backend import database as database_module
from backend.routers import compute_launcher as launcher_router
from backend.routers import jobs
from backend.routers.auth import get_current_user

BULK = bulk_jobs.KIND
RESCORE = concept_jobs.EXPLICIT_KIND  # a user's own operation, one of the kinds restore recovery holds back
STATISTICS = statistics.KIND
PLACE = map_placement.KIND
INDEX_BUILD = index_jobs.FIELD_KIND
REFIT = map_refit.KIND
RETIRED = 'g22_retired_kind'  # no worker of this release has a handler for it (left by a newer release, say)
_QUEUED_AS: dict[str, dict[str, Any]] = {
    BULK: {'lane': 'user'},
    RESCORE: {'lane': 'user'},
    STATISTICS: {'lane': 'maintenance'},
    PLACE: {'lane': 'maintenance'},
    INDEX_BUILD: {'lane': 'user', 'resources': {'exclusive': index_jobs.INDEX_BUILD}},
    REFIT: {
        'lane': 'maintenance',
        'placement': 'compute',
        'resources': dict(map_refit.RESOURCES),
        'args': {'field': 'clip', 'schedule_id': None, 'window_end': None},
    },
}
# A runner slot's placements (JOB_RUNNER_PLACEMENTS): compute work left to separate workers, or one machine.
SEPARATE_WORKERS = ('server',)
ONE_MACHINE = ('server', 'compute')
# What a slot of the server's runner records as its kinds (its handlers), beside its placements.
SERVER_KINDS = sorted([BULK, RESCORE, STATISTICS, PLACE, INDEX_BUILD, REFIT, index_jobs.ANN_KIND])
ADMIN = {'id': 1, 'role': 'admin'}
# A guest on a public deployment (DEMO_MODE): a private guest, who is shown no job's id or error.
GUEST = {'id': 20, 'role': 'guest'}
# Rule 6's first reason, word for word; the earlier job's kind is beside it, in `waiting_for_kind`.
EARLIER = 'for an earlier job on this dataset to start'
# Rule 6's compute reason, word for word (DRAFT 9): where a compute worker is live or the launcher is on; and where
# neither is (the live server slots all leaving compute out), with the hours of rule 8's limit.
FOR_A_COMPUTE_WORKER = 'for a compute worker'
NONE_CAN_START_IT = (
    'for a compute worker, but none is connected and on-demand workers are off; it is cancelled if none starts it '
    f'within {map_refit.UNCLAIMED_FIT_HOURS} hours'
)
# How long ago a compute worker that is gone was last heard from: far past any live window.
LONG_GONE_SECONDS = 3600
COMPUTE_OWNER = 40  # the user whose worker token a compute worker connects with


def runnable(monkeypatch, *kinds, placement='server'):
    """Adds made-up `kinds` to the kinds a worker of this release runs at `placement` (job_queue.RUNNABLE_KINDS), for
    one test: a never-started job of a kind outside that list holds no place in its lane (contract g22, rule 2), so a
    test whose made-up kind must keep its place adds it. Before the list exists every job keeps its place, and this
    does nothing."""
    listed = getattr(job_queue, 'RUNNABLE_KINDS', None)
    if listed is None:
        return
    sample: Any = next(iter(listed.values()), ())  # the type the list's kinds are kept in
    old = listed.get(placement, type(sample)())
    widened = type(old)([*old, *kinds])
    try:
        monkeypatch.setitem(listed, placement, widened)
    except TypeError:  # a mapping that cannot change in place
        monkeypatch.setattr(job_queue, 'RUNNABLE_KINDS', {**listed, placement: widened})


async def queue(database, kind, dataset_id=1, **overrides):
    """A job of `kind` on `dataset_id` queued now, as the release queues that kind (its lane, placement, resources,
    arguments) unless `overrides` say otherwise; never started."""
    queued = {'lane': 'user', **copy.deepcopy(_QUEUED_AS.get(kind, {})), **overrides}
    return await job_queue.enqueue_job(database.pool, kind, dataset_id=dataset_id, **queued)


async def take(database, worker='server-slot', **options):
    """One claim, by a slot of the server's runner (server work, every kind) unless `options` say otherwise: the
    claimed job, or None."""
    return await job_queue.claim_job(database.pool, worker, **options)


async def finish(database, job):
    """The claimed `job` succeeds."""
    done = await job_queue.complete_job(database.pool, job['id'], job['lease_token'])
    assert done['state'] == 'succeeded'
    return done


async def row(database, job):
    return await database.fetchrow('SELECT * FROM jobs WHERE id = $1', job['id'])


async def started(database, jobs_):
    """Which of `jobs_` have ever started."""
    rows = await database.fetch(
        'SELECT id FROM jobs WHERE id = ANY($1::uuid[]) AND started_at IS NOT NULL',
        [job['id'] for job in jobs_],
    )
    return {item['id'] for item in rows}


@asynccontextmanager
async def holding(database, *jobs_):
    """A second database connection holds these jobs' rows FOR UPDATE until the block ends, as another claim holding
    them as its candidates does."""
    async with database.pool.acquire() as holder, holder.transaction():
        locked = await holder.fetch(
            'SELECT id FROM jobs WHERE id = ANY($1::uuid[]) FOR UPDATE',
            [job['id'] for job in jobs_],
        )
        assert len(locked) == len(jobs_)
        yield


async def add_datasets(database, first, last):
    """Datasets `first` to `last` (the world has 1 and 2), open to every user at edit like those."""
    await database.execute(
        """INSERT INTO datasets (id, name, is_global, everyone_level)
           SELECT number, 'lanes-' || number, TRUE, 3 FROM generate_series($1::int, $2::int) AS number""",
        first,
        last,
    )


async def server_slots(database, placements, *, seconds_ago=0, count=3, prefix='runner'):
    """The `workers` rows of `count` slots of the server's runner that take `placements`, last heard from
    `seconds_ago` (rule 6's means, as the module docstring reads it)."""
    for slot in range(count):
        await database.execute(
            """INSERT INTO workers (id, placement, name, hostname, capabilities, started_at, heartbeat_at)
               VALUES ($1, 'server', $1, 'runner-host', $2, clock_timestamp() - $3::float8 * interval '1 second',
                       clock_timestamp() - $3::float8 * interval '1 second')""",
            f'runner-host:{prefix}:{slot}',
            {'kinds': SERVER_KINDS, 'placements': list(placements)},
            seconds_ago,
        )


async def slot_on_record(database, worker):
    """The `workers` row a slot of the server's runner writes before its first claim (ServerWorker.run): its own id,
    placement 'server', its kinds and the placements it was made with (rule 6's means). A test that calls run_once()
    by itself, which claims before any row is written, writes it first (contract g22, test 20)."""
    await database.execute(
        """INSERT INTO workers (id, placement, name, hostname, capabilities)
           VALUES ($1, 'server', $1, 'runner-host', $2)
           ON CONFLICT (id) DO UPDATE SET heartbeat_at = clock_timestamp(), capabilities = EXCLUDED.capabilities""",
        worker.worker_id,
        {'kinds': sorted(worker.handlers), 'placements': list(worker.placements)},
    )


async def compute_worker(database, *, seconds_ago=0, name='desk'):
    """A compute worker's `workers` row, as one registers (placement 'compute', its owner a power user, its kinds the
    map re-fit), last heard from `seconds_ago`: 0, live; LONG_GONE_SECONDS, gone. Its id."""
    await database.execute(
        "INSERT INTO users (id, username, role) VALUES ($1, 'compute-owner', 'power_user') ON CONFLICT (id) DO NOTHING",
        COMPUTE_OWNER,
    )
    worker_id = f'compute-{name}'
    await database.execute(
        """INSERT INTO workers (id, placement, name, hostname, capabilities, user_id, started_at, heartbeat_at)
           VALUES ($1, 'compute', $2, $2, $3, $4, clock_timestamp() - $5::float8 * interval '1 second',
                   clock_timestamp() - $5::float8 * interval '1 second')""",
        worker_id,
        name,
        {'kinds': [REFIT]},
        COMPUTE_OWNER,
        seconds_ago,
    )
    return worker_id


async def launcher_on(database, monkeypatch):
    """The on-demand launcher switched on, saved as an administrator saves it (Settings, Compute Workers): the setting
    its own schedule reads. Saving asks nothing of AWS."""
    monkeypatch.setattr(launcher_router, 'db', database)
    settings = launcher_router.LauncherSettings(
        enabled=True,
        region='us-east-1',
        server_url='https://fr.example.com/api',
    )
    assert (await launcher_router.set_launcher(settings, user=ADMIN))['enabled'] is True


async def launcher_is_off(database):
    return not await database.fetchval('SELECT enabled FROM compute_launcher')


async def age(database, hours, *jobs_):
    """Moves these jobs' times `hours` into the past, as if that long had gone by: when each was queued
    (`created_at`), made ready (`available_at`, rule 8's "ready since"), last changed (`updated_at`), started and
    finished (`started_at`, `finished_at`: the end of a job that held a re-fit back). A running job's lease stays
    live."""
    await database.execute(
        """UPDATE jobs SET created_at = created_at - $2::float8 * interval '1 hour',
               updated_at = updated_at - $2::float8 * interval '1 hour',
               available_at = available_at - $2::float8 * interval '1 hour',
               started_at = started_at - $2::float8 * interval '1 hour',
               finished_at = finished_at - $2::float8 * interval '1 hour'
           WHERE id = ANY($1::uuid[])""",
        [job['id'] for job in jobs_],
        hours,
    )


async def start_restore_recovery(database):
    """Restore recovery pending: the transaction high-water mark is gone, as after a restore."""
    await database.execute('DELETE FROM transaction_high_water')
    assert await database.fetchval('SELECT restored_work_pending()')


async def end_restore_recovery(database):
    await database.fetchval('SELECT normalize_restored_work()')
    assert not await database.fetchval('SELECT restored_work_pending()')


class JobsApi:
    """The jobs API over HTTP, as the Jobs panel reads it."""

    def __init__(self, client, identity):
        self.client = client
        self.identity = identity

    async def waiting_for(self, user, dataset_id=1):
        """Each job's (`waiting_for`, `waiting_for_kind`, whether the answer has a `waiting_for_kind` key at all) as the
        dataset's jobs list gives them to `user`, by job id (a string); the active list says the same for every job it
        lists. No kind to give is the key absent, or null: both read as None."""
        self.identity.clear()
        self.identity.update(user)
        history = await self.client.get(f'/api/datasets/{dataset_id}/jobs', params={'limit': 100})
        active = await self.client.get(f'/api/datasets/{dataset_id}/jobs/active', params={'limit': 100})
        assert history.status_code == 200, history.text
        assert active.status_code == 200, active.text
        said = {item['id']: _reason(item) for item in history.json()['items']}
        listed = active.json()
        for item in listed['running'] + listed['resuming'] + listed['waiting']:
            assert _reason(item) == said[item['id']], (item, said[item['id']])
        return said


def _reason(item):
    return item.get('waiting_for'), item.get('waiting_for_kind'), 'waiting_for_kind' in item


@asynccontextmanager
async def jobs_api(database, monkeypatch):
    for module in (jobs, access):
        monkeypatch.setattr(module, 'db', database)
    # Whatever else the jobs API reads through the app's database reads this test's.
    monkeypatch.setattr(database_module.db, 'pool', database.pool)
    application = FastAPI()
    application.include_router(jobs.router, prefix='/api')
    identity = dict(ADMIN)
    application.dependency_overrides[get_current_user] = lambda: identity
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        yield JobsApi(client, identity)


# Test 15's data sets (rule 5), from the contract's words: B, 4,000 ready never-started jobs, 1,000 in each of 4 lanes;
# C, 64 index builds waiting on another dataset's build at their lanes' heads, 1,000 jobs behind them; D, 2,000
# maintenance jobs queued ahead of 1,000 user jobs of one dataset. Each returns, in order, the jobs successive claims
# by one slot (server work, every kind) take before a claim finds none: each lane's first job that can start.


async def _insert(database, items):
    """Jobs (kind, dataset id, lane, resources as JSON text) queued in this order, 1 ms apart, all ready an hour ago
    and never started; their ids in that order. Then the tables are analyzed, as autovacuum would."""
    await database.execute(
        """INSERT INTO dataset_job_lanes (dataset_id, lane)
           SELECT DISTINCT dataset_id, lane FROM unnest($1::int[], $2::text[]) AS item(dataset_id, lane)
           ON CONFLICT DO NOTHING""",
        [item[1] for item in items],
        [item[2] for item in items],
    )
    rows = await database.fetch(
        """WITH base AS (SELECT clock_timestamp() - interval '1 hour' AS at),
                queued AS (
                    SELECT given.kind, given.dataset_id, given.lane, given.resources::jsonb AS resources,
                           base.at + given.position * interval '1 millisecond' AS at
                    FROM base, unnest($1::text[], $2::int[], $3::text[], $4::text[])
                         WITH ORDINALITY AS given(kind, dataset_id, lane, resources, position))
           INSERT INTO jobs (id, kind, dataset_id, lane, resources, created_at, updated_at, available_at)
           SELECT gen_random_uuid(), kind, dataset_id, lane, resources, at, at, at FROM queued
           RETURNING id, available_at""",
        [item[0] for item in items],
        [item[1] for item in items],
        [item[2] for item in items],
        [item[3] for item in items],
    )
    await database.execute('ANALYZE jobs; ANALYZE job_controls')
    return [item['id'] for item in sorted(rows, key=lambda item: item['available_at'])]


async def data_set_b(database):
    lanes = [(1, 'maintenance'), (1, 'user'), (2, 'maintenance'), (2, 'user')]
    kinds = {'maintenance': PLACE, 'user': BULK}
    items = []
    for number in range(4000):
        dataset_id, lane = lanes[number % 4]
        items.append((kinds[lane], dataset_id, lane, '{}'))
    ids = await _insert(database, items)
    return ids[:4]


async def data_set_c(database):
    await queue(database, INDEX_BUILD, 2)
    owner = await take(database, 'build-slot', kinds=[INDEX_BUILD])
    assert owner is not None and owner['dataset_id'] == 2  # the other dataset's build, which owns the resource
    await add_datasets(database, 3, 66)
    exclusive = json.dumps({'exclusive': index_jobs.INDEX_BUILD})
    items = [(INDEX_BUILD, dataset_id, 'user', exclusive) for dataset_id in range(3, 67)]
    items += [(BULK, 3 + number % 64, 'user', '{}') for number in range(1000)]
    ids = await _insert(database, items)
    return ids[64:128]


async def data_set_d(database):
    items = [(PLACE, 1, 'maintenance', '{}')] * 2000 + [(BULK, 1, 'user', '{}')] * 1000
    ids = await _insert(database, items)
    return [ids[0], ids[2000]]


DATA_SETS = {'B': data_set_b, 'C': data_set_c, 'D': data_set_d}
