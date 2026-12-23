"""A compute worker computes image metrics (contract g14b), part six: what the change leaves alone in the queue, rule
3.6's count of what can run a map re-fit, and the life of a unit's files (rules 3.4, 3.6, 7.8, 7.9 and section 12):
tests T8, T32 and T35 of the contract's section 14, and the pins that a map re-fit's `complete` and `fail` behave as
today. Written from the contract, not from the code.

T8, T32 and the map re-fit pins use the queue spec tests' world (test_field_registry_postgres.registry_database, with
lane_order_spec_helpers.py and run_on_server_spec_helpers.py for a deployment's rows, the jobs API and the Schedules
tab); T35 uses the image metrics world of image_metrics_worker_spec_helpers.py, the cleanup being the existing one
(`map_refit.sweep`, every 10 minutes in the runner), called where the runner would.

On the code before the change: T8 and the map re-fit pins pass; T32's case of a worker registered for image metrics
alone fails (today any compute worker counts), its other cases pass; T35 fails at the worker's registration, but for
its map re-fit pin, which passes.
"""

import os
import uuid
from typing import Any, Optional

import pytest

from backend import job_queue, map_refit
from backend.job_runner import StepResult
from backend.map_artifacts import LocalArtifactStore
from backend.tests import image_metrics_seams as seams
from backend.tests import test_field_registry_postgres
from backend.tests import test_image_metrics_spec as spec
from backend.tests import test_map_refit_remote as remote
from backend.tests.image_metrics_worker_spec_helpers import (
    answer_file,
    assert_not_offered,
    computed,
    files_named,
    holds_some_numbers,
    image_farm,
    models_dir,
    offer_made,
    pause_passes,
    pinned,
    run_to_end,
    runner,
    scripted,
    server_unit,
    started,
    step_until,
    unit_path,
    work_dir,
)
from backend.tests.lane_order_spec_helpers import (
    COMPUTE_OWNER,
    NONE_CAN_START_IT,
    PLACE,
    REFIT,
    SEPARATE_WORKERS,
    finish,
    queue,
    row,
    runnable,
    server_slots,
    slot_on_record,
    take,
)
from backend.tests.run_on_server_spec_helpers import ADMIN as ADMIN_IDENTITY
from backend.tests.run_on_server_spec_helpers import SENTENCE, add_schedule, schedules_api
from backend.tests.test_image_metrics_spec import METRICS, holds_the_numbers_of
from backend.tests.test_job_runner import make_worker
from backend.tests.test_map_refit import fake_fit, seed, submit  # noqa: F401 (fake_fit: a fixture)
from backend.tests.test_map_refit_remote import store  # noqa: F401 (store: a fixture)
from backend.tests.test_regions_spec import Regions

registry_database = test_field_registry_postgres.registry_database
database = spec.database
regions_world = spec.regions_world
pytestmark = pytest.mark.skipif(
    not (os.getenv('FRIDGE_TEST_POSTGRES_DSN') and os.getenv('FRIDGE_TEST_POSTGRES_CONTAINER')),
    reason='Requires disposable PostgreSQL',
)
MADE_UP = 'g14b_made_up_kind'
IMAGE_METRICS = 'image_metrics'


def test_t08_pin_a_map_refits_fit_handed_to_compute_by_a_runner_with_both_placements_is_carried_on_by_it(
    registry_database,
    tmp_path,
    fake_fit,  # noqa: F811
):
    """T8 (rule 3.4), a pin: a runner taking both placements that hands a map re-fit's fit to compute (its export's
    step says placement compute) carries it on itself, in the same claim, as today: the fit runs on it once."""
    models = LocalArtifactStore(tmp_path)

    async def scenario(database):
        await seed(database, n=60)
        await submit(database)
        both = await make_worker(
            database,
            {map_refit.KIND: map_refit.handler(database.pool, models)},
            policies={map_refit.KIND: map_refit.POLICY},
            placements=('server', 'compute'),
            step_budget_seconds=60,
        )
        await slot_on_record(database, both)
        assert await both.run_once()
        assert len(fake_fit) == 1, fake_fit

    registry_database(scenario)


