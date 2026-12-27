"""Image metrics as a server job (contract g14, first pull request), part seven: reading objects from storage. An
object's bytes are admitted before they are read (contract 10.2, with 10.11: one number, the budget
`memory_budget` sets, until 10.1 is decided), and a read that outlasts a unit is covered as computing is (10.10).
Written from the contract, not from the code; the world and how a run is run are in test_image_metrics_spec.py.

The objects are `s3://spec-bucket/<key>` samples read from a stand-in object store (image_metrics_seams.object_store),
which answers an object's length before its body, records every body read and the most objects whose bytes the run
held at once, and can make one object's body arrive late. The images are PNGs of a flat colour, made as long as a test
needs by a private ancillary chunk of padding that Pillow passes over: their length (what 10.2 counts twice) and their
pixels (what 2.7 counts at 26 bytes each) are chosen apart.

The rule, as the tests hold it:
- 10.2, 10.11: an object whose bytes alone (twice its length) are over the budget is not read at all: too large,
  reason `memory`, its entry carrying `bytes` (its length) in place of `pixels`. Twice an object's length is taken
  from the budget before its body is read, so no more objects' bytes are held at once than fit, and all are computed.
  Nothing waits while it holds: two objects whose bytes fit together and whose whole needs (pixels at 26 bytes, and
  twice the length) do not are both computed, in a run that does not hang. A local file is opened by the computing
  process and never held: its length is not counted.
- 10.10, with contract g42's rule 3: an object whose read outlasts a unit, in an ordinary unit or as a suspect (after
  a failed try that named it), does not fail the run: it is short of time, as nothing of it was computed, its entry
  carrying `bytes`; the others are counted once
  and hold their numbers; a second run does the same and does not fail.

Where the contract leaves a point open, these tests read it this way:
- The budget's arithmetic is the contract's alone (2.7's 26 bytes a pixel, 10.2's twice the length), with no other
  amount counted; the numbers are chosen with room, so a builder's few bytes more or less do not change an outcome.
- "Is not read": the store records no read of that object's body at all, not even a range of its first bytes.
- "No more bodies read or held at once than fit": `ObjectStore.most_held` is at most what fits; reading the bodies
  slowly makes reads in flight overlap if the run lets them.
- "Does not hang": the whole run is bounded at 60 seconds, well under the unit's own deadline (the app's limit, 120
  seconds, less ten), so a unit that hangs fails the test plainly instead of being saved by the deadline's suspects.
"""

import asyncio
import io
import struct
import zlib
from typing import Any, Optional

import fridge
from PIL import Image

from backend.tests import image_metrics_seams as seams
from backend.tests import test_image_metrics_spec as spec
from backend.tests.test_image_metrics_spec import (
    SMALL_BUDGET,
    Farm,
    Outcome,
    add_samples,
    causes,
    holds_none,
    holds_the_numbers_of,
    new_dataset,
    roots,
    run_through,
    stored,
)
from backend.tests.test_regions_spec import Regions

database = spec.database
regions_world = spec.regions_world
pytestmark = spec.pytestmark

BUCKET = 'spec-bucket'
MIB = 1024 * 1024
PIXEL_BYTES = 26  # contract 2.7: up to 26 bytes a pixel at the peak


# --- Objects, made by the test ---


def chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xFFFFFFFF)


def png(
    size: tuple[int, int] = (8, 8),
    colour: tuple[int, int, int] = (40, 120, 200),
    length: Optional[int] = None,
) -> bytes:
    """A PNG of one flat colour; with `length`, exactly that many bytes long, padded by a private ancillary chunk
    (`prVt`) after the header, which Pillow passes over."""
    buffer = io.BytesIO()
    Image.new('RGB', size, colour).save(buffer, format='PNG')
    plain = buffer.getvalue()
    if length is None:
        return plain
    padding = length - len(plain) - 12  # a chunk's length, type and CRC
    assert padding >= 0, (length, len(plain))
    header_end = 8 + 25  # the signature and the IHDR chunk
    return plain[:header_end] + chunk(b'prVt', b'\x00' * padding) + plain[header_end:]


def expected_of(data: bytes) -> dict[str, float]:
    """The eight numbers of an object's bytes by the SDK's one function (rule 3.1)."""
    with Image.open(io.BytesIO(data)) as image:
        image.load()
        return dict(fridge.compute_image_metrics(image))


def path_of(key: str) -> str:
    return f's3://{BUCKET}/{key}'


