"""Image metrics as a server job (contract g14, first pull request), part four: what goes on beside a run (rule 2.6),
how its writes are judged and registered (2.8), the statistics and the sidebar (2.11), and the fields' descriptions
(2.12). Written from the contract, not from the code; the world, the test dataset and how a run is run are in
test_image_metrics_spec.py.

Other jobs are run as the suite runs them: a bulk job unit by unit by a runner slot of the app's own
(test_write_keeps_type_spec_jobs.one_unit_a_run), a statistics refresh by a slot that runs statistics jobs as they
come (`upkeep`), a dataset's deletion through its route.

As section 9 pins it: a unit that finds one of the eight with a type other than number or unknown fails the run with
9.5's answer (a number would fit a text field, so every unit checks the types itself); 2.6's field operation refused
while a run is unfinished is a 409 `image_metrics_running` carrying the run's `job_id`, whose detail says to cancel
the run or wait (9.6); the run is in the lane `background` (9.10); `ranges` says `ready`, or `next_pass` when 2.11's
wait ran out (9.2); a placeholder with a description of its own is made by SQL (9.12).

Where the contract leaves a point open, these tests read it this way:
- "Fails the run with this answer" (2.8, 9.5): the run's state is `failed` and what GET /api/jobs/{id} shows of its
  error carries the code `value_does_not_fit`, the field's name and its type; it cannot be resumed. "A field that got
  another type" is made by the type-change route (PATCH .../fields/{name}/type), to text, which a field holding
  numbers takes.
- "A field's record forgotten mid-run" is made by taking the eight's records out of dataset_fields between two
  units, as a clear or a restore leaves a name with no record; the next unit makes them again, and a record made
  again is a record the registration made, so it gets the SDK's description (2.12).
- "Says to cancel the run or wait" holds the words "cancel" and "wait".
- 2.11's "the numbers show in the sidebar with their ranges once the run has ended": as soon as the run's state is
  `succeeded`, GET /field-stats gives each of the eight the minimum, the maximum and the count of the samples that
  hold it, and is no longer pending; no statistics pass is run by the test after that. "No full rebuild": the
  dataset's statistics made once before the run (its first, full, pass), no statistics job asked for during the run
  is a full one and the dataset's count of full requests does not move.
- A description and a unit are read from GET /schema (`description`, `unit`).
"""

import asyncio
from typing import Any, Optional

import fridge
import pytest

from backend import statistics
from backend.tests import image_metrics_seams as seams
from backend.tests import test_image_metrics_spec as spec
from backend.tests.test_access_rule_spec import ADMIN
from backend.tests.test_image_metrics_spec import (
    CLIP,
    FOUR,
    GRADIENT,
    METRICS,
    PHOTO,
    RUNNING,
    SCAN,
    UNFINISHED,
    VOICE,
    Farm,
    ask,
    asked,
    blocked_or_done,
    cancel,
    clear,
    clone,
    expected_metrics,
    farm,
    held_at,
    holds_none,
    holds_the_numbers_of,
    job,
    naming_a_job,
    ok,
    records,
    rename,
    result_of,
    run_out,
    run_through,
    state,
    stored,
    unit,
    unit_worker,
    unknown_record,
    upkeep,
)
from backend.tests.test_regions_spec import Regions, post
from backend.tests.test_write_keeps_type_spec import everything, field_type
from backend.tests.test_write_keeps_type_spec import refresh as full_refresh
from backend.tests.test_write_keeps_type_spec_jobs import one_unit_a_run

database = spec.database
regions_world = spec.regions_world
pytestmark = spec.pytestmark

DESCRIPTIONS: dict[str, tuple[str, Optional[str]]] = fridge.COMPUTED_FIELD_DESCRIPTIONS


async def started_run(r: Regions, f: Farm, *, recompute: bool = False) -> tuple[str, Any]:
    """A run asked for and run, a sample a unit, until the photo (the first sample) holds its numbers: started, given
    back, unfinished. Its id and the runner slot."""
    seams.one_sample_a_unit(r)
    job_id = await asked(r, f.dataset_id, recompute=recompute)
    worker = unit_worker(r)
    for _ in range(20):
        if await stored(r, f.ids[PHOTO]):
            break
        await unit(r, worker, job_id)
    assert await stored(r, f.ids[PHOTO]), 'the photo was not computed in 20 units'
    assert await stored(r, f.ids[GRADIENT]) == {}, 'the run computed past the photo in one unit'
    assert await state(r, job_id) in UNFINISHED
    return job_id, worker


