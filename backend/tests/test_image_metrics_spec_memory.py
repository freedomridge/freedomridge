"""Image metrics as a server job (contract g14, first pull request), part eight: short of memory is not "too large"
(contract 10.1, decided), with the `short_of_memory` kind of 10.6. Written from the contract, not from the code; the
world and how a run is run are in test_image_metrics_spec.py.

Two numbers (10.1): the most the runner can have, and free now. The tests set them with the seams `memory_budget`
(both) and `memory_free` (free now alone, again when memory comes back), and the wait for one sample with
`memory_wait` (two minutes in the app). Here the most is 256 MiB (268 MB) and free now 64 MiB (67 MB). The images are
grey PNGs of a flat level whose pixel counts put them where a test needs them, at contract 2.7's 26 bytes a pixel:
- SMALL, 8 x 8: next to nothing, computed;
- MID, 2500 x 2000 (5,000,000 pixels, 130 MB): between the two numbers, so the run waits for memory;
- PAIR, 1500 x 1000 (1,500,000 pixels, 39 MB): fits free now alone, two of them do not (10.1, U4);
- GIANT, a header of 6000 x 5000 (30,000,000 pixels, 780 MB) with its pixel data cut short: over the most;
- BOMB, a header of 20000 x 10000 (200,000,000 pixels, over twice Pillow's MAX_IMAGE_PIXELS), for the one test that
  sets the most above its need (10.17, D).

The rule, as the tests hold it (10.1, 10.6):
- Needs more than the most: too large, at once (no wait). Fits free now: computed. Between the two: not counted; the
  unit ends just before that sample (what it examined before is written and counted; a later sample it had already
  taken is neither written nor counted by it, and ends up counted once); the run gives its slot up and looks again,
  its message naming the sample by its id (never its path) and saying what it needs and what is free; cancelling
  works.
- Memory back within the wait: the sample is computed and the run goes on. The wait run out: the sample is left
  alone and counted `short_of_memory`, never `too_large`, named `{id, filepath, needed, free}` with `pixels` (or
  `bytes`, the object's length, where the wait was for an object's bytes), and the run goes on; each such sample
  waits its own time.
- The clock is kept in the checkpoint: it runs out though every look is made by a runner slot of its own, with a
  handler of its own. A map fit running here holds it: a `jobs` row of kind `map_refit`, running, its lease in the
  future by the database's clock, under a worker that is not a remote one (a remote worker's id is `compute-` and a
  UUID and nothing else; a host here may be named `compute-01`). A remote worker's fit, or a row whose lease has run
  out, does not hold it.
- A sample that fits free now alone but not beside the unit's others waits inside the unit and is computed.

Where the contract leaves a point open, these tests read it this way:
- "Says what it needs and what is free": the message holds the word "free"; the numbers' form is not asserted.
- "Not counted" while it waits: the run's progress counts the samples examined before it (`progress.done`).
- A named `short_of_memory` entry's `free` is free now as the seam set it, and its `needed` lies above that and no
  higher than the most.
- "Still waiting after more than the wait's time" with a fit running: the run has not ended three waits' time after
  its message first named the sample.
"""

import asyncio
import re
import time
from typing import Any, Mapping, Optional, Union
from uuid import UUID, uuid4

from PIL import Image

from backend.tests import image_metrics_seams as seams
from backend.tests import test_image_metrics_spec as spec
from backend.tests.test_image_metrics_spec import (
    UNFINISHED,
    Farm,
    Outcome,
    add_samples,
    asked,
    cancel,
    causes,
    get_overview,
    header_only_png,
    holds_none,
    holds_the_numbers_of,
    job,
    new_dataset,
    ok,
    result_of,
    roots,
    run_out,
    run_through,
    unit_worker,
    upkeep,
)
from backend.tests.test_image_metrics_spec_objects import bucket_farm, path_of, png
from backend.tests.test_regions_spec import Regions

database = spec.database
regions_world = spec.regions_world
pytestmark = spec.pytestmark

MIB = 1024 * 1024
MOST, FREE = 256 * MIB, 64 * MIB
LONG_WAIT = 600.0  # longer than any test runs: a wait that should not happen fails the test's own bound
SMALL, MID, PAIR = (8, 8), (2500, 2000), (1500, 1000)
GIANT = (6000, 5000)
BOMB = (20000, 10000)
Size = Union[tuple[int, int], str]


# --- The world ---