async def bucket_farm(
    r: Regions,
    objects: dict[str, bytes],
    *,
    budget: int = SMALL_BUDGET,
    slow: Optional[dict[str, float]] = None,
    slow_after: int = 0,
    local: Optional[dict[str, bytes]] = None,
) -> tuple[Farm, seams.ObjectStore]:
    """A dataset of the `objects` (`s3://spec-bucket/<key>` samples, read from the stand-in store), and of `local`
    files written into the data root, added in that order; the memory budget set. The farm's ids and paths are by key
    or file name."""
    root, _ = roots(r)
    seams.memory_budget(r, budget)
    store = seams.object_store(r, BUCKET, objects, slow=slow, slow_after=slow_after)
    dataset_id = await new_dataset(r, 'objects')
    paths = {key: path_of(key) for key in objects}
    for name, data in (local or {}).items():
        (root / name).write_bytes(data)
        paths[name] = str(root / name)
    sent = [{'filepath': path, 'metadata': {}} for path in paths.values()]
    ids = dict(zip(paths, await add_samples(r, dataset_id, sent)))
    return Farm(dataset_id, ids, paths, root), store


async def holds_the_numbers_of_object(r: Regions, sample_id: int, data: bytes) -> None:
    """The sample holds the eight numbers of the object's bytes, each exactly as the function gives it."""
    found = await stored(r, sample_id)
    expected = expected_of(data)
    assert set(found) == set(expected), (sample_id, found)
    for key, value in expected.items():
        assert float(found[key]) == value, (sample_id, key, found[key], value)


def reads_of(store: seams.ObjectStore, key: str) -> list[Any]:
    return [read for read in store.reads if read[0] == key]


async def bounded(coroutine: Any, seconds: float) -> Any:
    """The coroutine's answer, or a plain failure when it has not answered within `seconds`."""
    try:
        return await asyncio.wait_for(coroutine, seconds)
    except asyncio.TimeoutError:
        raise AssertionError(f'the run did not end within {seconds} seconds: it hangs') from None


# --- 10.2, 10.11: an object's bytes are admitted before they are read ---


def test_10_2_an_object_whose_bytes_alone_are_over_the_budget_is_too_large_with_bytes_and_is_never_read(
    regions_world,
):
    """A budget of 16 MiB; `big.png` is 10 MiB long, so twice its length is over the budget, though its pixels are
    few: it is too large, reason memory, its entry carrying its length as `bytes`, and its body is never read, not even
    in part. A small object beside it is computed."""

    async def scenario(r: Any) -> None:
        big, small = png(length=10 * MIB), png(colour=(200, 30, 60))
        f, store = await bucket_farm(r, {'big.png': big, 'small.png': small}, budget=16 * MIB)
        _, found = await run_through(r, f.dataset_id)
        entry = {'id': f.ids['big.png'], 'filepath': path_of('big.png'), 'bytes': len(big), 'reason': 'memory'}
        assert found.entry('too_large', f.ids['big.png']) == entry, found.named
        assert (found.too_large, found.computed, found.could_not_be_read) == (1, 1, causes()), found
        assert reads_of(store, 'big.png') == [], store.reads
        await holds_none(r, f.ids['big.png'])
        await holds_the_numbers_of_object(r, f.ids['small.png'], small)

    regions_world(scenario)


def test_10_2_a_local_file_is_never_held_so_its_length_is_not_counted(regions_world):
    """A budget of 16 MiB; the local file `long.png` is 12 MiB long (twice that is over the budget) and has 64
    pixels. A local file is opened by the computing process from its path and never held by the runner: it is
    computed, as before."""

    async def scenario(r: Any) -> None:
        long = png(colour=(10, 160, 90), length=12 * MIB)
        f, _ = await bucket_farm(r, {'small.png': png()}, budget=16 * MIB, local={'long.png': long})
        _, found = await run_through(r, f.dataset_id)
        assert (found.computed, found.too_large) == (2, 0), found
        await holds_the_numbers_of(r, f, 'long.png')

    regions_world(scenario)


def test_10_2_bytes_are_admitted_before_they_are_read_and_no_more_are_held_at_once_than_fit(regions_world):
    """Four objects 2 MiB long (64 pixels each) under a budget of 10 MiB: twice the lengths of two fit (8 MiB), of
    three do not (12 MiB). Each body arrives a second after its read begins, so reads in flight overlap if the run lets
    them. No more than two objects' bytes are held at once, and all four are computed."""

    async def scenario(r: Any) -> None:
        objects = {f'part-{k}.png': png(colour=(30 * k, 90, 200 - 30 * k), length=2 * MIB) for k in range(4)}
        f, store = await bucket_farm(r, objects, budget=10 * MIB, slow=dict.fromkeys(objects, 1.0))
        _, found = await run_through(r, f.dataset_id)
        assert (found.computed, found.too_large, found.counted) == (4, 0, 4), found
        assert 1 <= store.most_held <= 2, store.most_held
        for key, data in objects.items():
            await holds_the_numbers_of_object(r, f.ids[key], data)

    regions_world(scenario)


