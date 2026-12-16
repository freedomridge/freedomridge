"""The queue's part of a compute worker computing image metrics (contract g14b, rules 3.2 to 3.6), the builder's own
tests, on made-up kinds: "something can run a map re-fit" counts only workers that take map re-fits; a kind's policy
names the seconds its steps placed for compute are left to compute workers (an offer); a server runner's claim leaves
such a step alone until those seconds have passed on the database's clock since the later of its available_at and
updated_at, then takes it whatever its placements and places it for the server; a runner releases a step it offers.
And the claim's plan where nothing is offered: the same read, measured on the lane-order tests' data sets."""

import os

import pytest

from backend import image_metrics, job_queue
from backend.job_heartbeat import worker_heartbeat
from backend.job_queue import JobPolicy
from backend.job_runner import StepResult
from backend.routers import jobs as jobs_router
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests import test_lane_order_build as lane_order
from backend.tests.test_job_runner import make_worker

registry_database = registry_helpers.registry_database
needs_postgres = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')
OFFERED = 'offered_example'  # a made-up kind whose policy names the seconds of an offer
PLAIN = 'plain_example'  # a made-up kind whose doesn't
HOLD = 60.0
SERVER_KINDS = lane_order.SERVER_KINDS


async def compute_job(database, kind=OFFERED, *, dataset_id=None):
    return await job_queue.enqueue_job(database.pool, kind, dataset_id=dataset_id, placement='compute')


async def age(database, job, *, updated=0.0, available=0.0):
    """The job's updated_at and available_at moved back so many seconds on the database's clock."""
    await database.execute(
        """UPDATE jobs SET updated_at = clock_timestamp() - $2::float8 * interval '1 second',
                           available_at = clock_timestamp() - $3::float8 * interval '1 second' WHERE id = $1""",
        job['id'],
        updated,
        available,
    )


async def runner_claim(database, placements, kinds=(OFFERED, PLAIN)):
    return await job_queue.claim_job(
        database.pool,
        'runner',
        placements=placements,
        kinds=list(kinds),
        offered={OFFERED: HOLD},
    )


async def placement_of(database, job):
    return await database.fetchval('SELECT placement FROM jobs WHERE id = $1', job['id'])


# --- 3.4: the policy -------------------------------------------------------------------------------------------------


def test_a_policy_names_its_offer_seconds_and_only_image_metrics_has_them():
    assert JobPolicy().compute_offer_seconds is None
    for seconds in (0, -1, float('nan'), float('inf')):
        with pytest.raises(ValueError):
            JobPolicy(compute_offer_seconds=seconds)
    assert image_metrics.POLICY.compute_offer_seconds == image_metrics.OFFER_SECONDS == 60
    from backend import map_refit

    assert map_refit.POLICY.compute_offer_seconds is None


@needs_postgres
def test_a_runner_passes_the_kinds_that_name_offer_seconds_to_its_claim(registry_database):
    async def scenario(database):
        async def handler(job):
            return StepResult(finished=True)

        worker = await make_worker(
            database,
            {OFFERED: handler, PLAIN: handler},
            policies={OFFERED: JobPolicy(compute_offer_seconds=HOLD), PLAIN: JobPolicy()},
            placements=('server',),
        )
        assert worker.offered == {OFFERED: HOLD}
        job = await compute_job(database)
        assert not await worker.run_once()  # held for the offer's seconds
        await age(database, job, updated=HOLD + 1, available=HOLD + 1)
        assert await worker.run_once()
        row = await database.fetchrow('SELECT state, placement FROM jobs WHERE id = $1', job['id'])
        assert (row['state'], row['placement']) == ('succeeded', 'server')

    registry_database(scenario)


@needs_postgres
def test_claim_refuses_offer_seconds_that_are_no_duration(registry_database):
    async def scenario(database):
        with pytest.raises(ValueError):
            await job_queue.claim_job(database.pool, 'runner', offered={OFFERED: 0})

    registry_database(scenario)


# --- 3.2: the claim --------------------------------------------------------------------------------------------------


@needs_postgres
@pytest.mark.parametrize('placements', [('server',), ('server', 'compute')])
def test_a_runner_leaves_an_offer_alone_for_its_seconds_then_takes_it_for_the_server(registry_database, placements):
    async def scenario(database):
        job = await compute_job(database)
        assert await runner_claim(database, placements) is None
        await age(database, job, updated=HOLD - 5, available=HOLD - 5)
        assert await runner_claim(database, placements) is None
        await age(database, job, updated=HOLD + 1, available=HOLD + 1)
        claimed = await runner_claim(database, placements)
        assert claimed is not None and claimed['id'] == job['id']
        assert claimed['placement'] == 'server' and await placement_of(database, job) == 'server'

    registry_database(scenario)