def write_image(path: Any, size: Size, level: int) -> None:
    if size == 'giant':
        path.write_bytes(header_only_png(*GIANT))
    elif size == 'bomb':
        path.write_bytes(header_only_png(*BOMB))
    else:
        assert isinstance(size, tuple)
        Image.new('L', size, level).save(path, format='PNG')


async def memory_farm(
    r: Regions,
    files: Mapping[str, Size],
    *,
    most: int = MOST,
    free: int = FREE,
    wait: float = LONG_WAIT,
) -> Farm:
    """A dataset of local images, added in the order given (so their ids rise in that order), each of the size given
    ('giant' for GIANT, 'bomb' for BOMB); the most `most` (256 MiB), free now `free`, the wait for one sample `wait`."""
    root, _ = roots(r)
    seams.memory_budget(r, most)
    seams.memory_free(r, free)
    seams.memory_wait(r, wait)
    dataset_id = await new_dataset(r, 'memory')
    paths = {}
    for k, (name, size) in enumerate(files.items()):
        write_image(root / name, size, 20 + 30 * k)
        paths[name] = str(root / name)
    sent = [{'filepath': path, 'metadata': {}} for path in paths.values()]
    ids = dict(zip(paths, await add_samples(r, dataset_id, sent)))
    return Farm(dataset_id, ids, paths, root)


def mentions(message: Optional[str], sample_id: int) -> bool:
    return re.search(rf'(?<!\d){sample_id}(?!\d)', message or '') is not None


async def until_waiting_for(r: Regions, worker: Any, job_id: str, f: Farm, name: str) -> dict[str, Any]:
    """Units of the run until its message names the sample `name` (it waits for memory for it); the job as GET
    /api/jobs/{id} shows it then. The run must not end first."""
    deadline = time.monotonic() + 120
    while True:
        shown = await job(r, job_id)
        assert shown['state'] in UNFINISHED, ('the run ended without waiting for memory', shown)
        if mentions(shown['progress']['message'], f.ids[name]):
            return shown
        assert time.monotonic() < deadline, ('the run did not come to wait for memory', shown)
        if not await worker.run_once():
            await asyncio.sleep(0.05)


async def bounded(coroutine: Any, seconds: float) -> Any:
    try:
        return await asyncio.wait_for(coroutine, seconds)
    except asyncio.TimeoutError:
        raise AssertionError(f'the run did not end within {seconds} seconds') from None


def short_entry(found: Outcome, f: Farm, name: str, pixels: int) -> dict[str, Any]:
    """The sample's named short_of_memory entry: {id, filepath, needed, free, pixels}, free as the seam set it, needed
    above it and no higher than the most."""
    entry = found.entry('short_of_memory', f.ids[name])
    assert set(entry) == {'id', 'filepath', 'needed', 'free', 'pixels'}, entry
    assert (entry['filepath'], entry['pixels'], entry['free']) == (f.paths[name], pixels, FREE), entry
    assert FREE < entry['needed'] <= MOST, entry
    return entry


async def map_fit(r: Regions, worker_id: str, lease_seconds: int) -> UUID:
    """A running map fit of another dataset as the jobs table holds one: kind map_refit, state running, under
    `worker_id`, its lease `lease_seconds` from now by the database's clock (in the past when negative)."""
    other = await new_dataset(r, f'fitting-{uuid4().hex[:8]}')
    job_id = uuid4()
    await r.database.execute(
        "INSERT INTO jobs (id, kind, dataset_id, lane, state, started_at, lease_token, lease_expires_at, worker_id) "
        "VALUES ($1, 'map_refit', $2, 'maintenance', 'running', clock_timestamp(), $3, "
        'clock_timestamp() + make_interval(secs => $4), $5)',
        job_id,
        other,
        uuid4(),
        float(lease_seconds),
        worker_id,
    )
    return job_id


async def fit_ends(r: Regions, job_id: UUID) -> None:
    await r.database.execute(
        "UPDATE jobs SET state = 'succeeded', finished_at = clock_timestamp(), lease_token = NULL, "
        'lease_expires_at = NULL WHERE id = $1',
        job_id,
    )


# --- Too large, computed, and between the two ---


def test_10_1_a_sample_that_needs_more_than_the_most_is_too_large_at_once(regions_world):
    """GIANT needs more than the most: too large, reason memory, with its pixels, at once: the wait is made longer
    than the test may take, so a wait would fail it. SMALL is computed."""

    async def scenario(r: Any) -> None:
        f = await memory_farm(r, {'small.png': SMALL, 'giant.png': 'giant'})
        _, found = await bounded(run_through(r, f.dataset_id), 120)
        entry = {'id': f.ids['giant.png'], 'filepath': f.paths['giant.png'], 'pixels': 30_000_000, 'reason': 'memory'}
        assert found.entry('too_large', f.ids['giant.png']) == entry, found.named
        assert (found.too_large, found.short_of_memory, found.computed) == (1, 0, 1), found
        await holds_the_numbers_of(r, f, 'small.png')

    regions_world(scenario)


