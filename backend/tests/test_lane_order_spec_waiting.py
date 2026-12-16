"""What a waiting job says it waits for (contract g22, rule 6): tests 11 and 17 of the contract's section 2. Written
from the contract, not from the code, and read where a person meets it: the jobs API over HTTP, the dataset's jobs list
and its active list (the Jobs panel's), which must say the same, in `waiting_for` and in `waiting_for_kind` beside it.
The world, and how these tests read what the contract leaves to the build (the runner slots' `workers` rows), are in
lane_order_spec_helpers.py.

The first reason is checked whole: "for an earlier job on this dataset to start", the same to a private guest, with
the earlier job's kind in `waiting_for_kind`; no kind to give (every other reason) is that key absent or null, and a
private guest's answer has no such key at all. The compute reason's two wordings (DRAFT 9) are checked whole too.
The others by the words that carry their meaning, as rule 6 gives them: "restore recovery", that this "version"
cannot "run" a kind, "another index build". Today's two reasons (another job's exclusive resource; a field rebuild
put aside) are checked whole: they stay as they are and come first.

On the code before the change the new reasons are missing, so those tests fail; the pins of today's reasons, and the
cases where the compute reason must not show, pass.
"""

import os
from uuid import uuid4

import pytest

from backend import index_jobs, job_queue
from backend.tests import test_field_registry_postgres
from backend.tests.lane_order_spec_helpers import (
    ADMIN,
    BULK,
    EARLIER,
    FOR_A_COMPUTE_WORKER,
    GUEST,
    INDEX_BUILD,
    LONG_GONE_SECONDS,
    NONE_CAN_START_IT,
    ONE_MACHINE,
    PLACE,
    REFIT,
    RESCORE,
    RETIRED,
    SEPARATE_WORKERS,
    STATISTICS,
    compute_worker,
    end_restore_recovery,
    finish,
    jobs_api,
    launcher_is_off,
    launcher_on,
    queue,
    server_slots,
    start_restore_recovery,
    take,
)

registry_database = test_field_registry_postgres.registry_database
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
# Today's reasons, word for word (backend/routers/jobs.py before the change).
ANOTHER_INDEX_BUILD = 'for another index build to finish (one index build at a time)'
ANOTHER_MAP_REFIT = 'for another map re-fit to finish (one at a time)'


def _said(reasons, job):
    """The job's `waiting_for`, '' for none."""
    return reasons[str(job['id'])][0] or ''


def _kind(reasons, job):
    """The job's `waiting_for_kind`: None where the answer has none (the key absent, or null)."""
    return reasons[str(job['id'])][1]


def _kind_key(reasons, job):
    """Whether the job's answer has a `waiting_for_kind` key at all."""
    return reasons[str(job['id'])][2]


def test_11_held_by_an_earlier_job_it_says_so_naming_its_kind_and_no_job_to_a_private_guest(
    registry_database,
    monkeypatch,
):
    """Rule 6, test 11, the first reason: a job held by rule 2 waits "for an earlier job on this dataset to start",
    with the earlier job's kind (statistics here) beside it in `waiting_for_kind`; to a private guest the same words
    and no `waiting_for_kind` in the answer at all. The earlier job itself is held by nothing."""

    async def scenario(database):
        monkeypatch.setenv('DEMO_MODE', 'true')  # a public deployment, where a guest is a private guest
        head = await queue(database, STATISTICS)
        held = await queue(database, PLACE)
        async with jobs_api(database, monkeypatch) as api:
            admin = await api.waiting_for(ADMIN)
            guest = await api.waiting_for(GUEST)
        assert (_said(admin, held), _kind(admin, held)) == (EARLIER, STATISTICS), admin
        assert 'earlier job' not in _said(admin, head) and _kind(admin, head) is None, admin
        assert (_said(guest, held), _kind(guest, held)) == (EARLIER, None), guest
        assert not _kind_key(guest, held), guest  # a private guest's answer keeps exactly the fields it had

    registry_database(scenario)