def test_t08_pin_a_made_up_kind_whose_policy_names_no_seconds_is_claimed_at_compute_as_today(
    registry_database,
    monkeypatch,
):
    """T8 (rules 3.4, 16.7), a pin: a made-up kind queued for compute, its policy naming no seconds (the default
    JobPolicy), is never claimed by a runner taking `server` only (an hour after it was queued included: no taking
    back for it), and is claimed at once by a runner taking both placements."""

    async def handler(job: dict[str, Any]) -> StepResult:
        return StepResult(finished=True, result={'done': True})

    async def scenario(database):
        runnable(monkeypatch, MADE_UP, placement='compute')
        job = await job_queue.enqueue_job(database.pool, MADE_UP, placement='compute')
        server_only = await make_worker(database, {MADE_UP: handler}, placements=('server',))
        assert not await server_only.run_once()
        await database.execute(
            "UPDATE jobs SET updated_at = updated_at - interval '1 hour', available_at = available_at - interval "
            "'1 hour' WHERE id = $1",
            job['id'],
        )
        assert not await server_only.run_once()
        assert (await row(database, job))['state'] == 'queued'
        both = await make_worker(database, {MADE_UP: handler}, placements=('server', 'compute'))
        assert await both.run_once()
        assert (await row(database, job))['state'] == 'succeeded'

    registry_database(scenario)


def test_t08_the_kinds_policy_names_its_60_seconds_and_no_other_kind_names_any():
    """T8 (rules 3.4, 3.5, 16.7): `JobPolicy.compute_offer_seconds` is None by default and for a map re-fit; the
    kind's policy, `image_metrics.POLICY`, names the 60 seconds (`OFFER_SECONDS`) and keeps its failure limit and
    retry delays; the kind's RemoteKind in `routers/workers.REMOTE_KINDS` carries that very policy, and the kind joins
    COMPUTE_KINDS and the queue's runnable kinds at compute."""
    from backend import image_metrics
    from backend.routers import workers

    assert pinned(job_queue.JobPolicy(), 'compute_offer_seconds') is None
    assert pinned(map_refit.POLICY, 'compute_offer_seconds') is None
    assert pinned(image_metrics, 'OFFER_SECONDS') == 60
    assert pinned(image_metrics.POLICY, 'compute_offer_seconds') == 60
    assert (image_metrics.POLICY.max_failures, image_metrics.POLICY.retry_seconds) == (6, 5)
    assert workers.REMOTE_KINDS[IMAGE_METRICS].policy is image_metrics.POLICY
    assert IMAGE_METRICS in workers.COMPUTE_KINDS
    assert IMAGE_METRICS in job_queue.RUNNABLE_KINDS['compute']


async def compute_worker_registered_for(database, kinds: Optional[list[str]]) -> str:
    """A live compute worker's row, its owner a power user, registered for `kinds` (None: a row that records no kinds,
    as an older worker's)."""
    await database.execute(
        "INSERT INTO users (id, username, role) VALUES ($1, 'compute-owner', 'power_user') ON CONFLICT (id) DO NOTHING",
        COMPUTE_OWNER,
    )
    capabilities = {} if kinds is None else {'kinds': kinds}
    await database.execute(
        """INSERT INTO workers (id, placement, name, hostname, capabilities, user_id)
           VALUES ('compute-g14b', 'compute', 'desk', 'desk', $1, $2)""",
        capabilities,
        COMPUTE_OWNER,
    )
    return 'compute-g14b'


@pytest.mark.parametrize(
    'kinds,holds',
    [
        (None, True),
        ([REFIT], True),
        ([REFIT, IMAGE_METRICS], True),
        ([IMAGE_METRICS], False),
    ],
    ids=['pin_no_kinds_recorded', 'pin_map_refits', 'map_refits_and_image_metrics', 'image_metrics_alone'],
)
def test_t32_only_a_worker_that_takes_map_refits_makes_a_queued_refit_hold_its_lane(
    registry_database,
    monkeypatch,
    kinds,
    holds,
):
    """T32 (rule 3.6, review 1 M1): compute work left to separate workers, on-demand off, one live compute worker. A
    worker registered for map re-fits (alone or with image metrics), or one whose row records no kinds, can run a
    re-fit: a re-fit queued for compute holds its lane, and the lane's later job does not start. A worker registered
    for image metrics alone cannot: the re-fit holds nothing, and the later job starts."""

    async def scenario(database):
        monkeypatch.setenv('JOB_RUNNER_PLACEMENTS', 'server')
        await server_slots(database, SEPARATE_WORKERS)
        await compute_worker_registered_for(database, kinds)
        refit = await queue(database, REFIT)
        later = await queue(database, PLACE)
        taken = await take(database)
        if holds:
            assert taken is None, taken
        else:
            assert taken is not None and taken['id'] == later['id'], taken
        assert (await row(database, refit))['started_at'] is None

    registry_database(scenario)