async def schema(r: Regions, dataset_id: int) -> dict[str, dict[str, Any]]:
    entries = await ok(await r.call(ADMIN, 'GET', f'/api/datasets/{dataset_id}/schema'))
    return {entry['name']: entry for entry in entries}


async def described(r: Regions, dataset_id: int) -> dict[str, tuple[Optional[str], Optional[str]]]:
    """(description, unit) of each of the eight the schema lists."""
    entries = await schema(r, dataset_id)
    return {name: (entries[name].get('description'), entries[name].get('unit')) for name in METRICS if name in entries}


def sdk_descriptions(*names: str) -> dict[str, tuple[Optional[str], Optional[str]]]:
    return {name: DESCRIPTIONS[name] for name in names}


def says_cancel_or_wait(response: Any, job_id: str) -> None:
    """9.6: a 409 image_metrics_running naming the run, whose detail says to cancel the run or wait."""
    detail = str(naming_a_job(response, job_id, RUNNING)['detail']).lower()
    assert 'cancel' in detail and 'wait' in detail, detail


# --- 2.6: no other job of the dataset waits for a run, and a run waits for none ---


def test_2_6_a_bulk_edit_and_a_statistics_refresh_asked_for_mid_run_run_beside_it(regions_world):
    """While a run is unfinished (started, owning its lane), a bulk edit of the dataset (asked for as a job) and a
    statistics refresh both run to their end; the run is still unfinished, and then ends."""

    async def scenario(r):
        f = await farm(r, FOUR)
        job_id, worker = await started_run(r, f)
        body = {'sample_ids': [f.ids[GRADIENT], f.ids[SCAN]], 'metadata': {'checked': 'yes'}, 'background': True}
        bulk = str((await ok(await post(r, f'/api/datasets/{f.dataset_id}/samples/bulk-set', body), 202))['job_id'])
        refresh = await statistics.request_refresh(r.database.pool, f.dataset_id)
        beside = one_unit_a_run(r)
        async with upkeep(r):
            assert await run_out(r, beside, bulk) == 'succeeded', await job(r, bulk)
            statistics_state = await state(r, str(refresh['id']))
            for _ in range(600):
                if statistics_state not in UNFINISHED:
                    break
                await asyncio.sleep(0.05)
                statistics_state = await state(r, str(refresh['id']))
            assert statistics_state == 'succeeded', statistics_state
            assert await state(r, job_id) in UNFINISHED, 'the run ended before the other jobs were checked'
            assert await run_out(r, worker, job_id) == 'succeeded'
        assert (await stored(r, f.ids[GRADIENT])) == expected_metrics(f.file(GRADIENT))

    regions_world(scenario)


def test_2_6_a_run_waits_for_no_bulk_job_that_holds_the_user_lane(regions_world):
    """A bulk edit started (one unit done, given back: it owns the dataset's user lane) and unfinished: a run asked for
    then runs to its end while the bulk job is still unfinished."""

    async def scenario(r):
        f = await farm(r, FOUR)
        body = {
            'sample_ids': [f.ids[PHOTO], f.ids[GRADIENT], f.ids[SCAN]],
            'metadata': {'checked': 'yes'},
            'background': True,
        }
        bulk = str((await ok(await post(r, f'/api/datasets/{f.dataset_id}/samples/bulk-set', body), 202))['job_id'])
        assert await one_unit_a_run(r).run_once()
        assert await state(r, bulk) in UNFINISHED
        _, found = await run_through(r, f.dataset_id)
        assert found.computed == len(FOUR), found
        assert await state(r, bulk) in UNFINISHED

    regions_world(scenario)


def test_2_6_a_datasets_deletion_cancels_an_unfinished_run(regions_world):
    async def scenario(r):
        f = await farm(r, FOUR)
        job_id, worker = await started_run(r, f)
        deleting = await r.call(ADMIN, 'DELETE', f'/api/datasets/{f.dataset_id}')
        assert deleting.status_code == 202, deleting.text
        assert await spec.asked_to_stop(r, job_id), await job(r, job_id)
        assert await run_out(r, worker, job_id) == 'cancelled'

    regions_world(scenario)


FIELD_OPERATIONS = {
    'rename-of-brightness': lambda r, d, j: rename(r, d, 'brightness', 'shine', as_job=j),
    'clear-of-brightness': lambda r, d, j: clear(r, d, 'brightness', as_job=j),
    'rename-onto-pct_overexposed': lambda r, d, j: rename(r, d, 'note', 'pct_overexposed', as_job=j),
    'clone-onto-entropy': lambda r, d, j: clone(r, d, 'note', 'entropy', as_job=j),
}


