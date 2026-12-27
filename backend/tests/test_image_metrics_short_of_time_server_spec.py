"""Image metrics, contract g42, on the server's own units: an image is too large for time only when its own computing
used the time; one that ran out of time without using it is short of time (rules 1 to 4, 6 to 9, 11 and 12). Written
from the contract, not from the code; the world is in image_metrics_short_of_time_spec_helpers.py.

A picture the test holds comes first in its run, so it is the first suspect of its unit, the one a unit judges for
time. `server_pool_compute='killed'` is the quick way there: its process is lost at once, and the next unit computes
it alone. Each result is read for the rule itself first (`none_too_large`), then for its whole shape
(test_image_metrics_spec.read_result)."""

import logging
import time
from functools import partial
from typing import Any, Optional

import pytest

from backend import image_metrics_compute
from backend.tests import image_metrics_seams as seams
from backend.tests import image_metrics_short_of_time_spec_helpers as helpers
from backend.tests import test_image_metrics_spec as spec
from backend.tests.image_metrics_short_of_time_spec_helpers import (
    PIXELS,
    SHORT,
    THREE_QUARTERS,
    Asked,
    Limit,
    drive,
    ends_as_it_is_asked,
    held_farm,
    holds_its_numbers,
    needs_proc,
    none_too_large,
    prepared,
    run_scenario,
    says_it_reached_its_limit,
    server_run,
    server_steps,
    short_of_time,
    to_judge,
    too_large_for_time,
    used_by_name,
)
from backend.tests.image_metrics_worker_spec_helpers import (
    holds_numbers,
    noise_png,
    numbers_of,
    object_farm,
    runner,
    shown,
    started,
)
from backend.tests.test_image_metrics_spec import causes, read_result
from backend.tests.test_regions_spec import Regions

database = spec.database
regions_world = spec.regions_world
held = helpers.held
# The server looks the reading up on its own module, which does not load the SDK (rule 10).
stand_in_reading = partial(helpers.stand_in_reading, module=image_metrics_compute)
pytestmark = spec.pytestmark

LATE = 'late.png'
BUCKET = 'g42-server'


# --- Rules 1 and 2: judged by the real reading ---


@needs_proc
@pytest.mark.parametrize('how', ['stopped', 'asleep'])
def test_rule_2_a_step_that_used_no_time_is_short_of_time_and_the_next_run_computes_it(regions_world, held, how):
    """late.png's computing is stopped (SIGSTOP), or sleeps, in the pool and again alone, past the limit each time; the
    reading is the real one. It is not too large: it is counted `short_of_time` and named with its id, file path and
    pixels, after the server's two tries (pool, alone; rule 6), and holds no numbers; the two others are computed. The
    next run, in which nothing holds it, computes it: the kind is final for one run only."""

    async def scenario(r: Regions) -> None:
        late = held.picture(LATE, server_pool_compute=how, server_alone_compute=how)
        f = await held_farm(r, {LATE: late, 'a.png': None, 'b.png': None})
        limit = Limit(r)
        with pytest.MonkeyPatch.context() as patch:
            server_steps(patch)
            first = await server_run(r, f, limit, judged=[LATE])
        found = short_of_time(first['result'], f, {LATE: {'pixels': PIXELS}})
        assert (found.computed, found.counted) == (2, 3), found
        assert len(held.tries(LATE)) <= 2, held.tries(LATE)
        await spec.holds_none(r, f.ids[LATE])
        await holds_its_numbers(r, f, 'a.png', 'b.png')
        again = read_result((await server_run(r, f, limit))['result'])
        assert (again.computed, again.had_numbers, again.short_of_time) == (1, 2, 0), again
        await holds_its_numbers(r, f, LATE)

    run_scenario(regions_world, scenario)