def test_t32_with_only_an_image_metrics_worker_the_refits_12_hours_run_and_the_row_and_schedules_say_nothing_can(
    registry_database,
    monkeypatch,
):
    """T32 (rule 3.6): with only a worker registered for image metrics live and on-demand off, nothing can run a map
    re-fit: a later job of the re-fit's lane that ran until an hour ago did not hold it back, so its 12 hours count
    from when it was ready and the expiry ends it; and before that the job's row says it waits for a compute worker
    but none is connected (g22's second wording) and the Schedules tab warns that nothing can run a map re-fit."""

    async def scenario(database):
        monkeypatch.setenv('JOB_RUNNER_PLACEMENTS', 'server')
        await server_slots(database, SEPARATE_WORKERS)
        await compute_worker_registered_for(database, [IMAGE_METRICS])
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            assert (await api.listed(ADMIN_IDENTITY)).get('refit_warning') == SENTENCE
            made = await api.run_ok(ADMIN_IDENTITY, schedule_id)
            reasons = await api.jobs.waiting_for(ADMIN_IDENTITY)
        assert reasons[made['job_id']][0] == NONE_CAN_START_IT, reasons
        monkeypatch.setenv('JOB_RUNNER_PLACEMENTS', 'server')
        refit = {'id': uuid.UUID(made['job_id'])}
        later = await queue(database, PLACE)
        running = await take(database, kinds=[PLACE])
        assert running is not None and running['id'] == later['id'], running
        await finish(database, running)
        ready = map_refit.UNCLAIMED_FIT_HOURS + 1
        await database.execute(
            """UPDATE jobs SET created_at = clock_timestamp() - $2::float8 * interval '1 hour',
                   available_at = clock_timestamp() - $2::float8 * interval '1 hour',
                   updated_at = clock_timestamp() - $2::float8 * interval '1 hour' WHERE id = $1""",
            refit['id'],
            ready,
        )
        await database.execute(
            """UPDATE jobs SET created_at = clock_timestamp() - $2::float8 * interval '1 hour',
                   available_at = clock_timestamp() - $2::float8 * interval '1 hour',
                   started_at = clock_timestamp() - ($2::float8 - 0.1) * interval '1 hour',
                   finished_at = clock_timestamp() - interval '1 hour',
                   updated_at = clock_timestamp() - interval '1 hour' WHERE id = $1""",
            later['id'],
            ready - 0.1,
        )
        assert await map_refit.expire_unclaimed_fits(database.pool) == 1
        assert (await row(database, refit))['state'] == 'cancelled'

    registry_database(scenario)


async def fit_claimed(database, store_, monkeypatch, api):
    """A map re-fit exported by a server-only runner and its fit claimed by a compute worker over `api`: (the
    worker, the claimed job, the queued job)."""
    headers = await remote.setup(database, monkeypatch)
    await seed(database, n=120)
    job = await submit(database)
    await remote.hand_to_server(database, job)
    await (await remote.server_runner(database, store_)).run_once()
    worker = remote.Worker(api, headers)
    await worker.register()
    claimed = await worker.claim()
    assert claimed.status_code == 200, claimed.text
    return worker, claimed.json(), job


def test_pin_a_map_refits_complete_hands_its_fit_back_to_the_server_as_today(
    registry_database,
    store,  # noqa: F811
    monkeypatch,
    tmp_path,
):
    """Section 12, a pin: a compute worker's `complete` of a map re-fit's fit, its outputs uploaded, hands the job back
    to the server, queued, placed for the server, at its publish step, as today."""

    async def scenario(database):
        async with remote.client() as api:
            worker, claimed, job = await fit_claimed(database, store, monkeypatch, api)
            output = await worker.fit(claimed, tmp_path / 'fit')
            await worker.upload(claimed, output)
            done = await worker.complete(claimed, output)
        assert done.status_code == 200 and done.json() == {'state': 'queued'}, done.text
        found = await remote.job_row(database, job)
        assert (found['state'], found['placement'], found['checkpoint']['phase']) == ('queued', 'server', 'publish')

    registry_database(scenario)