@needs_postgres
def test_the_hold_counts_from_the_later_of_available_at_and_updated_at(registry_database):
    async def scenario(database):
        job = await compute_job(database)
        await age(database, job, updated=HOLD + 30, available=HOLD - 10)  # put back with a delay
        assert await runner_claim(database, ('server', 'compute')) is None
        await age(database, job, updated=HOLD - 10, available=HOLD + 30)
        assert await runner_claim(database, ('server', 'compute')) is None
        await age(database, job, updated=HOLD + 1, available=HOLD + 1)
        assert (await runner_claim(database, ('server', 'compute')))['id'] == job['id']

    registry_database(scenario)


@needs_postgres
def test_a_workers_claim_takes_an_offer_at_once_and_leaves_its_placement(registry_database):
    async def scenario(database):
        job = await compute_job(database)
        claimed = await job_queue.claim_job(database.pool, 'compute-w', placements=('compute',), kinds=[OFFERED])
        assert claimed is not None and claimed['id'] == job['id'] and claimed['placement'] == 'compute'

    registry_database(scenario)


@needs_postgres
def test_a_kind_without_offer_seconds_is_claimed_at_compute_as_before(registry_database):
    """A both-placements runner takes it at once and it stays compute work; a server-only runner never takes it."""

    async def scenario(database):
        job = await compute_job(database, PLAIN)
        assert await runner_claim(database, ('server',)) is None
        await age(database, job, updated=3600, available=3600)
        assert await runner_claim(database, ('server',)) is None
        claimed = await runner_claim(database, ('server', 'compute'))
        assert claimed is not None and claimed['id'] == job['id'] and claimed['placement'] == 'compute'

    registry_database(scenario)


@needs_postgres
def test_an_offered_kind_queued_for_the_server_is_claimed_as_any_server_job(registry_database):
    async def scenario(database):
        job = await job_queue.enqueue_job(database.pool, OFFERED, placement='server')
        claimed = await runner_claim(database, ('server',))
        assert claimed is not None and claimed['id'] == job['id'] and claimed['placement'] == 'server'

    registry_database(scenario)


# --- 3.3: the runner's release ---------------------------------------------------------------------------------------


@needs_postgres
@pytest.mark.parametrize('offers', [True, False])
def test_a_runner_with_both_placements_releases_a_step_it_offers_and_carries_on_one_it_does_not(
    registry_database,
    offers,
):
    async def scenario(database):
        steps: list[str] = []

        async def handler(job):
            steps.append(job['placement'])
            if len(steps) == 1:
                return StepResult(checkpoint={'step': 1}, placement='compute')
            return StepResult(finished=True)

        policy = JobPolicy(compute_offer_seconds=HOLD) if offers else JobPolicy()
        worker = await make_worker(
            database,
            {OFFERED: handler},
            policies={OFFERED: policy},
            placements=('server', 'compute'),
            step_budget_seconds=60,
        )
        job = await job_queue.enqueue_job(database.pool, OFFERED, placement='server')
        assert await worker.run_once()
        row = await database.fetchrow('SELECT state, placement, lease_token FROM jobs WHERE id = $1', job['id'])
        if offers:
            assert (row['state'], row['placement'], row['lease_token']) == ('queued', 'compute', None)
            assert steps == ['server']
        else:
            assert (row['state'], row['placement']) == ('succeeded', 'compute')
            assert len(steps) == 2

    registry_database(scenario)


# --- 4.3: a failure placed for the server in the same call ------------------------------------------------------------


@needs_postgres
def test_defer_places_the_job_when_asked_and_fail_is_as_before(registry_database):
    async def scenario(database):
        job = await compute_job(database, PLAIN)
        claimed = await job_queue.claim_job(database.pool, 'compute-w', placements=('compute',), kinds=[PLAIN])
        assert claimed is not None
        error = {'type': 'Lost', 'message': 'gone'}
        deferred = await job_queue.defer_job(
            database.pool,
            claimed['id'],
            claimed['lease_token'],
            error,
            delay_seconds=0,
            placement='server',
        )
        assert (deferred['state'], deferred['placement'], deferred['failures']) == ('queued', 'server', 1)
        with pytest.raises(ValueError):
            await job_queue.defer_job(database.pool, job['id'], claimed['lease_token'], error, placement='elsewhere')
        other = await compute_job(database, PLAIN)
        claimed = await job_queue.claim_job(database.pool, 'compute-w', placements=('compute',), kinds=[PLAIN])
        assert claimed is not None and claimed['id'] == other['id']
        failed = await job_queue.fail_job(database.pool, claimed['id'], claimed['lease_token'], error)
        assert (failed['state'], failed['placement']) == ('failed', 'compute')

    registry_database(scenario)