def test_10_1_a_sample_that_fits_free_now_is_computed(regions_world):
    """MID with free now at 200 MiB, which it fits: computed, with no wait (the wait is longer than the test may
    take)."""

    async def scenario(r: Any) -> None:
        f = await memory_farm(r, {'mid.png': MID}, free=200 * MIB)
        _, found = await bounded(run_through(r, f.dataset_id), 120)
        assert (found.computed, found.short_of_memory, found.too_large) == (1, 0, 0), found
        await holds_the_numbers_of(r, f, 'mid.png')

    regions_world(scenario)


def test_10_1_between_the_two_the_unit_ends_before_the_sample_the_run_waits_and_computes_it_when_memory_comes_back(
    regions_world,
):
    """a.png and b.png (small), mid.png (between the two numbers), c.png and d.png (small), in that order. The run
    comes to wait for mid.png: a and b are written and counted (progress 2), c and d, which a unit reading ahead may
    already have taken, are neither written nor counted, mid holds nothing; the run is unfinished and its message
    names mid.png by its id, never its path or name, and says what is free. Then memory comes back: the run computes
    mid.png and goes on; every sample is computed and counted once."""

    async def scenario(r: Any) -> None:
        names = {'a.png': SMALL, 'b.png': SMALL, 'mid.png': MID, 'c.png': SMALL, 'd.png': SMALL}
        f = await memory_farm(r, names)
        job_id = await asked(r, f.dataset_id)
        worker = unit_worker(r)
        shown = await until_waiting_for(r, worker, job_id, f, 'mid.png')
        message = str(shown['progress']['message'])
        assert f.paths['mid.png'] not in message and 'mid.png' not in message, message
        assert 'free' in message.lower(), message
        assert 'waiting for memory' in message.lower(), message  # 10.17 (B)
        assert shown['progress']['done'] == 2, shown['progress']
        for name in ('a.png', 'b.png'):
            await holds_the_numbers_of(r, f, name)
        for name in ('mid.png', 'c.png', 'd.png'):
            await holds_none(r, f.ids[name])
        seams.memory_free(r, MOST)
        async with upkeep(r):
            assert await run_out(r, worker, job_id) == 'succeeded', await job(r, job_id)
        found = await result_of(r, job_id)
        assert (found.computed, found.short_of_memory, found.too_large, found.counted) == (5, 0, 0, 5), found
        for name in names:
            await holds_the_numbers_of(r, f, name)

    regions_world(scenario)


def test_10_1_a_run_waiting_for_memory_can_be_cancelled(regions_world):
    async def scenario(r: Any) -> None:
        f = await memory_farm(r, {'a.png': SMALL, 'mid.png': MID, 'b.png': SMALL})
        job_id = await asked(r, f.dataset_id)
        worker = unit_worker(r)
        await until_waiting_for(r, worker, job_id, f, 'mid.png')
        await ok(await cancel(r, job_id))
        assert await run_out(r, worker, job_id) == 'cancelled', await job(r, job_id)
        await holds_the_numbers_of(r, f, 'a.png')
        await holds_none(r, f.ids['mid.png'])

    regions_world(scenario)


def test_10_1_when_the_wait_runs_out_each_sample_is_short_of_memory_never_too_large_and_the_run_goes_on(regions_world):
    """a.png, mid-1.png, mid-2.png, b.png, a wait of two seconds. Each of the two between the two numbers waits its
    own time (the run takes at least twice the wait) and is then left alone, counted short of memory, never too large,
    and named with its needed, free and pixels; the run goes on: a and b are computed. Afterwards the two lack the
    numbers (1.2)."""

    async def scenario(r: Any) -> None:
        wait = 2.0
        f = await memory_farm(r, {'a.png': SMALL, 'mid-1.png': MID, 'mid-2.png': MID, 'b.png': SMALL}, wait=wait)
        started = time.monotonic()
        _, found = await bounded(run_through(r, f.dataset_id), 180)
        assert time.monotonic() - started >= 2 * wait, 'one sample was passed over without its own wait'
        assert (found.short_of_memory, found.too_large, found.computed, found.counted) == (2, 0, 2, 4), found
        assert found.could_not_be_read == causes(), found
        for name in ('mid-1.png', 'mid-2.png'):
            short_entry(found, f, name, MID[0] * MID[1])
            await holds_none(r, f.ids[name])
        for name in ('a.png', 'b.png'):
            await holds_the_numbers_of(r, f, name)
        overview = await get_overview(r, f.dataset_id)
        assert (overview.with_numbers, overview.without_numbers) == (2, 2), overview

    regions_world(scenario)