@needs_proc
def test_rule_2_where_the_header_ran_out_it_is_named_with_its_bytes_and_the_message_counts_it(regions_world, held):
    """late.png's header step alone is stopped past the limit, judged by the real reading: it is `short_of_time`, named
    with its bytes (its file's length), as nothing gave its pixels. Rule 8: the job's message counts it in "left
    alone", with the text file that is no image."""

    async def scenario(r: Regions) -> None:
        late = held.picture(LATE, server_pool_header='killed', server_alone_header='stopped')
        f = await held_farm(r, {LATE: late, 'notes.txt': None, 'a.png': None})
        limit = Limit(r)
        seams.one_sample_a_unit(r)
        server_steps(r.monkeypatch)
        ended = await server_run(r, f, limit, judged=[LATE])
        found = short_of_time(ended['result'], f, {LATE: {'bytes': len(late)}})
        assert (found.computed, found.not_an_image, found.counted) == (1, 1, 3), found
        message = ended['progress']['message']
        assert '1 computed' in message and '2 left alone' in message, message

    run_scenario(regions_world, scenario)


# --- Rule 4: a suspect, as today ---


def test_rule_4_pin_an_image_past_the_limit_in_the_pool_is_named_nothing_and_is_computed_alone(regions_world, held):
    """A pin: late.png sleeps past the unit's limit in the pool, and computes at once in a process of its own. The pool
    names no image for time: it is a suspect, computed alone in the next unit, and the run ends with both computed."""

    async def scenario(r: Regions) -> None:
        late = held.picture(LATE, server_pool_compute='asleep', server_alone_compute='answers')
        f = await held_farm(r, {LATE: late, 'a.png': None})
        limit = Limit(r)
        server_steps(r.monkeypatch)
        result = (await server_run(r, f, limit, judged=[LATE]))['result']
        assert (result['computed'], result['too_large'], result.get('short_of_time', 0)) == (2, 0, 0), result
        await holds_its_numbers(r, f, LATE, 'a.png')

    run_scenario(regions_world, scenario)


# --- Rule 1: how much of the time, and of which time ---

# case: (the seconds the reading says of a limit of SHORT, whether it is too large for time, what its pool step does)
USED = {
    'three_quarters_of_it': (THREE_QUARTERS * SHORT, True, 'asleep'),
    'all_of_it': (SHORT, True, 'killed'),
    'just_under_three_quarters': (THREE_QUARTERS * SHORT - 0.01, False, 'killed'),
}


@pytest.mark.parametrize('case', list(USED))
def test_rule_1_too_large_for_time_begins_at_three_quarters_of_the_limit(regions_world, held, case):
    """late.png's computing is still going at the limit, and the reading (stood in) says how much processor time its
    process used: three quarters of the limit or more, too large with the reason `time` and its pixels, as on the base
    (and after no more than the server's two tries, rule 6); just under, short of time. What is read is the process that
    computes it alone, while it is still there (rule 4)."""

    async def scenario(r: Regions) -> None:
        used, too_large, pooled = USED[case]
        late = held.picture(LATE, server_pool_compute=pooled, server_alone_compute='asleep')
        f = await held_farm(r, {LATE: late, 'a.png': None})
        limit = Limit(r)
        seams.one_sample_a_unit(r)
        server_steps(r.monkeypatch)
        reading = stand_in_reading(r, held, used_by_name({LATE: used}))
        result = (await server_run(r, f, limit, judged=[LATE]))['result']
        assert len(held.tries(LATE)) <= 2, held.tries(LATE)
        assert result['computed'] == 1, result
        if too_large:
            too_large_for_time(result, f, LATE)
            assert (result['too_large'], result.get('short_of_time', 0)) == (1, 0), result
            return
        short_of_time(result, f, {LATE: {'pixels': PIXELS}})
        alone = {began.pid for began in held.began(LATE, 'server_alone')}
        asked = reading.of(LATE)
        assert asked and all(one.pid in alone and one.alive for one in asked), reading.asked

    run_scenario(regions_world, scenario)