@pytest.mark.parametrize('as_job', [False, True], ids=['inline', 'as-a-job'])
@pytest.mark.parametrize('operation', list(FIELD_OPERATIONS))
def test_2_6_while_a_run_is_unfinished_a_rename_or_clear_of_one_of_the_eight_is_refused_naming_it(
    regions_world,
    operation,
    as_job,
):
    """A rename or a clear of one of the eight, a rename or a clone onto one of the eight names, asked for in the
    request or as a job while a run is unfinished (queued): 409 naming the run, saying to cancel it or wait; the
    field and every sample as they were."""

    async def scenario(r):
        f = await spec.with_own_fields(r)
        job_id = await asked(r, f.dataset_id)
        before = await everything(r, f.dataset_id)
        says_cancel_or_wait(await FIELD_OPERATIONS[operation](r, f.dataset_id, as_job), job_id)
        assert await everything(r, f.dataset_id) == before

    regions_world(scenario)


def test_2_6_field_operations_on_other_fields_are_not_touched_by_an_unfinished_run(regions_world):
    async def scenario(r):
        f = await spec.with_own_fields(r)
        await asked(r, f.dataset_id)
        await ok(await rename(r, f.dataset_id, 'note', 'memo'))
        await ok(await clone(r, f.dataset_id, 'memo', 'memo_copy'))
        await ok(await clear(r, f.dataset_id, 'memo_copy'))
        assert await field_type(r, f.dataset_id, 'memo') == 'string'

    regions_world(scenario)


def test_2_6_a_version_restore_and_a_type_change_are_not_refused_and_do_not_fail_the_run(regions_world):
    """A version made before the run is restored mid-run, and another field's type changed: neither is refused, the
    run ends succeeded. A sample the restore took the numbers from again lacks them; the next run takes it."""

    async def scenario(r):
        f = await farm(r, FOUR, metadata={GRADIENT: {'n': 4}})
        version = await ok(await post(r, f'/api/datasets/{f.dataset_id}/versions', {'name': 'before'}))
        job_id, worker = await started_run(r, f)
        restored = await post(r, f"/api/datasets/{f.dataset_id}/versions/{version['id']}/revert", {})
        assert restored.is_success, restored.text
        changed = await r.call(
            ADMIN,
            'PATCH',
            f'/api/datasets/{f.dataset_id}/fields/n/type',
            json={'field_type': 'string'},
        )
        assert changed.is_success, changed.text
        # The restore takes keys away: a statistics pass queues a field kinds check the next waits behind (g22 rule 2).
        async with upkeep(r, field_kinds_too=True):
            assert await run_out(r, worker, job_id) == 'succeeded', await job(r, job_id)
            second = await asked(r, f.dataset_id)
            assert await run_out(r, worker, second) == 'succeeded', await job(r, second)
        for name in FOUR:
            await holds_the_numbers_of(r, f, name)

    regions_world(scenario)


def test_2_6_on_cue_a_rename_asked_while_the_run_request_is_held_is_refused_naming_the_run(regions_world):
    """At the same moment: the run's request is held after its checks (under the field gate, shared); a rename of
    `brightness` in the request, asked for meanwhile, waits for the gate (or is refused as busy). Once the run's
    request goes on, the run is queued (202) and the rename refused (409); a rename asked for afterwards is refused
    naming the run."""

    async def scenario(r):
        f = await spec.with_own_fields(r)
        spec.answer_at_once(r)
        async with seams.paused(r, seams.RUN_REQUEST) as pause:
            asking = asyncio.create_task(ask(r, f.dataset_id))
            await held_at(pause, asking)
            renaming = asyncio.create_task(rename(r, f.dataset_id, 'brightness', 'shine'))
            await blocked_or_done(r, renaming)
            pause.go.set()
            response, renamed = await asyncio.wait_for(asyncio.gather(asking, renaming), 60)
        job_id = str((await ok(response, 202))['job_id'])
        spec.refused_or_busy(renamed, job_id, RUNNING)
        assert await field_type(r, f.dataset_id, 'brightness') == 'number'
        says_cancel_or_wait(await rename(r, f.dataset_id, 'brightness', 'shine'), job_id)

    regions_world(scenario)


# --- 2.8: it writes as any caller's write is judged; the request registers nothing ---