@pytest.mark.parametrize(
    'deployment,reason,holds',
    [
        ('separate_workers_a_compute_worker_live', FOR_A_COMPUTE_WORKER, True),
        ('separate_workers_the_launcher_on', FOR_A_COMPUTE_WORKER, True),
        ('separate_workers_none_connected', NONE_CAN_START_IT, False),
        ('separate_workers_a_compute_worker_gone', NONE_CAN_START_IT, False),
        # The slots that took compute work before a restart with the new setting are no longer heard from.
        ('separate_workers_after_a_change', NONE_CAN_START_IT, False),
        ('one_machine', None, True),
        ('slots_disagree', None, True),  # one live slot takes compute work itself
        ('no_live_server_slot', None, False),  # unknown, and nothing can start it
        ('no_server_slot_row_only_a_compute_worker', None, True),  # unknown, and a live worker can start it
    ],
)
def test_11_a_compute_job_no_worker_has_taken_waits_for_a_compute_worker_only_where_work_is_left_to_them(
    registry_database,
    monkeypatch,
    deployment,
    reason,
    holds,
):
    """Rule 6, test 11, the compute reason on each kind of deployment, from the rows each would have (DRAFT 9: two
    wordings). A never-started map re-fit queued for compute, held by nothing else, says it waits only where every
    server slot heard from in the last 60 seconds leaves compute work out: "for a compute worker" where a compute
    worker is live or the launcher is on; where neither is, that none is connected, on-demand workers are off and it is
    cancelled after rule 8's hours. Never on one machine, nor when no server slot is live; never with a kind; the same
    words to a private guest. The job behind it waits for it, "an earlier job", only while it holds its place (rule 2:
    while a live server slot takes compute, a compute worker is live or the launcher is on)."""

    async def scenario(database):
        monkeypatch.delenv('JOB_RUNNER_PLACEMENTS', raising=False)  # the API's service never has it
        monkeypatch.setenv('DEMO_MODE', 'true')  # a public deployment, where a guest is a private guest
        if deployment.startswith('separate_workers'):
            await server_slots(database, SEPARATE_WORKERS, prefix='live')
        if deployment == 'separate_workers_a_compute_worker_live':
            await compute_worker(database)
        elif deployment == 'separate_workers_the_launcher_on':
            await launcher_on(database, monkeypatch)
        elif deployment == 'separate_workers_a_compute_worker_gone':
            await compute_worker(database, seconds_ago=LONG_GONE_SECONDS)
        elif deployment == 'separate_workers_after_a_change':
            await server_slots(database, ONE_MACHINE, seconds_ago=180, prefix='before')
        elif deployment == 'one_machine':
            await server_slots(database, ONE_MACHINE)
        elif deployment == 'slots_disagree':
            await server_slots(database, SEPARATE_WORKERS, count=2, prefix='new')
            await server_slots(database, ONE_MACHINE, count=1, prefix='old')
        elif deployment == 'no_live_server_slot':
            await server_slots(database, SEPARATE_WORKERS, seconds_ago=120)
        elif deployment == 'no_server_slot_row_only_a_compute_worker':
            await compute_worker(database)
        if deployment != 'separate_workers_the_launcher_on':
            assert await launcher_is_off(database)
        refit = await queue(database, REFIT)
        following = await queue(database, PLACE)
        async with jobs_api(database, monkeypatch) as api:
            admin = await api.waiting_for(ADMIN)
            guest = await api.waiting_for(GUEST)
        for said in (admin, guest):
            if reason is None:
                assert 'compute worker' not in _said(said, refit), said
            else:
                assert _said(said, refit) == reason, said
            assert _kind(said, refit) is None, said
        if holds:
            assert (_said(admin, following), _kind(admin, following)) == (EARLIER, REFIT), admin
            assert (_said(guest, following), _kind_key(guest, following)) == (EARLIER, False), guest
        else:
            for said in (admin, guest):
                assert 'earlier job' not in _said(said, following) and _kind(said, following) is None, said

    registry_database(scenario)


@pytest.mark.parametrize('behind', ['its_lanes_running_job', 'another_datasets_fit', 'an_earlier_job'])
def test_11_the_compute_reason_never_shows_for_a_compute_job_that_waits_for_something_else(
    registry_database,
    monkeypatch,
    behind,
):
    """Rule 6, test 11: where compute work is left to separate workers, a never-started re-fit that waits for something
    else does not say it waits for a compute worker: behind its lane's running job (it says nothing new, or names that
    job); behind another dataset's fit (today's reason, word for word and with no kind: it comes first); behind an
    earlier job of its lane (it waits for that one, whose kind is beside it)."""

    async def scenario(database):
        monkeypatch.delenv('JOB_RUNNER_PLACEMENTS', raising=False)
        await server_slots(database, SEPARATE_WORKERS)
        if behind == 'its_lanes_running_job':
            await queue(database, STATISTICS)
            assert (await take(database, kinds=[STATISTICS]))['state'] == 'running'
        elif behind == 'another_datasets_fit':
            await compute_worker(database)  # the worker fitting dataset 2's map: compute work can start (rule 2)
            await queue(database, REFIT, 2)
            fit = await take(database, 'compute-worker', placements=['compute'], kinds=[REFIT])
            assert fit['dataset_id'] == 2
        else:
            await queue(database, PLACE)
        refit = await queue(database, REFIT)
        async with jobs_api(database, monkeypatch) as api:
            said = await api.waiting_for(ADMIN)
        assert 'compute worker' not in _said(said, refit), said
        if behind == 'another_datasets_fit':
            assert (_said(said, refit), _kind(said, refit)) == (ANOTHER_MAP_REFIT, None), said
        elif behind == 'an_earlier_job':
            assert (_said(said, refit), _kind(said, refit)) == (EARLIER, PLACE), said

    registry_database(scenario)