def test_rule_1_the_limit_compared_with_is_the_whole_one_not_what_a_slow_read_left(regions_world, held):
    """A limit of 5 seconds. late.png is an object whose first read is quick; its process is lost, and as a suspect its
    read takes 2 of the 5 seconds. Its computing then runs until the unit's deadline, and the reading (stood in) says it
    used every moment it had: all of what the read had left it, and under three quarters of the whole limit. So it is
    short of time, with its pixels: with the whole limit it might have been computed."""

    async def scenario(r: Regions) -> None:
        await prepared(r)
        late = held.picture(LATE, server_pool_compute='killed', server_alone_compute='asleep')
        seams.object_store(r, BUCKET, {LATE: late}, slow={LATE: 2.0}, slow_after=1)
        f = await object_farm(r, BUCKET, [LATE])
        limit = Limit(r)
        server_steps(r.monkeypatch)

        def every_moment(asked: Asked) -> float:
            return 0.0 if asked.began is None else time.monotonic() - asked.began.at

        stand_in_reading(r, held, every_moment)
        result = (await server_run(r, f, limit, judged=[LATE], seconds=5.0))['result']
        short_of_time(result, f, {LATE: {'pixels': PIXELS}})

    run_scenario(regions_world, scenario)


# --- Rule 3: a suspect's read ---


def test_rule_3_suspects_reads_that_run_out_are_short_of_time_with_their_bytes_and_the_next_run_computes_them(
    regions_world,
):
    """Two objects whose bodies never arrive within a unit (a limit of 1.5 seconds), and one that comes at once.
    Nothing was computed of the two, so neither is too large: each is `short_of_time` with its length as `bytes`, and
    the run ends with the third computed. The next run, in which storage answers at once, computes both."""

    async def scenario(r: Regions) -> None:
        await prepared(r)
        objects = {name: noise_png(index + 1) for index, name in enumerate(['late.png', 'later.png', 'quick.png'])}
        late = ['late.png', 'later.png']
        seams.object_store(r, BUCKET, objects, slow=dict.fromkeys(late, 3600.0))
        f = await object_farm(r, BUCKET, list(objects))
        limit = Limit(r)
        result = (await server_run(r, f, limit, judged=late, seconds=1.5))['result']
        found = short_of_time(result, f, {name: {'bytes': len(objects[name])} for name in late})
        assert (found.computed, found.counted) == (1, 3), found
        seams.object_store(r, BUCKET, objects)
        again = read_result((await server_run(r, f, limit))['result'])
        assert (again.computed, again.had_numbers, again.short_of_time) == (2, 1, 0), again
        for name in late:
            await holds_numbers(r, f.ids[name], numbers_of(objects[name]))

    run_scenario(regions_world, scenario)


# --- Rule 6: bounded, and the run never fails by it ---


@needs_proc
def test_rule_6_however_many_are_starved_the_run_ends_with_the_others_computed(regions_world, held):
    """Three of five pictures are stopped in every try, judged by the real reading. The run ends, succeeded: the three
    are `short_of_time`, each named, and the two after them are computed."""

    async def scenario(r: Regions) -> None:
        starved = ['s1.png', 's2.png', 's3.png']
        pictures: dict[str, Optional[bytes]] = {
            name: held.picture(name, server_pool_compute='stopped', server_alone_compute='stopped') for name in starved
        }
        f = await held_farm(r, {**pictures, 'a.png': None, 'b.png': None})
        limit = Limit(r)
        server_steps(r.monkeypatch)
        result = (await server_run(r, f, limit, judged=starved))['result']
        found = short_of_time(result, f, {name: {'pixels': PIXELS} for name in starved})
        assert (found.computed, found.counted) == (2, 5), found
        await holds_its_numbers(r, f, 'a.png', 'b.png')
        for name in starved:
            await spec.holds_none(r, f.ids[name])

    run_scenario(regions_world, scenario)


# --- Rule 7: a run under way during the upgrade ---