def test_2_8_a_run_cancelled_before_its_first_unit_leaves_no_field(regions_world):
    async def scenario(r):
        f = await farm(r, FOUR)
        before = await everything(r, f.dataset_id)
        job_id = await asked(r, f.dataset_id)
        assert await records(r, f.dataset_id) == {}, 'the request registered a field'
        await ok(await cancel(r, job_id))
        assert await run_out(r, unit_worker(r), job_id) == 'cancelled'
        assert await records(r, f.dataset_id) == {}
        after = await everything(r, f.dataset_id)
        assert {key: value for key, value in after.items() if key != 'jobs'} == {
            key: value for key, value in before.items() if key != 'jobs'
        }

    regions_world(scenario)


def test_2_8_a_run_over_videos_and_audio_only_leaves_no_field(regions_world):
    async def scenario(r):
        f = await farm(r, (CLIP, VOICE))
        _, found = await run_through(r, f.dataset_id)
        assert (found.computed, found.video_or_audio) == (0, 2), found
        assert await records(r, f.dataset_id) == {}
        listed = await schema(r, f.dataset_id)
        assert all(name not in listed for name in METRICS), sorted(listed)

    regions_world(scenario)


def test_2_8_a_field_retyped_mid_run_fails_the_run_with_that_rules_answer_and_the_units_before_stay(regions_world):
    """After the photo's unit, `brightness` is made a text field by the type-change route (allowed while the run is
    unfinished). The next unit checks the eight's types itself and fails the run with 9.5's answer: value_does_not_fit,
    naming brightness and its type; the photo's numbers stay, the next sample got none; the run cannot be resumed; a
    new run is refused with the same 422."""

    async def scenario(r):
        f = await farm(r, FOUR)
        job_id, worker = await started_run(r, f)
        changed = await r.call(
            ADMIN,
            'PATCH',
            f'/api/datasets/{f.dataset_id}/fields/brightness/type',
            json={'field_type': 'string'},
        )
        assert changed.is_success, changed.text
        assert await run_out(r, worker, job_id) == 'failed', await job(r, job_id)
        error = str((await job(r, job_id))['error'])
        assert all(word in error for word in (spec.CODE, 'brightness', 'string')), error
        resumed = await post(r, f'/api/jobs/{job_id}/resume', {})
        assert resumed.status_code != 202, resumed.text
        assert set(await stored(r, f.ids[PHOTO])) == set(METRICS)
        await holds_none(r, f.ids[GRADIENT])
        spec.answer_at_once(r)
        spec.refusal_of_fields(await ask(r, f.dataset_id), {'brightness': 'string'})

    regions_world(scenario)


def test_2_8_a_record_forgotten_mid_run_is_made_again_by_the_next_unit(regions_world):
    """After the photo's unit the eight's records are taken out (as a clear or a restore leaves a name): the next unit
    makes them again, number fields, described as a record the registration made (2.12)."""

    async def scenario(r):
        f = await farm(r, FOUR)
        job_id, worker = await started_run(r, f)
        await r.database.execute(
            'DELETE FROM dataset_fields WHERE dataset_id = $1 AND field_name = ANY($2)',
            f.dataset_id,
            list(METRICS),
        )
        async with upkeep(r):
            assert await run_out(r, worker, job_id) == 'succeeded', await job(r, job_id)
        assert await records(r, f.dataset_id) == dict.fromkeys(METRICS, ('number', 'metadata'))
        assert await described(r, f.dataset_id) == sdk_descriptions(*METRICS)

    regions_world(scenario)


def test_2_8_and_2_11_a_run_asks_no_full_statistics_pass_and_its_ranges_show_when_it_has_ended(regions_world):
    """The dataset's statistics made once (its first pass, full). A run writes, then registers, each unit: no
    statistics job asked for during it is a full one, the count of full requests does not move. As soon as the run has
    ended, the sidebar's statistics give each of the eight its range and count over the four computed samples, without
    a refresh asked by anyone else; the result does not say that the ranges are still to come."""

    async def scenario(r):
        f = await farm(r)
        await full_refresh(r, f.dataset_id)
        full_requests = await r.database.fetchval(
            'SELECT stats_full_requests FROM datasets WHERE id = $1',
            f.dataset_id,
        )
        since = await r.database.fetchval('SELECT clock_timestamp()')
        job_id, found = await run_through(r, f.dataset_id)
        entries = {
            entry['name']: entry
            for entry in await ok(await r.call(ADMIN, 'GET', f'/api/datasets/{f.dataset_id}/field-stats'))
        }
        computed = [expected_metrics(f.file(name)) for name in FOUR]
        for name in METRICS:
            values = [metrics[name] for metrics in computed]
            entry = entries.get(name)
            assert entry is not None and not entry.get('stats_pending'), (name, entry)
            assert (entry['min'], entry['max'], entry['sample_count']) == (min(values), max(values), len(FOUR)), entry
        assert found.ranges == 'ready', found
        full_jobs = await r.database.fetchval(
            "SELECT count(*) FROM jobs WHERE kind = 'statistics' AND dataset_id = $1 AND created_at >= $2 "
            "AND COALESCE((barrier ->> 'full')::boolean, FALSE)",
            f.dataset_id,
            since,
        )
        assert full_jobs == 0, full_jobs
        assert await r.database.fetchval('SELECT stats_full_requests FROM datasets WHERE id = $1', f.dataset_id) == (
            full_requests
        )
        assert job_id

    regions_world(scenario)