def test_10_1_the_waits_clock_is_kept_in_the_checkpoint_across_units_each_by_a_new_runner_slot(regions_world):
    """A wait of three seconds, and every look of the run made by a runner slot of its own with a handler of its own:
    the wait still runs out (a clock kept in a unit, a slot or a handler would start again with each look and never
    run out), and mid.png is short of memory."""

    async def scenario(r: Any) -> None:
        f = await memory_farm(r, {'a.png': SMALL, 'mid.png': MID}, wait=3.0)
        job_id = await asked(r, f.dataset_id)
        deadline = time.monotonic() + 120
        async with upkeep(r):
            while (await job(r, job_id))['state'] in UNFINISHED:
                assert time.monotonic() < deadline, ('the wait never ran out', await job(r, job_id))
                if not await unit_worker(r).run_once():
                    await asyncio.sleep(0.05)
        found = await result_of(r, job_id)
        assert (found.short_of_memory, found.computed) == (1, 1), found
        short_entry(found, f, 'mid.png', MID[0] * MID[1])

    regions_world(scenario)


# --- A map fit running here holds the clock ---


async def still_waiting_while_the_fit_runs(r: Regions, worker: Any, job_id: str, f: Farm, wait: float) -> None:
    """The run comes to wait for mid.png, and three waits' time later it has not ended and mid.png holds nothing."""
    await until_waiting_for(r, worker, job_id, f, 'mid.png')
    until = time.monotonic() + 3 * wait
    while time.monotonic() < until:
        if not await worker.run_once():
            await asyncio.sleep(0.05)
    shown = await job(r, job_id)
    assert shown['state'] in UNFINISHED, ('the wait ran out while a map fit ran here', shown)
    await holds_none(r, f.ids['mid.png'])


def test_10_1_a_map_fit_running_here_holds_the_clock_until_it_ends(regions_world):
    """A wait of two seconds and a map fit running under a runner here (`spec-host:` and a UUID, its lease an hour
    ahead): mid.png is still waiting three waits' time after the run came to wait for it. The fit ends: the wait then
    runs out, mid.png is short of memory and the run ends."""

    async def scenario(r: Any) -> None:
        wait = 2.0
        f = await memory_farm(r, {'a.png': SMALL, 'mid.png': MID}, wait=wait)
        fit = await map_fit(r, f'spec-host:{uuid4()}', 3600)
        job_id = await asked(r, f.dataset_id)
        worker = unit_worker(r)
        await still_waiting_while_the_fit_runs(r, worker, job_id, f, wait)
        await fit_ends(r, fit)
        async with upkeep(r):
            assert await bounded(run_out(r, worker, job_id), 120) == 'succeeded', await job(r, job_id)
        found = await result_of(r, job_id)
        assert (found.short_of_memory, found.computed) == (1, 1), found

    regions_world(scenario)


def test_10_1_a_map_fit_under_a_runner_whose_host_is_named_compute_01_holds_the_clock(regions_world):
    """A runner here may run on a host named `compute-01`: its id is `compute-01:` and a UUID, not a remote worker's
    (`compute-` and a UUID and nothing else). Its fit holds the clock as any runner's here does."""

    async def scenario(r: Any) -> None:
        wait = 2.0
        f = await memory_farm(r, {'a.png': SMALL, 'mid.png': MID}, wait=wait)
        fit = await map_fit(r, f'compute-01:{uuid4()}', 3600)
        job_id = await asked(r, f.dataset_id)
        worker = unit_worker(r)
        await still_waiting_while_the_fit_runs(r, worker, job_id, f, wait)
        await fit_ends(r, fit)
        async with upkeep(r):
            assert await bounded(run_out(r, worker, job_id), 120) == 'succeeded', await job(r, job_id)
        assert (await result_of(r, job_id)).short_of_memory == 1

    regions_world(scenario)