@pytest.mark.parametrize('retryable', [False, True], ids=['may_not_pass', 'may_pass'])
def test_pin_a_map_refits_fail_behaves_as_today(
    registry_database,
    store,  # noqa: F811
    monkeypatch,
    tmp_path,
    retryable,
):
    """Section 12, a pin: a compute worker's `fail` of a map re-fit's fit ends the job when the failure may not pass,
    and puts it back for compute workers, one failed try, when it may, as today."""

    async def scenario(database):
        async with remote.client() as api:
            worker, claimed, job = await fit_claimed(database, store, monkeypatch, api)
            failed = await api.post(
                f"/api/workers/{worker.id}/jobs/{claimed['id']}/fail",
                json={
                    'lease_token': claimed['lease_token'],
                    'error': {'type': 'MapFitError', 'message': 'the fit gave up'},
                    'retryable': retryable,
                },
                headers=worker.headers,
            )
        assert failed.status_code == 200, failed.text
        found = await remote.job_row(database, job)
        if retryable:
            assert failed.json() == {'state': 'queued'}
            assert (found['state'], found['placement'], found['failures']) == ('queued', 'compute', 1)
        else:
            assert failed.json() == {'state': 'failed'} and found['state'] == 'failed'

    registry_database(scenario)


# --- T35: the files' life ---

NAMES = ['p0.png', 'p1.png', 'p2.png', 'p3.png']


async def offered(r: Regions, *, one_a_unit: bool = False) -> tuple[Any, Any, Any, Any, str, LocalArtifactStore]:
    """A farm, a free worker, a run and its first unit offered: (farm, worker, slot, unit file, job id, store)."""
    models = models_dir(r)
    f = await image_farm(r, NAMES)
    if one_a_unit:
        seams.one_sample_a_unit(r)
    worker = await scripted(r)
    job_id = await started(r, f.dataset_id)
    slot = runner(r)
    content = await offer_made(r, slot, job_id, unit=1)
    return f, worker, slot, content, job_id, models


async def sweep(r: Regions, models: LocalArtifactStore) -> int:
    """The existing cleanup of work folders and model files (map_refit.sweep), run where the runner would."""
    return await map_refit.sweep(r.database.pool, models)


def test_t35_after_a_unit_is_written_neither_of_its_files_is_left(regions_world):
    """T35 (rules 7.8, 17.14): once the server has written an accepted answer, neither the unit's file nor the answer's
    is left in the job's work folder after the run's next step (they go once that publication has committed, so no
    earlier than the call after it), nor at the run's end."""

    async def scenario(r: Regions) -> None:
        f, worker, slot, content, job_id, _ = await offered(r)
        await worker.answers(await worker.claimed(job_id))

        def gone() -> bool:
            return files_named(job_id, 'unit.json') == [] and files_named(job_id, 'answer.json') == []

        async with spec.upkeep(r):
            await step_until(r, slot, job_id, lambda: holds_some_numbers(r, content['ids']), 'the answer written')
            for name in NAMES:
                await holds_the_numbers_of(r, f, name)
            await step_until(r, slot, job_id, gone, "the written unit's files gone", no_offer=True)
            assert await run_to_end(r, slot, job_id) == 'succeeded'
        assert gone(), (files_named(job_id, 'unit.json'), files_named(job_id, 'answer.json'))

    regions_world(scenario)


def test_t35_an_answered_unit_whose_files_are_gone_is_computed_by_the_server(regions_world):
    """T35 (rules 7.8, 17.18; one sample a unit): an accepted answer (every number 1.25) whose unit file and answer file
    are then gone is treated as unanswered: the server computes the unit itself, and its sample holds its own
    numbers, not the answer's. It ends as an offer without an accepted answer does: though the worker is free, no unit
    is offered for the next 10 minutes; after them, one is."""

    async def scenario(r: Regions) -> None:
        f, worker, slot, content, job_id, _ = await offered(r, one_a_unit=True)
        job = await worker.claimed(job_id)
        await worker.answers(job, entries={sample_id: computed() for sample_id in content['ids']})
        for path in files_named(job_id, 'unit.json') + files_named(job_id, 'answer.json'):
            path.unlink()
        first = [f.ids[NAMES[0]]]
        async with spec.upkeep(r):
            await step_until(r, slot, job_id, lambda: holds_some_numbers(r, first), 'the unit', no_offer=True)
            await assert_not_offered(r, job_id)
            await holds_the_numbers_of(r, f, NAMES[0])
            stored = await spec.stored(r, f.ids[NAMES[0]])
            assert stored != dict.fromkeys(METRICS, 1.25), stored
            await server_unit(r, slot, job_id)
            assert await worker.claim() is None
            async with pause_passes(r, job_id):
                await offer_made(r, slot, job_id, unit=2)

    regions_world(scenario)