def test_10_2_nothing_waits_while_it_holds_two_objects_whose_whole_needs_do_not_fit_together_are_both_computed(
    regions_world,
):
    """Two objects of 1000 x 1000 pixels, 1 MiB long each, under a budget of 40 MiB (41.9 MB): their bytes fit together
    (twice the lengths, 4 MiB), each whole need fits alone (26 MB for the pixels and 2 MiB for the bytes, 28.1 MB), but
    the two whole needs together do not (56.2 MB). Both are computed, and the run ends within 60 seconds: a unit in
    which each holds its bytes and waits for room only the other's bytes take would hang (contract 10.2, D1)."""

    async def scenario(r: Any) -> None:
        pixels = 1000 * 1000
        objects = {
            'wide-a.png': png((1000, 1000), (70, 70, 70), length=MIB),
            'wide-b.png': png((1000, 1000), (140, 140, 140), length=MIB),
        }
        budget = 40 * MIB
        whole = PIXEL_BYTES * pixels + 2 * MIB
        assert 2 * 2 * MIB <= budget and whole <= budget < 2 * whole  # the case of D1, by the contract's numbers
        f, _ = await bucket_farm(r, objects, budget=budget)
        _, found = await bounded(run_through(r, f.dataset_id), 60)
        assert (found.computed, found.too_large, found.counted) == (2, 0, 2), found
        for key, data in objects.items():
            await holds_the_numbers_of_object(r, f.ids[key], data)

    regions_world(scenario)


# --- 10.10: a read that outlasts a unit ---


def counted_for_time(found: Outcome, f: Farm, key: str, data: bytes, others: int) -> None:
    """The object `key` is short of time, its entry carrying its length; the others are computed, each counted
    once."""
    entry = {'id': f.ids[key], 'filepath': path_of(key), 'bytes': len(data)}
    assert found.entry('short_of_time', f.ids[key]) == entry, found.named
    assert (found.short_of_time, found.too_large, found.could_not_be_read, found.gone) == (1, 0, causes(), 0), found
    assert found.counted == others + 1, found


def test_10_10_an_objects_read_that_outlasts_an_ordinary_unit_is_short_of_time_with_bytes(regions_world):
    """The unit's limit is made 15 seconds, and `late.png`'s body arrives 45 seconds after each read begins. The first
    unit's deadline comes while it is being read; read again alone, as a suspect, it runs out again. The run ends,
    succeeded: late.png is short of time, with its length as `bytes`; the three other objects are computed,
    each counted once. A second run does the same and does not fail."""

    async def scenario(r: Any) -> None:
        late = png(colour=(250, 120, 0))
        others = {f'quick-{k}.png': png(colour=(20 + 60 * k, 40, 90)) for k in range(3)}
        objects = {**others, 'late.png': late}
        seams.unit_limit(r, 15.0)
        f, _ = await bucket_farm(r, objects, slow={'late.png': 45.0})
        _, found = await run_through(r, f.dataset_id)
        counted_for_time(found, f, 'late.png', late, len(others))
        assert (found.computed, found.had_numbers) == (len(others), 0), found
        for key, data in others.items():
            await holds_the_numbers_of_object(r, f.ids[key], data)
        await holds_none(r, f.ids['late.png'])
        _, again = await run_through(r, f.dataset_id)
        counted_for_time(again, f, 'late.png', late, len(others))
        assert (again.computed, again.had_numbers) == (0, len(others)), again

    regions_world(scenario)


def test_10_10_an_objects_read_that_outlasts_a_unit_as_a_suspect_is_short_of_time_with_bytes(regions_world):
    """The unit's limit is made 15 seconds. `late.png`'s first read is quick, but its first computing ends its process
    as the out-of-memory killer would, so the try fails and names it a suspect; every later read of its body arrives
    45 seconds late, so its read as a suspect outlasts the unit. The run ends, succeeded: late.png is short of
    time, with its length as `bytes`; the three others are computed, each counted once. A second run does the
    same and does not fail."""

    async def scenario(r: Any) -> None:
        late = png(colour=(0, 200, 250))
        others = {f'quick-{k}.png': png(colour=(90, 20 + 60 * k, 40)) for k in range(3)}
        objects = {**others, 'late.png': late}
        seams.unit_limit(r, 15.0)
        seams.computing_killed(r, 'late.png', times=1)
        f, store = await bucket_farm(r, objects, slow={'late.png': 45.0}, slow_after=1)
        _, found = await run_through(r, f.dataset_id)
        counted_for_time(found, f, 'late.png', late, len(others))
        assert len(reads_of(store, 'late.png')) >= 2, store.reads  # read in the failed try, and again as a suspect
        for key, data in others.items():
            await holds_the_numbers_of_object(r, f.ids[key], data)
        await holds_none(r, f.ids['late.png'])
        _, again = await run_through(r, f.dataset_id)
        counted_for_time(again, f, 'late.png', late, len(others))
        assert (again.computed, again.had_numbers) == (0, len(others)), again

    regions_world(scenario)