# --- 3.6: "something can run a map re-fit" ----------------------------------------------------------------------------


async def compute_worker(database, name, capabilities):
    await database.execute(
        """INSERT INTO users (id, username, role) VALUES (40, 'owner', 'power_user') ON CONFLICT (id) DO NOTHING""",
    )
    await database.execute(
        """INSERT INTO workers (id, placement, name, hostname, capabilities, user_id, started_at, heartbeat_at)
           VALUES ($1, 'compute', $1, $1, $2, 40, clock_timestamp(), clock_timestamp())""",
        name,
        capabilities,
    )


@needs_postgres
@pytest.mark.parametrize(
    ('capabilities', 'reachable'),
    [
        ({'kinds': ['image_metrics']}, False),
        ({'kinds': ['map_refit']}, True),
        ({'kinds': ['image_metrics', 'map_refit']}, True),
        ({}, True),  # a row that records no kinds, as compute_launcher.free_workers reads it
    ],
)
def test_only_a_worker_that_takes_map_refits_can_run_one(registry_database, capabilities, reachable):
    async def scenario(database):
        await worker_heartbeat(database.pool, 'slot-0', SERVER_KINDS, placements=('server',))
        await compute_worker(database, 'compute-desk', capabilities)
        signal = dict(await database.fetchrow(jobs_router.COMPUTE_SIGNAL))
        assert (signal['compute_reachable'], signal['compute_can_start']) == (reachable, reachable)
        assert jobs_router.nothing_can_run_compute(signal) is (not reachable)

    registry_database(scenario)


# --- 3.4: the claim's plan where nothing is offered ------------------------------------------------------------------


def shape(plan: dict) -> list:
    """The plan's nodes in order, each by its type, its index and the relation it reads."""
    return [(node['Node Type'], node.get('Index Name'), node.get('Alias')) for node in lane_order.nodes(plan)]


@needs_postgres
@pytest.mark.parametrize('placements', [('server', 'compute'), ('server',)])
@pytest.mark.parametrize('name', sorted(lane_order.DATA_SETS))
def test_the_runners_claim_reads_as_before_where_nothing_is_offered(registry_database, name, placements):
    """On each of the lane-order tests' data sets (thousands of queued jobs, none offered), the read of a runner that
    passes the offered kinds against the same runner's read without them (the read every claim made before offers):
    the same candidates, the same plan, node for node, and the same buffers within a few (measured equal on PostgreSQL
    18 for both runners on every data set: B 168, C 64, D 139; the planner's cost 0.1 to 0.2% higher, the filter)."""

    async def scenario(database):
        build, heads, _ = lane_order.DATA_SETS[name]
        await build(database)
        options = {'placements': placements, 'kinds': SERVER_KINDS}
        before_query, before_args, before_rows = await lane_order.candidate_read(database, **options)
        after_query, after_args, after_rows = await lane_order.candidate_read(
            database,
            **options,
            offered={image_metrics.KIND: image_metrics.POLICY.compute_offer_seconds},
        )
        assert [row['id'] for row in after_rows] == [row['id'] for row in before_rows]
        before = (await lane_order.explain(database, before_query, before_args))['Plan']
        after = (await lane_order.explain(database, after_query, after_args))['Plan']
        print(
            f'[{name} {"+".join(placements)}] before: {lane_order.buffers(before)} buffers, '
            f"{before['Actual Total Time']:.2f} ms, cost {before['Total Cost']}; after: {lane_order.buffers(after)} "
            f"buffers, {after['Actual Total Time']:.2f} ms, cost {after['Total Cost']}",
        )
        print(f'[{name} {"+".join(placements)}] before: {shape(before)}')
        print(f'[{name} {"+".join(placements)}] after:  {shape(after)}')
        assert shape(after) == shape(before)
        assert lane_order.buffers(after) <= lane_order.buffers(before) + 5
        assert lane_order.buffers(after) < lane_order.BUFFER_BOUND[name]

    registry_database(scenario)