# --- 2.11: the last step waits for a statistics pass, two minutes at the most ---


def test_2_11_when_no_statistics_pass_comes_the_run_ends_after_its_wait_saying_the_ranges_come_later(regions_world):
    """No runner takes statistics jobs, and the wait is made short: the run ends all the same, succeeded, its result
    saying that the ranges come with the next statistics pass (`ranges` is `next_pass`)."""

    async def scenario(r):
        f = await farm(r, (PHOTO,))
        seams.statistics_wait(r, 1.0)
        job_id = await asked(r, f.dataset_id)
        assert await run_out(r, unit_worker(r), job_id) == 'succeeded', await job(r, job_id)
        found = await result_of(r, job_id)
        assert found.ranges == 'next_pass' and found.computed == 1, found

    regions_world(scenario)


# --- 2.12: descriptions ---


def test_2_12_each_field_a_run_newly_registers_gets_the_sdks_description_and_unit(regions_world):
    async def scenario(r):
        f = await farm(r, (PHOTO, GRADIENT))
        await run_through(r, f.dataset_id)
        assert await described(r, f.dataset_id) == sdk_descriptions(*METRICS)

    regions_world(scenario)


def test_2_12_a_cancelled_runs_fields_are_described_too(regions_world):
    async def scenario(r):
        f = await farm(r, FOUR)
        job_id, worker = await started_run(r, f)
        await ok(await cancel(r, job_id))
        assert await run_out(r, worker, job_id) == 'cancelled'
        assert await described(r, f.dataset_id) == sdk_descriptions(*METRICS)

    regions_world(scenario)


def test_2_12_a_field_that_existed_before_keeps_what_it_has_described_or_not(regions_world):
    """`brightness` existed with a description of its own, `contrast` with none: each keeps what it had; the six the
    run newly registers get the SDK's."""

    async def scenario(r):
        f = await farm(r, (PHOTO, GRADIENT), metadata={PHOTO: {'brightness': 0.4, 'contrast': 2.0}})
        written = await r.call(
            ADMIN,
            'PATCH',
            f'/api/datasets/{f.dataset_id}/fields/brightness/description',
            json={'description': 'Our own brightness, 0 to 1.', 'unit': 'fraction'},
        )
        assert written.is_success, written.text
        await run_through(r, f.dataset_id)
        found = await described(r, f.dataset_id)
        assert found['brightness'] == ('Our own brightness, 0 to 1.', 'fraction'), found
        assert found['contrast'] == (None, None), found
        others = [name for name in METRICS if name not in ('brightness', 'contrast')]
        assert {name: found[name] for name in others} == sdk_descriptions(*others)

    regions_world(scenario)


def test_2_12_a_placeholder_taken_over_and_a_record_that_said_unknown_keep_their_own(regions_world):
    """`entropy` has a placeholder row (no field: what was written about the name, a private flag kept), with a
    description and unit of its own; `saturation`'s record says `unknown`, with none. The run takes both over as
    number fields: entropy keeps its own description and unit, saturation stays without."""

    async def scenario(r):
        f = await farm(r, (PHOTO,))
        await r.database.execute(
            'INSERT INTO dataset_fields (dataset_id, field_name, field_type, origin, description, unit, '
            "values_private) VALUES ($1, 'entropy', 'unknown', 'system', 'Our own words.', 'nats', TRUE)",
            f.dataset_id,
        )
        await unknown_record(r, f.dataset_id, 'saturation')
        await run_through(r, f.dataset_id)
        assert (await records(r, f.dataset_id))['entropy'] == ('number', 'metadata')
        assert (await records(r, f.dataset_id))['saturation'] == ('number', 'metadata')
        found = await described(r, f.dataset_id)
        assert found['entropy'] == ('Our own words.', 'nats'), found
        assert found['saturation'] == (None, None), found

    regions_world(scenario)