def test_11_a_kind_recovery_holds_back_waits_for_restore_recovery(registry_database, monkeypatch):
    """Rule 6, test 11: while restore recovery is pending, a never-started job of a kind it holds back (a concept's
    rescore) waits "for database restore recovery to finish", with no kind, and the job behind it for an earlier job,
    the rescore; recovery over, it no longer says so."""

    async def scenario(database):
        head = await queue(database, RESCORE)
        later = await queue(database, BULK)
        async with jobs_api(database, monkeypatch) as api:
            await start_restore_recovery(database)
            said = await api.waiting_for(ADMIN)
            assert 'restore recovery' in _said(said, head) and _kind(said, head) is None, said
            assert (_said(said, later), _kind(said, later)) == (EARLIER, RESCORE), said
            await end_restore_recovery(database)
            said = await api.waiting_for(ADMIN)
        assert 'restore recovery' not in _said(said, head), said

    registry_database(scenario)


def test_11_a_kind_this_version_cannot_run_says_so_and_holds_nothing(registry_database, monkeypatch):
    """Rule 6, test 11: a never-started job of a kind no worker of this release has a handler for (kept out of the
    runnable kinds: that is the point) says this version cannot run it, with no kind; it holds nothing (rule 2), so the
    job behind it does not say it waits for an earlier job."""

    async def scenario(database):
        retired = await queue(database, RETIRED)
        following = await queue(database, BULK)
        async with jobs_api(database, monkeypatch) as api:
            said = await api.waiting_for(ADMIN)
        reason = _said(said, retired).lower()
        assert 'version' in reason and 'run' in reason and _kind(said, retired) is None, said
        assert 'earlier job' not in _said(said, following) and _kind(said, following) is None, said

    registry_database(scenario)


def test_11_pin_todays_exclusive_reason_is_unchanged_and_comes_first(registry_database, monkeypatch):
    """Rule 6, test 11 (a pin): an index build waiting for the resource another dataset's build owns says today's
    words, with no kind, to an administrator and to a private guest, though an earlier job of its lane holds it too:
    today's reasons come first."""

    async def scenario(database):
        monkeypatch.setenv('DEMO_MODE', 'true')
        await queue(database, INDEX_BUILD, 2)
        assert (await take(database, kinds=[INDEX_BUILD]))['dataset_id'] == 2
        await queue(database, BULK)
        build = await queue(database, INDEX_BUILD)
        async with jobs_api(database, monkeypatch) as api:
            for user in (ADMIN, GUEST):
                said = await api.waiting_for(user)
                assert (_said(said, build), _kind(said, build)) == (ANOTHER_INDEX_BUILD, None), said

    registry_database(scenario)


def test_11_pin_todays_parked_rebuild_reason_is_unchanged(registry_database, monkeypatch):
    """Rule 6, test 11 (a pin): a field rebuild put aside while a bulk job holds its dataset says today's words, with
    no kind: the bulk job named to an administrator, no job to a private guest."""

    async def scenario(database):
        monkeypatch.setenv('DEMO_MODE', 'true')
        reason = f'for the unfinished bulk rename job {uuid4()} on this dataset to finish or be discarded'
        parked = await queue(database, INDEX_BUILD, args={'field_name': 'captured', 'rebuild': True})
        await database.execute(
            "UPDATE jobs SET available_at = clock_timestamp() + interval '1 day', error = $2 WHERE id = $1",
            parked['id'],
            {'type': 'QueueContended', 'code': 'fields_held', 'message': f'Waiting {reason}'},
        )
        async with jobs_api(database, monkeypatch) as api:
            admin = await api.waiting_for(ADMIN)
            guest = await api.waiting_for(GUEST)
        assert (_said(admin, parked), _kind(admin, parked)) == (reason, None), admin
        assert (_said(guest, parked), _kind(guest, parked)) == ('for an unfinished bulk job on this dataset', None)

    registry_database(scenario)


def test_17_an_index_build_held_by_the_array_field_build_that_is_no_job_says_so_and_holds_its_lane(
    registry_database,
    monkeypatch,
):
    """Rule 6 and rule 2's last way, test 17: while a list field's GIN build (no job) holds the index builds' claim
    lock, a never-started index build says it waits "for another index build to finish", with no kind, the job behind
    it names it as the earlier job, and neither starts (the build holds its lane for that build's length); with the
    lock free it says nothing of the kind, and it starts."""

    async def scenario(database):
        build = await queue(database, INDEX_BUILD)
        following = await queue(database, BULK)
        claim_lock = (job_queue.EXCLUSIVE_LOCK, index_jobs.INDEX_BUILD)
        async with jobs_api(database, monkeypatch) as api:
            async with database.pool.acquire() as request:  # the array-field request's connection
                assert await request.fetchval('SELECT pg_try_advisory_lock($1, hashtext($2))', *claim_lock)
                try:
                    said = await api.waiting_for(ADMIN)
                    assert 'another index build' in _said(said, build) and _kind(said, build) is None, said
                    assert (_said(said, following), _kind(said, following)) == (EARLIER, INDEX_BUILD), said
                    assert await take(database) is None
                finally:
                    await request.execute('SELECT pg_advisory_unlock($1, hashtext($2))', *claim_lock)
            said = await api.waiting_for(ADMIN)
        assert 'another index build' not in _said(said, build), said
        taken = await take(database)
        assert taken['id'] == build['id']
        await finish(database, taken)
        assert (await take(database))['id'] == following['id']

    registry_database(scenario)