def test_10_1_a_remote_workers_fit_and_a_fit_whose_lease_ran_out_do_not_hold_the_clock(regions_world):
    """Two running map fits: one under a remote worker (`compute-` and a UUID), its lease an hour ahead; one under a
    runner here whose lease ran out an hour ago (a dead runner's row). Neither holds the clock: the wait of two
    seconds runs out, mid.png is short of memory, and the run ends within the test's bound."""

    async def scenario(r: Any) -> None:
        f = await memory_farm(r, {'a.png': SMALL, 'mid.png': MID}, wait=2.0)
        await map_fit(r, f'compute-{uuid4()}', 3600)
        await map_fit(r, f'spec-host:{uuid4()}', -3600)
        _, found = await bounded(run_through(r, f.dataset_id), 120)
        assert (found.short_of_memory, found.computed) == (1, 1), found
        short_entry(found, f, 'mid.png', MID[0] * MID[1])

    regions_world(scenario)


# --- 10.17 (D): a sample that could never be computed is not waited for ---


def test_10_17_a_sample_over_the_size_guard_by_its_header_is_counted_at_once_and_never_waited_for(regions_world):
    """bomb.png's header shows 20000 x 10000 pixels, over the decoder's size guard (twice Pillow's MAX_IMAGE_PIXELS).
    The most is set at 8 GiB, over its need (5.2 GB at 26 bytes a pixel), and free now at 64 MiB, under it, with a wait
    of two minutes: it is counted could not be read, cause size_guard, at once (the run ends within a minute, well
    inside the wait), never short of memory. The two other images are computed."""

    async def scenario(r: Any) -> None:
        f = await memory_farm(
            r,
            {'a.png': SMALL, 'bomb.png': 'bomb', 'b.png': SMALL},
            most=8 * 1024 * MIB,
            wait=120.0,
        )
        _, found = await bounded(run_through(r, f.dataset_id), 60)
        assert found.could_not_be_read == causes(size_guard=1), found
        assert (found.short_of_memory, found.too_large, found.computed) == (0, 0, 2), found
        entry = {'id': f.ids['bomb.png'], 'filepath': f.paths['bomb.png'], 'cause': 'size_guard'}
        assert found.entry('could_not_be_read', f.ids['bomb.png']) == entry, found.named
        await holds_none(r, f.ids['bomb.png'])
        for name in ('a.png', 'b.png'):
            await holds_the_numbers_of(r, f, name)

    regions_world(scenario)


# --- U4: fits free now alone, not beside the others ---


def test_10_1_a_sample_that_fits_free_now_alone_but_not_beside_the_units_others_waits_in_the_unit_and_is_computed(
    regions_world,
):
    """pair-1.png and pair-2.png fit free now each alone (39 MB of 67 MB), not together: neither is short of memory;
    each waits inside the unit for the other's memory and both are computed, with no wait for memory (the wait is
    longer than the test may take)."""

    async def scenario(r: Any) -> None:
        f = await memory_farm(r, {'pair-1.png': PAIR, 'pair-2.png': PAIR})
        _, found = await bounded(run_through(r, f.dataset_id), 120)
        assert (found.computed, found.short_of_memory, found.too_large) == (2, 0, 0), found
        for name in ('pair-1.png', 'pair-2.png'):
            await holds_the_numbers_of(r, f, name)

    regions_world(scenario)


# --- 10.6: an object's bytes waited for ---


def test_10_6_an_object_whose_bytes_are_between_the_two_numbers_is_short_of_memory_named_with_bytes(regions_world):
    """An object 48 MiB long: twice its length (96 MiB) is over free now and within the most, so the run waits for its
    bytes, reading no header; when the wait of two seconds runs out it is short of memory, named with `needed`, `free`
    and its length as `bytes` in place of `pixels`."""

    async def scenario(r: Any) -> None:
        length = 48 * MIB
        f, _ = await bucket_farm(r, {'long.png': png(length=length), 'small.png': png()}, budget=MOST)
        seams.memory_free(r, FREE)
        seams.memory_wait(r, 2.0)
        _, found = await bounded(run_through(r, f.dataset_id), 180)
        assert (found.short_of_memory, found.computed, found.too_large) == (1, 1, 0), found
        entry = found.entry('short_of_memory', f.ids['long.png'])
        assert set(entry) == {'id', 'filepath', 'needed', 'free', 'bytes'}, entry
        assert (entry['filepath'], entry['bytes'], entry['free']) == (path_of('long.png'), length, FREE), entry
        assert FREE < entry['needed'] <= MOST, entry
        await holds_none(r, f.ids['long.png'])

    regions_world(scenario)
