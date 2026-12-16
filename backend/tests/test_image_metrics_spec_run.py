"""Image metrics as a server job (contract g14, first pull request), part three: what a run does with each of its
samples and what it says (rules 2.1 to 2.5, 2.7, 2.9, 2.10, and "compute again for all"). Written from the contract,
not from the code; the world, the test dataset (`farm`) and how a run is run are in test_image_metrics_spec.py.

How a write is made to come between a unit's read and its write (2.4, "made on cue"): the test's own transaction
writes the sample's row and is kept open; the unit, which reads the row as it was (the write is not committed),
waits for that row when it writes it (or when it reads it, if it locks what it reads), seen through
`pg_blocking_pids` as the suite's lock tests see a wait; then the test commits, and the unit writes. A sample deleted
between the unit's read and its write is made the same way. If the unit took no lock on the row before it ended, the
test commits then and the run goes on: the outcome asked for is the same either way.

As section 9 pins it (the result is read by test_image_metrics_spec.read_result, which checks its shape):
- 9.2: each of the run's samples counts in one kind, the first that applies of gone, too large, could not be read,
  not an image, holds something else, computed, had the numbers; the counts add up to the run's samples, which is the
  progress's total from the request on ("0 of total" before the first unit); `gone` is net (never below 0, and 0
  when a restore brings samples back, the total then being what the units found); `named` lists the twenty lowest
  ids of each kind, with `pixels` and `reason` (10.6), `cause` and `keys`; `ranges` is `ready`.
- 9.3: the causes `missing`, `refused`, `remote_path`, `not_allowed` (a local path outside the data root or climbing
  out of it), `size_guard`, `undecodable` (a file that opens and will not decode, whatever the kind; an image or
  object Pillow cannot open); an `unknown` sample Pillow cannot open is not an image; too large is judged before the
  size guard.
- 9.4: with `recompute` a key that holds something else is written over, and the sample counts as computed.
- 10.5: what a key holds is judged from the stored value alone: a JSON number under a record with no type yet is a
  number.

Where the contract leaves a point open, these tests read it this way:
- Progress is read from GET /api/jobs/{id} as `progress.done` of `progress.total`: done never goes back nor past the
  total, a unit of one sample adds at most one, and the run ends with done equal to the total. No progress message
  holds a sample's path or file name.
"""

import asyncio
import time
from typing import Any

import pytest
from PIL import Image

