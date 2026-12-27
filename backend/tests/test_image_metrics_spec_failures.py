"""Image metrics as a server job (contract g14, first pull request), part six: a sample that takes its computing
process down, or outlasts a unit, does not fail the run (contract 10.7), and a too-large sample's reason (10.6).
Written from the contract, not from the code; the world, the test dataset and how a run is run are in
test_image_metrics_spec.py.

The faults are put into the computing of one file, `doomed.png` (or `slow.png`), an ordinary 8 x 8 image added to
the four that compute (FOUR), through the seams of image_metrics_seams.py: its computing process killed as the
out-of-memory killer would, a MemoryError raised in it, the process crashing by itself, or a unit's limit set short
with the file outlasting it. The rule, as 10.7 and 10.6 give it: the run ends (succeeded); the sample is counted and
named under its kind (a kill or a MemoryError alone: too large, reason `memory`; out of time alone, its computing
having used the time (contract g42, rule 1): too large, reason `time`; any other ending: could not be read, cause
`undecodable`); the unit's other samples are counted once and hold
their numbers; a suspect that computes alone is computed; and a second run does the same and does not fail.

Where the contract leaves a point open, these tests read it this way:
- The too-large entry of a sample that failed alone carries its `pixels` (64, from its header) beside its reason, as
  every too-large entry carries them (10.6; the object's `bytes` in their place is not this piece's yet).
- "Counted once": each of the run's samples is in one kind, the counts adding up to the run's samples.
"""

from typing import Any, Callable

import pytest

from backend import image_metrics, image_metrics_compute
from backend.tests import image_metrics_seams as seams
from backend.tests import test_image_metrics_spec as spec
from backend.tests.test_image_metrics_spec import (
    FOUR,
    Farm,
    Outcome,
    add_image,
    causes,
    farm,
    holds_none,
    holds_the_numbers_of,
    run_through,
)
from backend.tests.test_regions_spec import Regions

database = spec.database
regions_world = spec.regions_world
pytestmark = spec.pytestmark

DOOMED, SLOW = 'doomed.png', 'slow.png'
PIXELS = 8 * 8  # add_image's images

# fault: (the seam that puts it in, the kind its sample is counted under, the reason or cause it is named with)
FAULTS: dict[str, tuple[Callable[..., None], str, str]] = {
    'killed': (seams.computing_killed, 'too_large', 'memory'),
    'memory-error': (seams.computing_raises_memory_error, 'too_large', 'memory'),
    'crash': (seams.computing_crashes, 'could_not_be_read', 'undecodable'),
}


async def four_and(r: Regions, name: str) -> Farm:
    """The four samples that compute, and one more image, `name`, added after them."""
    f = await farm(r, FOUR)
    await add_image(r, f, name)
    return f


def counted_alone(found: Outcome, f: Farm, name: str, kind: str, detail: str) -> None:
    """The sample `name` is counted under `kind` and named there with its reason or cause; nothing else is left."""
    sample_id = f.ids[name]
    if kind == 'too_large':
        assert (found.too_large, found.could_not_be_read) == (1, causes()), found
        entry = {'id': sample_id, 'filepath': f.paths[name], 'pixels': PIXELS, 'reason': detail}
    else:
        assert (found.too_large, found.could_not_be_read) == (0, causes(**{detail: 1})), found
        entry = {'id': sample_id, 'filepath': f.paths[name], 'cause': detail}
    assert found.entry(kind, sample_id) == entry, found.named
    assert (found.not_an_image, found.holds_something_else, found.gone) == (0, 0, 0), found
    assert found.counted == len(FOUR) + 1, found


async def the_others_hold_their_numbers(r: Regions, f: Farm) -> None:
    for name in FOUR:
        await holds_the_numbers_of(r, f, name)


@pytest.mark.parametrize('fault', list(FAULTS))
def test_10_7_a_sample_whose_computing_fails_alone_is_counted_and_named_and_the_run_ends(regions_world, fault):
    """doomed.png's computing kills its process (as the out-of-memory killer would), raises MemoryError, or crashes,
    every time. The run ends, succeeded; doomed.png is counted and named under its kind (too large, reason memory; or
    could not be read, undecodable) and holds no numbers; the four others are computed, each counted once. A second
    run does the same, the four now having the numbers, and does not fail."""

    async def scenario(r: Any) -> None:
        put_in, kind, detail = FAULTS[fault]
        f = await four_and(r, DOOMED)
        put_in(r, DOOMED)
        _, found = await run_through(r, f.dataset_id)
        counted_alone(found, f, DOOMED, kind, detail)
        assert (found.computed, found.had_numbers) == (len(FOUR), 0), found
        await the_others_hold_their_numbers(r, f)
        await holds_none(r, f.ids[DOOMED])
        _, again = await run_through(r, f.dataset_id)
        counted_alone(again, f, DOOMED, kind, detail)
        assert (again.computed, again.had_numbers) == (0, len(FOUR)), again
        await holds_none(r, f.ids[DOOMED])

    regions_world(scenario)


@pytest.mark.parametrize('fault', list(FAULTS))
def test_10_7_a_suspect_that_computes_alone_is_computed(regions_world, fault):
    """doomed.png's first computing kills its process, raises MemoryError or crashes; later ones compute it as usual.
    The unit fails that try, the next computes the suspects alone first: doomed.png is computed, and the run ends with
    all five computed, each counted once, nothing too large or unreadable."""

    async def scenario(r: Any) -> None:
        put_in, _, _ = FAULTS[fault]
        f = await four_and(r, DOOMED)
        put_in(r, DOOMED, times=1)
        _, found = await run_through(r, f.dataset_id)
        assert (found.computed, found.too_large, found.could_not_be_read) == (len(FOUR) + 1, 0, causes()), found
        assert found.counted == len(FOUR) + 1, found
        await the_others_hold_their_numbers(r, f)
        await holds_the_numbers_of(r, f, DOOMED)

    regions_world(scenario)


def test_10_7_a_sample_that_outlasts_a_unit_alone_is_too_large_for_time_and_the_run_ends(regions_world):
    """The kind's limit for one unit is made 15 seconds, and slow.png's computing outlasts it every time, its process
    having used all of the unit's time on a processor (contract g42, rule 1; the file's stand-in only sleeps, so the
    reading is stood in). The run ends, succeeded; slow.png is too large with reason `time` (and its pixels) and holds
    no numbers; the four others are
    computed, each counted once. A second run does the same and does not fail."""

    async def scenario(r: Any) -> None:
        f = await four_and(r, SLOW)
        seams.unit_time_limit(r, 15.0, SLOW)
        used = image_metrics.unit_deadline()
        r.monkeypatch.setattr(image_metrics_compute, 'processor_seconds', lambda pid: used, raising=False)
        _, found = await run_through(r, f.dataset_id)
        counted_alone(found, f, SLOW, 'too_large', 'time')
        assert (found.computed, found.had_numbers) == (len(FOUR), 0), found
        await the_others_hold_their_numbers(r, f)
        await holds_none(r, f.ids[SLOW])
        _, again = await run_through(r, f.dataset_id)
        counted_alone(again, f, SLOW, 'too_large', 'time')
        assert (again.computed, again.had_numbers) == (0, len(FOUR)), again

    regions_world(scenario)