# What the server before the change kept in a run's checkpoint: its kinds, and those it names.
OLD_COUNTS = {
    'too_large',
    'short_of_memory',
    'could_not_be_read',
    'not_an_image',
    'holds_something_else',
    'computed',
    'had_numbers',
}
OLD_NAMED = {'holds_something_else', 'not_an_image', 'too_large', 'short_of_memory', 'could_not_be_read'}


def as_an_older_server_left_it(checkpoint: dict[str, Any]) -> dict[str, Any]:
    return {
        **checkpoint,
        'counts': {kind: count for kind, count in checkpoint['counts'].items() if kind in OLD_COUNTS},
        'named': {kind: entries for kind, entries in checkpoint['named'].items() if kind in OLD_NAMED},
    }


@pytest.mark.parametrize('second', [LATE, 'b.png'], ids=['a_starved_image_comes_next', 'none_is_starved'])
def test_rule_7_a_run_whose_checkpoint_has_no_count_of_the_kind_goes_on_and_ends(regions_world, held, second):
    """A run that an older server began: one sample is counted, and its checkpoint knows nothing of the new kind. It
    goes on under this server and ends, succeeded, its result with `short_of_time`: the starved picture that came next,
    or 0."""

    async def scenario(r: Regions) -> None:
        late = held.picture(LATE, server_pool_compute='killed', server_alone_compute='asleep')
        f = await held_farm(r, {'a.png': None, second: late if second == LATE else None})
        limit = Limit(r)
        seams.one_sample_a_unit(r)
        server_steps(r.monkeypatch)
        stand_in_reading(r, held, used_by_name({LATE: 0.0}))
        job_id = await started(r, f.dataset_id)
        slot = runner(r)

        def one_is_counted(row: dict[str, Any]) -> bool:
            return bool(row['checkpoint']) and row['checkpoint']['examined'] == 1

        await drive(r, slot, job_id, limit, stop=one_is_counted)
        checkpoint = await r.database.fetchval('SELECT checkpoint FROM jobs WHERE id = $1::uuid', job_id)
        await r.database.execute(
            'UPDATE jobs SET checkpoint = $2 WHERE id = $1::uuid',
            job_id,
            as_an_older_server_left_it(checkpoint),
        )
        judged = [f.ids[LATE]] if second == LATE else []
        state = await drive(r, slot, job_id, limit, short=lambda row: to_judge(row, judged))
        ended = await shown(r, job_id)
        assert state == 'succeeded', ended
        found = short_of_time(ended['result'], f, {LATE: {'pixels': PIXELS}} if second == LATE else {})
        assert (found.computed, found.counted) == (1 if second == LATE else 2, 2), found

    run_scenario(regions_world, scenario)


# --- Rule 9: no reading, in its two meanings ---

# how the process ends in the moment it is asked about: (what its computing alone does until then, the kind it is)
ENDINGS = {
    'it_answers': ('answers_when_let_go', 'computed'),
    'it_is_killed': ('asleep', 'too_large'),
    'it_crashes': ('exits_when_let_go', 'could_not_be_read'),
}


@pytest.mark.parametrize('ending', list(ENDINGS))
def test_rule_9_on_a_platform_that_can_no_reading_means_it_ended_by_itself_and_its_ending_is_read(
    regions_world,
    held,
    ending,
):
    """This platform can read (stood in), and at the limit there is no reading of late.png's process: it ends by itself
    in that very moment. Its ending is read as on the base: its answer where it gave one; too large for memory where it
    was killed, not by the runner; could not be decoded where it crashed. A missing reading names it neither too large
    for time nor short of time."""

    async def scenario(r: Regions) -> None:
        action, kind = ENDINGS[ending]
        f = await held_farm(
            r,
            {LATE: held.picture(LATE, server_pool_compute='killed', server_alone_compute=action)},
        )
        limit = Limit(r)
        server_steps(r.monkeypatch)
        stand_in_reading(r, held, ends_as_it_is_asked(held), able=True)
        result = (await server_run(r, f, limit, judged=[LATE]))['result']
        by_time = [entry for entry in result['named']['too_large'] if entry['reason'] == 'time']
        assert by_time == [], ('named too large for time by a missing reading', by_time)
        found = read_result(result)
        assert (found.short_of_time, found.counted) == (0, 1), found
        sample = {'id': f.ids[LATE], 'filepath': f.paths[LATE]}
        if kind == 'computed':
            assert found.computed == 1, found
            await holds_its_numbers(r, f, LATE)
        elif kind == 'too_large':
            assert found.named[kind] == [{**sample, 'pixels': PIXELS, 'reason': 'memory'}], found
        else:
            assert found.could_not_be_read == causes(undecodable=1), found
            assert found.named[kind] == [{**sample, 'cause': 'undecodable'}], found

    run_scenario(regions_world, scenario)