from backend.tests import image_metrics_seams as seams
from backend.tests import test_image_metrics_spec as spec
from backend.tests.test_access_rule_spec import ADMIN, OTHER_ADMIN, POWER
from backend.tests.test_image_metrics_spec import (
    CAR,
    CLIP,
    EVERY,
    FLAT,
    FOUR,
    GRADIENT,
    HUGE,
    HUGE_SIZE,
    LOST,
    METRICS,
    NOTES,
    OUTSIDE,
    PHOTO,
    REMOTE,
    RUN_KINDS,
    SCAN,
    UNFINISHED,
    UNREAD,
    VOICE,
    Farm,
    add_image,
    add_samples,
    asked,
    cancel,
    causes,
    expected_metrics,
    farm,
    flat_known_values,
    header_only_png,
    holds_none,
    holds_the_numbers_of,
    job,
    lowest,
    ok,
    records,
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
from backend.tests.test_write_keeps_type_spec import plant

database = spec.database
regions_world = spec.regions_world
pytestmark = spec.pytestmark


BRIGHTNESS_ON_CUE = """UPDATE samples SET metadata = metadata || '{"brightness": 0.25}'::jsonb WHERE id = $1"""


async def progress(r: Regions, job_id: str) -> tuple[int, Any]:
    shown = (await job(r, job_id))['progress']
    return shown['done'], shown['total']


async def until_computed(r: Regions, worker: Any, job_id: str, sample_id: int, *, units: int = 20) -> None:
    """Units of the run (one sample each) until the sample holds numbers."""
    for _ in range(units):
        if await stored(r, sample_id):
            return
        await unit(r, worker, job_id)
    assert await stored(r, sample_id), f'sample {sample_id} was not computed within {units} units'


async def blocking(r: Regions, pid: int, task: asyncio.Task, *, seconds: float = 60) -> bool:
    """Until a session waits for a lock the session `pid` holds (True), or the unit in `task` has ended (False)."""
    deadline = time.monotonic() + seconds
    query = 'SELECT count(*) FROM pg_stat_activity WHERE $1 = ANY(pg_blocking_pids(pid))'
    while not task.done():
        if await r.database.fetchval(query, pid):
            return True
        assert time.monotonic() < deadline, 'the unit neither waited for the held row nor ended'
        await asyncio.sleep(0.01)
    return False


async def on_cue(r: Regions, worker: Any, job_id: str, sql: str, *args: Any) -> bool:
    """One unit of the run, with `sql` (a write of a sample's row) made in a transaction of the test's own. If the unit
    waits for that row (it is the unit of that sample, between its read and its write), the write is committed then
    and True returned; if the unit ends without waiting for it (another sample's unit), the write is rolled back and
    False returned."""
    async with r.database.pool.acquire() as connection:
        transaction = connection.transaction()
        await transaction.start()
        used = False
        try:
            await connection.execute(sql, *args)
            pid = await connection.fetchval('SELECT pg_backend_pid()')
            task = asyncio.create_task(worker.run_once())
            used = await blocking(r, pid, task)
        finally:
            if used:
                await transaction.commit()
            else:
                await transaction.rollback()
    assert await asyncio.wait_for(task, 120), 'no run to claim'
    return used


async def cue_in_its_unit(r: Regions, worker: Any, job_id: str, sql: str, *args: Any, units: int = 20) -> None:
    """Units of the run until one waits for the row `sql` writes, the write committed while it waits."""
    for _ in range(units):
        assert await state(r, job_id) in UNFINISHED, 'the run ended and no unit waited for the held row'
        if await on_cue(r, worker, job_id, sql, *args):
            return
    pytest.fail(f'no unit waited for the held row within {units} units')


# --- 2.1, 2.2, 2.5, 2.7: what a default run does with each sample ---


def test_2_2_a_default_run_computes_images_objects_and_unknowns_each_from_its_own_file_and_leaves_the_rest(
    regions_world,
):
    """2.1, 2.2, 2.5, 2.7 and 3.1 over the section 8 dataset: photo.png, gradient.png, the object car.png (its own crop
    file) and scan.tif (unknown) hold the eight numbers of their own files, as the SDK's one function gives them,
    exactly; the flat photo's are the known values; the video and the audio file (whose files hold images) hold none,
    nor does any sample the run left alone. The eight are number fields afterwards."""

    async def scenario(r):
        f = await farm(r)
        _, found = await run_through(r, f.dataset_id)
        for name in FOUR:
            await holds_the_numbers_of(r, f, name)
        photo = await stored(r, f.ids[PHOTO])
        for key, value in flat_known_values(FLAT[PHOTO]).items():
            assert photo[key] == value, (key, photo[key], value)
        assert photo['saturation'] == 191.0  # (200 - 50) / 200 * 255 = 191.25, per pixel as an integer
        with Image.open(f.file(PHOTO)) as image:
            assert photo['entropy'] == image.entropy()
        assert await stored(r, f.ids[CAR]) != photo, "the object holds its image's numbers, not its own crop's"
        for name in (CLIP, VOICE, NOTES, HUGE, *UNREAD):
            await holds_none(r, f.ids[name])
        assert await records(r, f.dataset_id) == dict.fromkeys(METRICS, ('number', 'metadata'))
        assert found.computed == len(FOUR), found

    regions_world(scenario)


def test_2_9_the_result_counts_every_kind_and_names_each_sample_left_alone_by_id_and_filepath(regions_world):
    """2.9 and 9.2 over the section 8 dataset: computed 4; not an image 1 (notes.txt); too large 1 (huge.png, its
    4000 x 3000 pixels); could not be read 3 by cause (lost.png missing, the http path remote_path, outside.png
    not_allowed); gone 0; video or audio 2; ranges ready. Each sample left alone is named by id and filepath in its
    kind. The counts add up to the run's nine samples. One sample's failure did not fail the run."""

    async def scenario(r):
        f = await farm(r)
        _, found = await run_through(r, f.dataset_id)
        assert (found.computed, found.had_numbers, found.holds_something_else) == (4, 0, 0), found
        assert (found.not_an_image, found.too_large, found.gone, found.video_or_audio) == (1, 1, 0, 2), found
        assert found.could_not_be_read == causes(missing=1, remote_path=1, not_allowed=1), found
        assert found.counted == len(RUN_KINDS) and found.ranges == 'ready', found
        assert found.named_as('not_an_image') == f.named(NOTES), found.named
        assert found.named_as('too_large') == f.named(HUGE), found.named
        huge = found.entry('too_large', f.ids[HUGE])  # judged from its header: reason memory (10.6)
        assert (huge['pixels'], huge['reason']) == (HUGE_SIZE[0] * HUGE_SIZE[1], 'memory'), huge
        assert found.named_as('could_not_be_read') == f.named(*UNREAD), found.named
        cause = {name: found.entry('could_not_be_read', f.ids[name])['cause'] for name in UNREAD}
        assert cause == {LOST: 'missing', REMOTE: 'remote_path', OUTSIDE: 'not_allowed'}, cause
        assert found.named['holds_something_else'] == [], found.named

    regions_world(scenario)


def test_2_9_progress_is_samples_examined_of_samples_to_examine_and_no_message_holds_a_path(regions_world):
    """Progress reads "0 of 9" as soon as the run is asked for (9.2), then grows one examined sample at a time to 9
    of 9; no message names a path."""

    async def scenario(r):
        f = await farm(r)
        seams.one_sample_a_unit(r)
        job_id = await asked(r, f.dataset_id)
        assert await progress(r, job_id) == (0, len(RUN_KINDS))  # 9.2: the total from the request on
        worker = unit_worker(r)
        trail: list[tuple[int, Any, Any]] = []
        names = [path for path in f.paths.values()] + list(EVERY)
        async with upkeep(r):
            deadline = time.monotonic() + 180
            while await state(r, job_id) in UNFINISHED:
                assert time.monotonic() < deadline, await job(r, job_id)
                if not await worker.run_once():
                    await asyncio.sleep(0.05)
                    continue
                shown = (await job(r, job_id))['progress']
                trail.append((shown['done'], shown['total'], shown['message']))
        final = (await job(r, job_id))['progress']
        trail.append((final['done'], final['total'], final['message']))
        assert all(total == len(RUN_KINDS) for _, total, _ in trail), trail
        dones = [done for done, _, _ in trail]
        assert dones == sorted(dones) and all(0 <= done <= len(RUN_KINDS) for done in dones), trail
        assert all(later - earlier <= 1 for earlier, later in zip(dones, dones[1:])), trail
        assert dones[-1] == len(RUN_KINDS), trail
        for _, _, message in trail:
            assert not any(name in str(message or '') for name in names), message

    regions_world(scenario)


def test_2_9_with_more_than_twenty_of_a_kind_the_result_names_twenty(regions_world):
    """25 images whose files are missing: could not be read 25 (missing), and named the twenty with the lowest ids,
    exactly twenty, each with its filepath and cause."""

    async def scenario(r):
        f = await farm(r, (PHOTO,))
        lost = [str(f.root / f'missing-{k:02d}.png') for k in range(25)]
        ids = await add_samples(r, f.dataset_id, [{'filepath': path, 'metadata': {}} for path in lost])
        _, found = await run_through(r, f.dataset_id)
        assert found.could_not_be_read == causes(missing=25), found
        paths = dict(zip(ids, lost))
        assert found.named_as('could_not_be_read') == {(sample_id, paths[sample_id]) for sample_id in lowest(ids)}
        assert {entry['cause'] for entry in found.named['could_not_be_read']} == {'missing'}

    regions_world(scenario)


def test_2_9_the_samples_it_could_not_compute_are_the_ones_that_lack_brightness(regions_world):
    """Afterwards, `brightness is null` finds exactly the samples the run left alone, the video and the audio file
    among them."""

    async def scenario(r):
        f = await farm(r)
        await run_through(r, f.dataset_id)
        node = {'field': 'brightness', 'operator': 'is_null', 'value': None}
        body = await ok(await post(r, f'/api/datasets/{f.dataset_id}/samples/query', {'filters': node, 'limit': 100}))
        assert {item['id'] for item in body['items']} == {f.ids[name] for name in EVERY if name not in FOUR}, body

    regions_world(scenario)


@pytest.mark.parametrize(('budget', 'kind'), [(1 << 40, 'size_guard'), (spec.SMALL_BUDGET, 'too_large')])
def test_9_3_an_image_over_pillows_size_guard_is_size_guard_and_over_the_budget_too_large_first(
    regions_world,
    budget,
    kind,
):
    """An image whose header says 20000 x 10000 pixels, above twice Pillow's MAX_IMAGE_PIXELS: with a budget large
    enough for it, it could not be read, cause size_guard; with the small budget, which it is also over, it is too
    large (judged first), with its pixels and the reason `memory` (10.6)."""

    async def scenario(r):
        f = await farm(r, (PHOTO,), budget=budget)
        bomb = f.root / 'bomb.png'
        bomb.write_bytes(header_only_png(20000, 10000))
        [bomb_id] = await add_samples(r, f.dataset_id, [{'filepath': str(bomb), 'metadata': {}}])
        _, found = await run_through(r, f.dataset_id)
        if kind == 'size_guard':
            assert found.could_not_be_read == causes(size_guard=1) and found.too_large == 0, found
            assert found.entry('could_not_be_read', bomb_id) == {'id': bomb_id, 'filepath': str(bomb), 'cause': kind}
        else:
            assert found.too_large == 1 and found.could_not_be_read == causes(), found
            entry = {'id': bomb_id, 'filepath': str(bomb), 'pixels': 20000 * 10000, 'reason': 'memory'}
            assert found.entry('too_large', bomb_id) == entry, found.named
        await holds_none(r, bomb_id)
        await holds_the_numbers_of(r, f, PHOTO)

    regions_world(scenario)


def test_9_3_not_an_image_and_undecodable(regions_world):
    """An `unknown` sample whose file Pillow cannot open (notes.txt) is not an image. A file Pillow opens and cannot
    decode is undecodable whatever its kind (cut.png, an image; cut.dat, `unknown`, holding the same bytes); so is an
    image sample whose file Pillow cannot open (fake.png, holding text)."""

    async def scenario(r):
        f = await farm(r, (PHOTO, NOTES))
        cut, cut_dat, fake = f.root / 'cut.png', f.root / 'cut.dat', f.root / 'fake.png'
        cut.write_bytes(header_only_png(64, 48))
        cut_dat.write_bytes(header_only_png(64, 48))
        fake.write_text('not a picture')
        sent = [{'filepath': str(path), 'metadata': {}} for path in (cut, cut_dat, fake)]
        ids = dict(zip(('cut', 'cut_dat', 'fake'), await add_samples(r, f.dataset_id, sent)))
        kinds = await r.database.fetch('SELECT id, media_type FROM samples WHERE id = ANY($1)', list(ids.values()))
        assert {row['id']: row['media_type'] for row in kinds} == {
            ids['cut']: 'image',
            ids['cut_dat']: 'unknown',
            ids['fake']: 'image',
        }
        _, found = await run_through(r, f.dataset_id)
        assert (found.computed, found.not_an_image) == (1, 1), found
        assert found.could_not_be_read == causes(undecodable=3), found
        assert found.named_as('not_an_image') == f.named(NOTES), found.named
        assert {entry['id'] for entry in found.named['could_not_be_read']} == set(ids.values()), found.named
        for sample_id in ids.values():
            await holds_none(r, sample_id)

    regions_world(scenario)


# --- 2.2: a key holding something else; a sample with nothing missing ---


def test_2_2_a_key_holding_a_text_is_left_its_other_keys_computed_and_the_sample_counted_and_named_every_run(
    regions_world,
):
    """`brightness` is a number field; the photo's holds the text "bright" (planted, as an older write left it). The
    run leaves it, writes the other seven, and counts the photo as holding something else (9.2: that kind comes before
    computed), named with its key. A second run, its file now gone, does not read it (nothing is missing) and counts
    and names it again."""

    async def scenario(r):
        f = await farm(r, (PHOTO, GRADIENT), metadata={GRADIENT: {'brightness': 40.0}})
        await plant(r, f.ids[PHOTO], 'brightness', 'bright')
        _, found = await run_through(r, f.dataset_id)
        photo = await stored(r, f.ids[PHOTO])
        expected = expected_metrics(f.file(PHOTO))
        assert photo['brightness'] == 'bright', photo
        assert {key: photo[key] for key in METRICS if key != 'brightness'} == {
            key: expected[key] for key in METRICS if key != 'brightness'
        }
        assert (found.holds_something_else, found.computed) == (1, 1), found
        assert found.named_as('holds_something_else') == f.named(PHOTO), found.named
        assert found.entry('holds_something_else', f.ids[PHOTO])['keys'] == ['brightness'], found.named
        f.file(PHOTO).unlink()
        _, again = await run_through(r, f.dataset_id)
        assert (again.holds_something_else, again.had_numbers, again.computed, again.unread) == (1, 1, 0, 0), again
        assert again.entry('holds_something_else', f.ids[PHOTO])['keys'] == ['brightness'], again.named
        assert (await stored(r, f.ids[PHOTO]))['brightness'] == 'bright'

    regions_world(scenario)


def test_10_5_a_number_under_a_record_with_no_type_yet_is_a_number_kept_and_its_sample_computed(regions_world):
    """What a key holds is judged from the stored value alone (10.5): `contrast`'s record says `unknown` (no type yet)
    and the photo holds the number 7 there (planted), lacking the other seven. The run is asked for (1.3: no type yet
    is fine); the photo keeps its 7, gets the other seven computed and counts as computed, as the gradient does; the
    record is a number field afterwards."""

    async def scenario(r):
        f = await farm(r, (PHOTO, GRADIENT))
        await unknown_record(r, f.dataset_id, 'contrast')
        await plant(r, f.ids[PHOTO], 'contrast', 7)
        _, found = await run_through(r, f.dataset_id)
        photo = await stored(r, f.ids[PHOTO])
        expected = expected_metrics(f.file(PHOTO))
        assert photo == {**expected, 'contrast': 7}, photo
        await holds_the_numbers_of(r, f, GRADIENT)
        assert (found.holds_something_else, found.computed) == (0, 2), found
        assert found.named['holds_something_else'] == [], found.named
        assert (await records(r, f.dataset_id))['contrast'] == ('number', 'metadata')

    regions_world(scenario)


def test_2_2_a_sample_with_nothing_missing_is_not_read(regions_world):
    """Two samples whose files are missing: one has the eight numbers (had the numbers), one seven numbers and a text
    (something else, no key missing). Neither is read, so neither counts as could not be read; their keys stay."""

    async def scenario(r):
        eight = dict.fromkeys(METRICS, 2.5)
        f = await farm(r, (PHOTO, GRADIENT), metadata={PHOTO: eight, GRADIENT: eight})
        await plant(r, f.ids[GRADIENT], 'entropy', 'n/a')
        f.file(PHOTO).unlink()
        f.file(GRADIENT).unlink()
        job_id, found = await run_through(r, f.dataset_id)
        assert (found.had_numbers, found.holds_something_else, found.computed, found.unread) == (1, 1, 0, 0), found
        assert found.entry('holds_something_else', f.ids[GRADIENT])['keys'] == ['entropy'], found.named
        assert await progress(r, job_id) == (2, 2)  # 9.2: examined, not read, they count in the total
        assert await stored(r, f.ids[PHOTO]) == eight
        assert await stored(r, f.ids[GRADIENT]) == {**eight, 'entropy': 'n/a'}

    regions_world(scenario)


def test_9_2_a_sample_holding_something_else_whose_file_could_not_be_read_counts_as_that_and_is_named_with_keys(
    regions_world,
):
    """lost.png's brightness holds a text and its other keys are missing; its file is missing: it counts as could not
    be read (that kind comes first), named there with its cause and with `keys`."""

    async def scenario(r):
        f = await farm(r, (PHOTO, LOST), metadata={PHOTO: {'brightness': 40.0}})
        await plant(r, f.ids[LOST], 'brightness', 'bright')
        _, found = await run_through(r, f.dataset_id)
        assert (found.holds_something_else, found.computed) == (0, 1), found
        assert found.could_not_be_read == causes(missing=1), found
        entry = found.entry('could_not_be_read', f.ids[LOST])
        assert entry == {'id': f.ids[LOST], 'filepath': f.paths[LOST], 'cause': 'missing', 'keys': ['brightness']}
        assert await stored(r, f.ids[LOST]) == {'brightness': 'bright'}

    regions_world(scenario)


# --- 2.4: the default writes only what is missing when it writes ---


def test_2_4_on_cue_a_value_written_between_a_units_read_and_its_write_stays(regions_world):
    """The photo lacks the eight when its unit reads it; before the unit writes, a brightness of 0.25 is written to it
    (committed on cue). The unit writes the seven still missing and leaves brightness 0.25."""

    async def scenario(r):
        f = await farm(r, (PHOTO, GRADIENT))
        seams.one_sample_a_unit(r)
        job_id = await asked(r, f.dataset_id)
        worker = unit_worker(r)
        await cue_in_its_unit(r, worker, job_id, BRIGHTNESS_ON_CUE, f.ids[PHOTO])
        async with upkeep(r):
            assert await run_out(r, worker, job_id) == 'succeeded'
        photo = await stored(r, f.ids[PHOTO])
        expected = expected_metrics(f.file(PHOTO))
        assert photo == {**expected, 'brightness': 0.25}, photo
        await holds_the_numbers_of(r, f, GRADIENT)

    regions_world(scenario)


def test_2_4_on_cue_with_compute_again_for_all_every_one_of_the_eight_is_written(regions_world):
    """The same moment with `recompute`: all eight are written, whatever is stored, the brightness written on cue
    included."""

    async def scenario(r):
        f = await farm(r, (PHOTO, GRADIENT))
        seams.one_sample_a_unit(r)
        job_id = await asked(r, f.dataset_id, recompute=True)
        worker = unit_worker(r)
        await cue_in_its_unit(r, worker, job_id, BRIGHTNESS_ON_CUE, f.ids[PHOTO])
        async with upkeep(r):
            assert await run_out(r, worker, job_id) == 'succeeded'
        await holds_the_numbers_of(r, f, PHOTO)

    regions_world(scenario)


def test_2_2_compute_again_for_all_reads_and_overwrites_samples_that_had_the_numbers(regions_world):
    """ "Compute again for all" overwrites what is there, computed or typed: the photo's eight planted numbers and the
    gradient's typed brightness are replaced by its files' numbers; the scan's brightness, a text, is written over too
    and the scan counts as computed (9.4). A sample with numbers whose file is missing is read, could not be read, and
    keeps its numbers."""

    async def scenario(r):
        eight = dict.fromkeys(METRICS, 9.0)
        sent = {PHOTO: eight, GRADIENT: {'brightness': 0.5}, LOST: eight}
        f = await farm(r, (PHOTO, GRADIENT, SCAN, LOST), metadata=sent)
        await plant(r, f.ids[SCAN], 'brightness', 'bright')
        _, found = await run_through(r, f.dataset_id, recompute=True)
        for name in (PHOTO, GRADIENT, SCAN):
            await holds_the_numbers_of(r, f, name)
        assert await stored(r, f.ids[LOST]) == eight
        assert (found.computed, found.had_numbers, found.holds_something_else) == (3, 0, 0), found
        assert found.could_not_be_read == causes(missing=1), found

    regions_world(scenario)


# --- 2.2 gone, 2.1 a sample added after the run was asked for ---


def test_2_2_on_cue_a_sample_deleted_between_a_units_read_and_its_write_is_gone_and_nothing_is_written(regions_world):
    async def scenario(r):
        f = await farm(r, (PHOTO, GRADIENT))
        seams.one_sample_a_unit(r)
        job_id = await asked(r, f.dataset_id)
        worker = unit_worker(r)
        await cue_in_its_unit(r, worker, job_id, 'DELETE FROM samples WHERE id = $1', f.ids[PHOTO])
        assert await r.database.fetchval('SELECT count(*) FROM samples WHERE id = $1', f.ids[PHOTO]) == 0
        async with upkeep(r):
            assert await run_out(r, worker, job_id) == 'succeeded'
        found = await result_of(r, job_id)
        assert (found.gone, found.computed) == (1, 1), found
        await holds_the_numbers_of(r, f, GRADIENT)

    regions_world(scenario)


def test_2_1_a_sample_deleted_and_one_added_mid_run(regions_world):
    """After the photo's unit, the gradient is deleted (through the API) and a new image added: the gradient is gone
    (nothing written, counted), the new image is not this run's (it lacks the numbers), the rest is computed. The next
    run takes the new image."""

    async def scenario(r):
        f = await farm(r, FOUR)
        seams.one_sample_a_unit(r)
        job_id = await asked(r, f.dataset_id)
        worker = unit_worker(r)
        await until_computed(r, worker, job_id, f.ids[PHOTO])
        assert await stored(r, f.ids[GRADIENT]) == {}, 'the gradient was computed before it could be deleted mid-run'
        deleted = await r.call(ADMIN, 'DELETE', f'/api/datasets/{f.dataset_id}/samples/{f.ids[GRADIENT]}')
        assert deleted.is_success, deleted.text
        late = await add_image(r, f, 'late.png')
        # The delete leaves a note, so a statistics pass queues a field kinds check the next waits behind (g22 rule 2).
        async with upkeep(r, field_kinds_too=True):
            assert await run_out(r, worker, job_id) == 'succeeded'
            found = await result_of(r, job_id)
            assert (found.computed, found.gone) == (3, 1), found
            await holds_none(r, late)
            for name in (PHOTO, CAR, SCAN):
                await holds_the_numbers_of(r, f, name)
            second = await asked(r, f.dataset_id)
            assert await run_out(r, worker, second) == 'succeeded'
        assert (await result_of(r, second)).computed == 1
        await holds_the_numbers_of(r, f, 'late.png')

    regions_world(scenario)


def test_2_1_a_video_or_audio_file_is_never_read_even_when_it_holds_an_image(regions_world):
    """Which samples are read is decided by media_type before any file is opened: the video and the audio file, whose
    files hold PNG images, hold no numbers afterwards and are counted as video or audio only."""

    async def scenario(r):
        f = await farm(r, (PHOTO, CLIP, VOICE))
        _, found = await run_through(r, f.dataset_id)
        await holds_none(r, f.ids[CLIP])
        await holds_none(r, f.ids[VOICE])
        assert (found.computed, found.video_or_audio, found.counted) == (1, 2, 1), found

    regions_world(scenario)


def test_9_2_samples_deleted_and_brought_back_by_a_restore_mid_run_keep_the_counts_adding_up(regions_world):
    """A version of the four samples is made; scan.tif is deleted; a run is asked for (its samples: three, "0 of 3").
    After the photo's unit the version is restored with its deleted samples, so scan.tif comes back under its old id
    and the units find four. The progress never passes its total, the run ends with done equal to it, and the result's
    counts add up to that total, `gone` 0."""

    async def scenario(r):
        f = await farm(r, FOUR)
        version = await ok(await post(r, f'/api/datasets/{f.dataset_id}/versions', {'name': 'all four'}))
        deleted = await r.call(ADMIN, 'DELETE', f'/api/datasets/{f.dataset_id}/samples/{f.ids[SCAN]}')
        assert deleted.is_success, deleted.text
        seams.one_sample_a_unit(r)
        job_id = await asked(r, f.dataset_id)
        trail = [await progress(r, job_id)]
        assert trail[0] == (0, 3), trail
        worker = unit_worker(r)
        await until_computed(r, worker, job_id, f.ids[PHOTO])
        trail.append(await progress(r, job_id))
        restore = f"/api/datasets/{f.dataset_id}/versions/{version['id']}/revert?restore_deleted=true"
        restored = await post(r, restore, {})
        assert restored.is_success, restored.text
        assert await r.database.fetchval('SELECT count(*) FROM samples WHERE id = $1', f.ids[SCAN]) == 1
        async with upkeep(r):
            deadline = time.monotonic() + 180
            while await state(r, job_id) in UNFINISHED:
                assert time.monotonic() < deadline, await job(r, job_id)
                if await worker.run_once():
                    trail.append(await progress(r, job_id))
                else:
                    await asyncio.sleep(0.05)
        final = await progress(r, job_id)
        trail.append(final)
        assert all(done <= total for done, total in trail), trail
        assert final[0] == final[1] == 4, trail
        found = await result_of(r, job_id)
        assert found.counted == final[1] and found.gone == 0, found

    regions_world(scenario)


# --- 2.5: it reads the file the page shows ---


def test_2_5_the_run_reads_the_file_the_media_route_serves_and_refuses_what_it_refuses(regions_world):
    """For each sample the media route's answer stays as today (a local file under the data root: 200 with its bytes;
    a missing file: 404; a path outside the data root, absolute or by `..`: 403; an http path: a redirect, never
    fetched) and the run agrees: it computes the file the route serves and leaves the others, could not be read."""

    async def scenario(r):
        f = await farm(r, (PHOTO, LOST, REMOTE, OUTSIDE))
        sneaky = f.root / '..' / 'elsewhere' / 'sneaky.png'
        Image.new('RGB', (8, 8), (1, 2, 3)).save(sneaky.resolve(), format='PNG')
        [sneaky_id] = await add_samples(r, f.dataset_id, [{'filepath': str(sneaky), 'metadata': {}}])

        async def media(sample_id: int) -> Any:
            return await r.call(ADMIN, 'GET', f'/api/samples/{sample_id}/media', follow_redirects=False)

        served = await media(f.ids[PHOTO])
        assert served.status_code == 200 and served.content == f.file(PHOTO).read_bytes()
        assert (await media(f.ids[LOST])).status_code == 404
        assert (await media(f.ids[OUTSIDE])).status_code == 403
        assert (await media(sneaky_id)).status_code == 403
        assert (await media(f.ids[REMOTE])).status_code in (302, 307)
        _, found = await run_through(r, f.dataset_id)
        await holds_the_numbers_of(r, f, PHOTO)
        for sample_id in (f.ids[LOST], f.ids[OUTSIDE], f.ids[REMOTE], sneaky_id):
            await holds_none(r, sample_id)
        assert found.computed == 1, found
        assert found.could_not_be_read == causes(missing=1, remote_path=1, not_allowed=2), found

    regions_world(scenario)


# --- 2.10: cancel and starting again ---


def test_2_10_a_run_cancelled_stops_at_the_next_unit_keeps_what_it_wrote_and_a_new_run_goes_on_from_there(
    regions_world,
):
    """After the photo's unit the run is cancelled: it ends cancelled with no further unit's writes, the photo keeps
    its numbers. The photo's file is then removed; a new run with the default computes the other three and leaves the
    photo, which had the numbers, unread."""

    async def scenario(r):
        f = await farm(r, FOUR)
        seams.one_sample_a_unit(r)
        job_id = await asked(r, f.dataset_id)
        worker = unit_worker(r)
        await until_computed(r, worker, job_id, f.ids[PHOTO])
        assert await stored(r, f.ids[GRADIENT]) == {}
        await ok(await cancel(r, job_id))
        assert await run_out(r, worker, job_id) == 'cancelled'
        await holds_the_numbers_of(r, f, PHOTO)
        for name in (GRADIENT, SCAN, CAR):
            await holds_none(r, f.ids[name])
        f.file(PHOTO).unlink()
        _, found = await run_through(r, f.dataset_id)
        assert (found.had_numbers, found.computed, found.unread) == (1, 3, 0), found
        for name in (GRADIENT, SCAN, CAR):
            await holds_the_numbers_of(r, f, name)

    regions_world(scenario)


def test_2_10_a_run_another_runner_takes_up_goes_on_to_its_end(regions_world):
    """A run given back after a unit is taken up by another runner slot (a runner started again) and ends with every
    sample computed once."""

    async def scenario(r):
        f = await farm(r, FOUR)
        seams.one_sample_a_unit(r)
        job_id = await asked(r, f.dataset_id)
        await until_computed(r, unit_worker(r), job_id, f.ids[PHOTO])
        async with upkeep(r):
            assert await run_out(r, unit_worker(r), job_id) == 'succeeded'
        found = await result_of(r, job_id)
        assert found.computed == len(FOUR) and found.counted == len(FOUR), found

    regions_world(scenario)


@pytest.mark.parametrize('recompute', [False, True])
def test_2_9_the_result_is_read_by_its_submitter_and_administrators(regions_world, recompute):
    """The result may hold paths: it is shown to who asked for the run and to administrators (GET /api/jobs/{id}),
    and not to another user of the dataset."""

    async def scenario(r):
        f = await farm(r, (PHOTO, LOST))
        job_id, found = await run_through(r, f.dataset_id, recompute=recompute)
        assert found.computed == 1
        assert (await job(r, job_id))['result'] is not None
        other_admin = await job(r, job_id, OTHER_ADMIN)
        assert other_admin['result'] is not None, other_admin
        await r.share(f.dataset_id, POWER, 'edit')
        assert (await job(r, job_id, POWER)).get('result') is None

    regions_world(scenario)


def test_2_2_the_object_and_the_unknown_sample_are_a_runs_kinds(regions_world):
    """An object row and a .tif (`unknown`) are computed from their own files; their image has numbers of its own."""

    async def scenario(r):
        f: Farm = await farm(r, (PHOTO, CAR, SCAN))
        await run_through(r, f.dataset_id)
        for name in (PHOTO, CAR, SCAN):
            await holds_the_numbers_of(r, f, name)
        media = await r.database.fetch('SELECT id, media_type FROM samples WHERE dataset_id = $1', f.dataset_id)
        assert {row['id']: row['media_type'] for row in media} == {
            f.ids[PHOTO]: 'image',
            f.ids[CAR]: 'object',
            f.ids[SCAN]: 'unknown',
        }

    regions_world(scenario)