def test_t35_an_offered_units_file_survives_a_cleanup_during_the_offer(regions_world):
    """T35 (rule 7.9, review 2 M5): the cleanup that runs while an offer waits keeps the run's work folder: the unit's
    file is still there and the worker downloads it."""

    async def scenario(r: Regions) -> None:
        _, worker, _, content, job_id, models = await offered(r)
        await sweep(r, models)
        assert unit_path(job_id).is_file()
        assert await worker.unit(await worker.claimed(job_id)) == content

    regions_world(scenario)


def test_t35_a_staged_answer_survives_a_cleanup_during_the_workers_unit(regions_world):
    """T35 (rule 7.9): the cleanup that runs between the answer's upload and `complete` keeps the staged answer:
    `complete` accepts it and the server writes it."""

    async def scenario(r: Regions) -> None:
        f, worker, slot, content, job_id, models = await offered(r)
        job = await worker.claimed(job_id)
        right = await worker.right(job, content['ids'])
        assert (await worker.upload(job, answer_file(content['ids'][-1], right))).status_code == 200
        await sweep(r, models)
        assert files_named(job_id, 'answer.json'), 'the staged answer is gone'
        done = await worker.complete(job)
        assert done.status_code == 200, done.text
        async with spec.upkeep(r):
            await step_until(r, slot, job_id, lambda: holds_some_numbers(r, content['ids']), 'the answer written')
            for name in NAMES:
                await holds_the_numbers_of(r, f, name)

    regions_world(scenario)


def test_t35_a_cancelled_runs_and_a_finished_runs_work_folders_go_at_the_next_cleanup(regions_world):
    """T35 (rules 7.8, 7.9): a run cancelled while its offer waits leaves its work folder to the cleanup, which removes
    it; a finished run's folder (something left in it) goes at the next cleanup too."""

    async def scenario(r: Regions) -> None:
        f, worker, slot, _, job_id, models = await offered(r)
        assert (await spec.cancel(r, job_id)).status_code in (200, 202)
        assert (await spec.job(r, job_id))['state'] == 'cancelled'
        await sweep(r, models)
        assert not work_dir(job_id).exists()
        second = await started(r, f.dataset_id)
        async with spec.upkeep(r):
            assert await run_to_end(r, slot, second, worker=worker, on_offer=worker.answers) == 'succeeded'
        leftover = work_dir(second) / 'left-over'
        leftover.parent.mkdir(parents=True, exist_ok=True)
        leftover.write_bytes(b'left by a crash')
        await sweep(r, models)
        assert not work_dir(second).exists()

    regions_world(scenario)


def test_t35_pin_an_unfinished_refits_folder_and_the_model_files_are_treated_as_today(regions_world):
    """T35 (rule 7.9: model files stay judged by map re-fits alone), a pin: the cleanup keeps an unfinished map
    re-fit's work folder and removes a model file no map and no unfinished re-fit owns, as today."""

    async def scenario(r: Regions) -> None:
        models = models_dir(r)
        f = await image_farm(r, NAMES[:1])
        refit = await job_queue.enqueue_job(
            r.database.pool,
            REFIT,
            dataset_id=f.dataset_id,
            placement='compute',
            lane='maintenance',
            resources=dict(map_refit.RESOURCES),
            args={'field': 'clip', 'schedule_id': None, 'window_end': None},
        )
        kept = models.work_dir(refit['id']) / 'vectors.bin'
        kept.parent.mkdir(parents=True)
        kept.write_bytes(b'exporting')
        stale = models.root / 'managed' / f'{f.dataset_id}__clip' / f'{uuid.uuid4()}.joblib'
        stale.parent.mkdir(parents=True)
        stale.write_bytes(b'replaced')
        await sweep(r, models)
        assert kept.is_file() and not stale.exists()

    regions_world(scenario)