def test_rule_9_pin_on_a_platform_that_cannot_past_the_limit_is_too_large_for_time_as_today(regions_world, held):
    """A pin. This platform cannot read (stood in: `can_read_processor_seconds` says so, and there is no reading of any
    process): nothing changes. late.png, asleep alone past the limit, is too large for time with its pixels."""

    async def scenario(r: Regions) -> None:
        late = held.picture(LATE, server_pool_compute='killed', server_alone_compute='asleep')
        f = await held_farm(r, {LATE: late, 'a.png': None})
        limit = Limit(r)
        seams.one_sample_a_unit(r)
        server_steps(r.monkeypatch)
        stand_in_reading(r, held, lambda asked: None, able=False)
        result = (await server_run(r, f, limit, judged=[LATE]))['result']
        too_large_for_time(result, f, LATE)
        assert (result['too_large'], result['computed'], result.get('short_of_time', 0)) == (1, 1, 0), result

    run_scenario(regions_world, scenario)


# --- Rule 11: an ordinary image's cost ---


def test_rule_11_pin_the_reading_is_asked_for_no_picture_that_ends_within_its_limit(regions_world, held):
    """A pin: a run of ordinary pictures asks for the processor time of none of their processes."""

    async def scenario(r: Regions) -> None:
        f = await held_farm(r, {'a.png': None, 'b.png': None})
        limit = Limit(r)
        reading = stand_in_reading(r, held, lambda asked: 0.0)
        result = (await server_run(r, f, limit))['result']
        assert (result['computed'], result['too_large']) == (2, 0), result
        assert reading.asked == [], reading.asked

    run_scenario(regions_world, scenario)


# --- Rule 12: one line for each that reaches its limit ---


def test_rule_12_a_line_is_logged_with_the_samples_id_the_seconds_used_and_the_limit(
    regions_world,
    held,
    capfd,
    caplog,
):
    """A limit of 4 seconds. slow.png is still computing at it with 3 seconds used, late.png with 2 (the reading stood
    in). For each the server's output has a line, at a level a running server shows (INFO or above), that holds the
    sample's id, the seconds used and the limit; the words around them are the build's."""

    async def scenario(r: Regions) -> None:
        caplog.set_level(logging.INFO)
        used = {'slow.png': 3.0, LATE: 2.0}
        f = await held_farm(
            r,
            {name: held.picture(name, server_pool_compute='killed', server_alone_compute='asleep') for name in used},
        )
        limit = Limit(r)
        seams.one_sample_a_unit(r)
        server_steps(r.monkeypatch)
        stand_in_reading(r, held, used_by_name(used))
        result = (await server_run(r, f, limit, judged=list(used), seconds=4.0))['result']
        printed = capfd.readouterr()
        logged = [record.getMessage() for record in caplog.records if record.levelno >= logging.INFO]
        text = '\n'.join([*logged, printed.out, printed.err])
        for name, seconds in used.items():
            assert says_it_reached_its_limit(text, f.ids[name], seconds, 4.0), (name, f.ids[name], seconds, text)
        none_too_large(result, f.ids[LATE])
        too_large_for_time(result, f, 'slow.png')

    run_scenario(regions_world, scenario)
