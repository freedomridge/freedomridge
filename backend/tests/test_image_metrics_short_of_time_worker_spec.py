"""Image metrics, contract g42, on a compute worker: the real SDK worker (python -m fridge.worker) ends its answer
before an image its computing had too little processor time for, and gives a unit back whose first image is one; only
the server counts an image short of time (rules 1 to 7, 9, 11 and 12). Written from the contract, not from the code;
the world is in image_metrics_short_of_time_spec_helpers.py (`worker_world`).

What the worker did is read from its calls to the server: its answers, its releases and failures, its reads. Where an
older or a newer worker is meant, a scripted one speaks for it (image_metrics_worker_spec_helpers.ScriptedWorker).
`worker_pool_compute='killed'` is the quick way to a computing alone: its process is lost at once."""

import json
import logging
from typing import Any, Optional

import pytest
import requests

from backend import image_metrics
from backend.tests import image_metrics_short_of_time_spec_helpers as helpers
from backend.tests import test_image_metrics_spec as spec
from backend.tests.image_metrics_short_of_time_spec_helpers import (
    PIXELS,
    SHORT,
    THREE_QUARTERS,
    Limit,
    WorkerWorld,
    drive,
    ends_as_it_is_asked,
    holds_its_numbers,
    needs_proc,
    none_too_large,
    prepared,
    run_scenario,
    says_it_reached_its_limit,
    short_of_time,
    stand_in_reading,
    to_judge,
    too_large_for_time,
    used_by_name,
    worker_world,
)
from backend.tests.image_metrics_worker_spec_helpers import (
    OBJECTS_HOST,
    SECRET,
    LinkStore,
    assert_not_offered,
    holds_numbers,
    holds_some_numbers,
    image_farm,
    job_row,
    models_dir,
    noise_png,
    numbers_of,
    object_farm,
    offer_made,
    pause_passes,
    refused_detail,
    run_to_end,
    runner,
    scripted,
    sdk_worker,
    shown,
    signing_store,
    started,
    step_until,
)
from backend.tests.test_image_metrics_spec import causes, read_result
from backend.tests.test_regions_spec import Regions

database = spec.database
regions_world = spec.regions_world
held = helpers.held
pytestmark = spec.pytestmark

LATE = 'late.png'
BUCKET = 'g42-worker'


def until_given_back(w: WorkerWorld) -> Any:
    """The short limit is for the units the worker gets, until it gives one back."""
    return lambda row: not w.of_run('/release')


# --- Rule 5: the answer ends before the starved image, and a unit that begins with one is given back ---


def test_rule_5_the_answer_ends_just_before_a_starved_image_and_the_unit_it_begins_is_given_back(
    regions_world,
    held,
    capfd,
):
    """A worker with one processor has a unit of 33 pictures, the third one asleep past its limit, in the pool and
    again alone, its process having used nothing (the reading stood in). The first answer ends just before it: it has
    the two pictures ahead of it, computed, and says nothing of it, nor of any picture the unit had begun after it. No
    new picture is begun once it is starved: the rest of the unit is never read. The next unit begins with it, and goes
    back to the server by a release, with no failure reported and no failed try; the worker's own output says it was
    for want of processor time, not a cancel. The server computes the rest, and the run ends with all 33 computed."""

    async def scenario(r: Regions) -> None:
        late = held.picture(LATE, worker_pool_compute='asleep', worker_alone_compute='asleep')
        rest = [f'n{index:02d}.png' for index in range(30)]
        reading = stand_in_reading(r, held, used_by_name({LATE: 0.0}))
        cpus = 1
        async with worker_world(r, {'a.png': None, 'b.png': None, LATE: late, **dict.fromkeys(rest)}, cpus=cpus) as w:
            await w.drive(r, short=until_given_back(w), stop=lambda row: bool(w.of_run('/release')))
            w.never_answered(LATE)
            ids = w.f.ids
            first, second = w.units()
            assert first['ids'] == list(ids.values()), first['ids']
            [answer] = w.answers()
            assert answer['through'] == ids['b.png'], answer
            assert set(answer['samples']) == {str(ids['a.png']), str(ids['b.png'])}, answer
            assert all(set(entry) == {'computed'} for entry in answer['samples'].values()), answer
            # The first unit's reads. Once late.png was found starved (its one alone step was judged), only a picture
            # already under way may still be read: the worker reads two more ahead than it has processors.
            judged = reading.of(LATE)[0].at
            claims = [call for call in w.of_run('/claim') if call.status == 200]
            reads = w.reads(before=claims[1].began)
            assert len(reads) < len(ids), 'the unit began every picture'
            after = [sample_id for sample_id, began in reads.items() if began > judged]
            assert len(after) <= cpus + 2, (
                f'{len(after)} of the {len(reads)} pictures read were first read after the starved one was judged; '
                f'at most {cpus + 2} can have been under way with {cpus} processor(s)',
                after,
            )
            assert second['ids'][0] == ids[LATE], second['ids']
            assert (len(w.of_run('/release')), w.of_run('/fail')) == (1, []), w.of_run('/fail')
            row = await job_row(r, w.job_id)
            assert (row['state'], row['placement'], row['failures']) == ('queued', 'server', 0), row
            result = await w.ended(r)
            printed = capfd.readouterr()
        assert 'processor time' in (printed.out + printed.err).lower(), printed
        assert 'was cancelled' not in printed.out + printed.err, printed
        found = short_of_time(result, w.f, {})
        assert found.computed == len(w.f.ids), found
        await holds_its_numbers(r, w.f, 'a.png', 'b.png', LATE, rest[0], rest[-1])

    run_scenario(regions_world, scenario)


@needs_proc
@pytest.mark.parametrize('how', ['stopped', 'asleep'])
def test_rules_5_and_6_a_run_one_failed_try_below_the_most_gets_a_starved_first_image_and_goes_on(
    regions_world,
    held,
    how,
):
    """The run has failed as often as it may but once when the worker has its unit, whose first picture is stopped, or
    sleeps, past its limit alone, judged by the real reading. The worker names it nothing and
    gives the unit back by a release, which counts no failed try: the run is the server's in the same call, goes on
    there, and ends with every picture computed."""

    async def scenario(r: Regions) -> None:
        late = held.picture(LATE, worker_pool_compute='killed', worker_alone_compute=how)
        async with worker_world(r, {LATE: late, 'a.png': None, 'b.png': None}) as w:

            def the_worker_has_it(row: dict[str, Any]) -> bool:
                return row['state'] == 'running' and row['worker_id'] == w.run.worker_id

            await w.drive(r, short=until_given_back(w), stop=the_worker_has_it)
            await r.database.execute('UPDATE jobs SET failures = max_failures - 1 WHERE id = $1::uuid', w.job_id)
            await w.drive(r, short=until_given_back(w), stop=lambda row: not the_worker_has_it(row))
            w.never_answered(LATE)
            assert w.of_run('/fail') == [], [call.sent for call in w.of_run('/fail')]
            assert [call.status for call in w.of_run('/release')] == [200], w.of_run('/release')
            row = await job_row(r, w.job_id)
            assert (row['state'], row['placement']) == ('queued', 'server'), row
            assert row['failures'] == row['max_failures'] - 1, row
            result = await w.ended(r)
        found = short_of_time(result, w.f, {})
        assert found.computed == 3, found
        await holds_its_numbers(r, w.f, LATE, 'a.png', 'b.png')

    run_scenario(regions_world, scenario)


@needs_proc
def test_rule_6_the_brake_no_unit_of_the_run_is_offered_within_the_pause_after_one_was_given_back_as_starved(
    regions_world,
    held,
):
    """The brake of rule 6, one sample a unit: the worker gives back the unit of late.png, stopped past its limit.
    Though the worker is free, the server computes the next units itself: nothing of the run is offered within
    OFFER_PAUSE_SECONDS (600). Once they have passed (stood in), a unit is offered again and the worker computes it: it
    was the pause that kept them from it."""

    async def scenario(r: Regions) -> None:
        late = held.picture(LATE, worker_pool_compute='killed', worker_alone_compute='stopped')
        pictures: dict[str, Optional[bytes]] = {LATE: late, **{f'p{index}.png': None for index in range(4)}}
        async with worker_world(r, pictures, one_a_unit=True) as w:
            await w.drive(r, short=until_given_back(w), stop=lambda row: bool(w.answers() or w.of_run('/release')))
            w.never_answered(LATE)
            assert image_metrics.OFFER_PAUSE_SECONDS == 600
            assert len(w.of_run('/release')) == 1, w.of_run('/fail')
            w.limit.seconds = w.limit.own
            ids = [w.f.ids[name] for name in (LATE, 'p0.png', 'p1.png')]
            await step_until(
                r,
                w.slot,
                w.job_id,
                lambda: holds_some_numbers(r, ids),
                "three units of the server's",
                steps=6,
                no_offer=True,
            )
            await assert_not_offered(r, w.job_id)
            assert len(w.units()) == 1, w.units()
            async with pause_passes(r, w.job_id):
                await w.drive(r, stop=lambda row: len(w.units()) > 1)
            assert len(w.units()) == 2, 'no unit was offered once the pause had passed'
            result = await w.ended(r)
            assert w.answers(), 'the worker answered nothing'
        assert result['computed'] == len(pictures), result

    run_scenario(regions_world, scenario)


# --- Rule 4: judged alone ---


def test_rule_4_an_image_past_its_limit_in_the_pool_is_judged_alone_and_computed_there(regions_world, held):
    """late.png sleeps past its limit in the pool, where nothing says how much time it used, and computes at once in a
    process of its own. In the pool it is not named: the worker computes it alone, answers for all three pictures, and
    the server has nothing left to do."""

    async def scenario(r: Regions) -> None:
        late = held.picture(LATE, worker_pool_compute='asleep', worker_alone_compute='answers')
        async with worker_world(r, {'a.png': None, LATE: late, 'b.png': None}) as w:
            result = await w.ended(r, short=lambda row: True)
            none_too_large(result, w.f.ids[LATE])
            assert held.tries(LATE) == ['worker_pool', 'worker_alone'], held.tries(LATE)
            [answer] = w.answers()
            assert answer['through'] == w.f.ids['b.png'] and len(answer['samples']) == 3, answer
            assert (w.of_run('/fail'), w.of_run('/release')) == ([], [])
        found = short_of_time(result, w.f, {})
        assert found.computed == 3, found
        await holds_its_numbers(r, w.f, 'a.png', LATE, 'b.png')

    run_scenario(regions_world, scenario)


# --- Rules 1 and 6: how much of the time, and how many tries ---


def test_rules_1_and_6_pin_an_image_that_used_three_quarters_of_its_limit_is_named_within_two_tries(
    regions_world,
    held,
):
    """Two pictures still compute at their limit, in the pool and alone, and the reading (stood in) says their
    processes used three quarters of it, and all of it: both are too large with the reason `time` and their pixels, in
    the worker's one answer, after no more than two tries each (pool, alone). On the base they are so after the
    first."""

    async def scenario(r: Regions) -> None:
        used = {'slow.png': THREE_QUARTERS * SHORT, 'slower.png': SHORT}
        slow: dict[str, Optional[bytes]] = {
            name: held.picture(name, worker_pool_compute='asleep', worker_alone_compute='asleep') for name in used
        }
        stand_in_reading(r, held, used_by_name(used))
        async with worker_world(r, {**slow, 'a.png': None}) as w:
            result = await w.ended(r, short=lambda row: True)
            [answer] = w.answers()
            for name in used:
                entry = answer['samples'][str(w.f.ids[name])]
                assert entry == {'too_large': {'reason': 'time', 'pixels': PIXELS, 'bytes': None}}, (name, entry)
                assert len(held.tries(name)) <= 2, held.tries(name)
                too_large_for_time(result, w.f, name)
        assert (result['too_large'], result['computed'], result.get('short_of_time', 0)) == (2, 1, 0), result

    run_scenario(regions_world, scenario)


def test_rule_1_on_the_worker_just_under_three_quarters_is_not_answered(regions_world, held):
    """late.png's process alone has used just under three quarters of `image_seconds` at the limit (stood in): the
    worker does not name it, and gives the unit back. What it read is the process that computes it alone, while it was
    still there (rule 4)."""

    async def scenario(r: Regions) -> None:
        late = held.picture(LATE, worker_pool_compute='killed', worker_alone_compute='asleep')
        reading = stand_in_reading(r, held, used_by_name({LATE: THREE_QUARTERS * SHORT - 0.01}))
        async with worker_world(r, {LATE: late, 'a.png': None}) as w:
            result = await w.ended(r, short=until_given_back(w))
            w.never_answered(LATE)
            assert (len(w.of_run('/release')), w.of_run('/fail')) == (1, []), w.of_run('/fail')
        alone = {began.pid for began in held.began(LATE, 'worker_alone')}
        asked = reading.of(LATE)
        assert asked and all(one.pid in alone and one.alive for one in asked), reading.asked
        assert short_of_time(result, w.f, {}).computed == 2, result

    run_scenario(regions_world, scenario)


# --- Rules 2 and 6: starved on the worker and on the server ---


@needs_proc
def test_rule_6_images_starved_on_the_worker_and_on_the_server_are_counted_there_and_the_run_ends(regions_world, held):
    """Two of five pictures are stopped in every try, on the worker and on the server, judged by the real reading. The
    worker answers for the picture ahead of the first and for nothing else, though it had begun the others too; its
    second unit, which begins with the first, goes back. The server counts both `short_of_time`, named with their
    pixels, and computes the two others: the run ends. The worker had no more than two units of it."""

    async def scenario(r: Regions) -> None:
        actions = {
            'worker_pool_compute': 'stopped',
            'worker_alone_compute': 'stopped',
            'server_pool_compute': 'killed',
            'server_alone_compute': 'stopped',
        }
        starved = ['s1.png', 's2.png']
        pictures: dict[str, Optional[bytes]] = {'a.png': None}
        pictures.update({name: held.picture(name, **actions) for name in starved})
        pictures.update({'b.png': None, 'c.png': None})
        async with worker_world(r, pictures) as w:
            ids = [w.f.ids[name] for name in starved]
            result = await w.ended(r, short=lambda row: to_judge(row, ids))
            for name in starved:
                w.never_answered(name)
            [answer] = w.answers()
            assert set(answer['samples']) == {str(w.f.ids['a.png'])}, answer
            claims = [call for call in w.of_run('/claim') if call.status == 200]
            assert len(claims) == 2, 'more than two units of the worker'
            begun = w.reads(before=claims[1].began)
            assert {w.f.ids['b.png'], w.f.ids['c.png']} <= set(begun), begun
            assert (len(w.of_run('/release')), w.of_run('/fail')) == (1, []), w.of_run('/fail')
        for place in ('worker_pool', 'worker_alone'):
            assert len(held.tries('s1.png', place)) <= 2, held.tries('s1.png')
        assert len(held.tries('s1.png', 'server')) <= 2, held.tries('s1.png')
        found = short_of_time(result, w.f, {name: {'pixels': PIXELS} for name in starved})
        assert (found.computed, found.counted) == (3, 5), found
        await holds_its_numbers(r, w.f, 'a.png', 'b.png', 'c.png')

    run_scenario(regions_world, scenario)


# --- Rule 3: a worker's downloads keep their own words ---


def times_out(r: Regions, reached: Any) -> list[str]:
    """From now until the test ends, a request whose address `reached` says is one, and has not timed out yet, times
    out while its answer is awaited, as storage or the server gone quiet does. The addresses that did."""
    done: list[str] = []
    original = requests.Session.request

    def request(session: requests.Session, method: str, url: str, **kwargs: Any) -> requests.Response:
        if reached(url) and url not in done:
            done.append(url)
            raise requests.exceptions.ReadTimeout('stand-in: no answer in time')
        return original(session, method, url, **kwargs)

    r.monkeypatch.setattr(requests.Session, 'request', request)
    return done


@pytest.mark.parametrize('by', ['its_link', 'the_server'])
def test_rule_3_pin_a_workers_download_that_runs_out_keeps_its_own_words(regions_world, by):
    """A pin. A download of the worker's that times out was never a sample's outcome, and is not one now. By its link,
    the object is read through the server instead, and the worker answers for all. Through the server, the unit is
    reported as one failure that may pass, no answer is given, and the server computes it. Neither way is a sample too
    large or short of time."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        await prepared(r)
        limit = Limit(r)
        keys = ['o0.png', 'o1.png', 'o2.png']
        objects = {key: noise_png(index + 1) for index, key in enumerate(keys)}
        stores: dict[str, LinkStore] = {}
        if by == 'its_link':
            await signing_store(r, BUCKET, objects)
            stores[OBJECTS_HOST] = LinkStore(BUCKET, objects, SECRET)
            f = await object_farm(r, BUCKET, keys)
        else:
            f = await image_farm(r, keys)
        async with sdk_worker(r, stores=stores) as run:
            place = 'o1.png' if by == 'its_link' else f'/media/{f.ids["o1.png"]}'
            done = times_out(r, lambda url: place in url)
            job_id = await started(r, f.dataset_id)
            state = await drive(r, runner(r), job_id, limit, run=run)
            assert state == 'succeeded', await shown(r, job_id)
            assert len(done) == 1, done
            failed = [json.loads(call.sent) for call in run.transport.of('/fail')]
            answered = [call for call in run.transport.of('/complete') if call.status == 200]
            assert (len(answered), len(failed)) == ((1, 0) if by == 'its_link' else (0, 1)), (answered, failed)
            assert all(failure['retryable'] is True for failure in failed), failed
            assert run.transport.of('/release') == []
        result = (await shown(r, job_id))['result']
        assert (result['computed'], result['too_large'], result.get('short_of_time', 0)) == (3, 0, 0), result
        assert result['could_not_be_read'] == causes(), result
        for key in keys:
            await holds_numbers(r, f.ids[key], numbers_of(objects[key]))

    run_scenario(regions_world, scenario)


# --- Rules 5 and 7: what the server takes from a worker ---


def test_rule_5_pin_the_server_refuses_a_workers_short_of_time_as_an_unknown_kind(regions_world):
    """A pin: an answer that calls a sample `short_of_time` is refused whole (422 `answer_refused`), as any unknown
    kind is: only the server counts one. Nothing of it is written, no failed try is counted, and the server computes
    the unit."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        f = await image_farm(r, ['a.png', LATE])
        worker = await scripted(r)
        job_id = await started(r, f.dataset_id)
        slot = runner(r)
        await offer_made(r, slot, job_id, unit=1)
        job = await worker.claimed(job_id)
        entry = {'short_of_time': {'pixels': PIXELS, 'bytes': None}}
        refused_detail(await worker.answer(job, entries={f.ids[LATE]: entry}))
        row = await job_row(r, job_id)
        assert (row['state'], row['placement'], row['failures']) == ('queued', 'server', 0), row
        for name in f.ids:
            await spec.holds_none(r, f.ids[name])
        async with spec.upkeep(r):
            assert await run_to_end(r, slot, job_id) == 'succeeded'
        result = (await shown(r, job_id))['result']
        assert (result['computed'], result['answers_refused']['count']) == (2, 1), result

    run_scenario(regions_world, scenario)


def test_rule_7_pin_an_old_workers_too_large_for_time_is_accepted_as_today(regions_world):
    """A pin: a worker of before the change names an image too large for time; the server accepts the answer and counts
    and names it so, as it does today (the server cannot tell: the worker has to be upgraded)."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        f = await image_farm(r, ['a.png', LATE])
        worker = await scripted(r)
        job_id = await started(r, f.dataset_id)
        slot = runner(r)
        await offer_made(r, slot, job_id, unit=1)
        job = await worker.claimed(job_id)
        entry = {'too_large': {'reason': 'time', 'pixels': PIXELS, 'bytes': None}}
        await worker.answers(job, entries={f.ids[LATE]: entry})
        async with spec.upkeep(r):
            assert await run_to_end(r, slot, job_id) == 'succeeded'
        result = (await shown(r, job_id))['result']
        too_large_for_time(result, f, LATE)
        assert (result['computed'], result['too_large'], result.get('short_of_time', 0)) == (1, 1, 0), result
        assert 'answers_refused' not in result, result

    run_scenario(regions_world, scenario)


# --- Rule 9: no reading, in its two meanings ---


def test_rule_9_on_a_worker_that_can_read_no_reading_means_it_ended_by_itself_and_its_ending_is_read(
    regions_world,
    held,
):
    """The worker's machine can read (stood in), and at the limit there is no reading of three pictures' processes:
    each ends by itself in that very moment. One had answered: it is computed. One was killed, not by the worker: too
    large for memory. One crashed: it could not be decoded. None is named for time, and the worker answers for all."""

    async def scenario(r: Regions) -> None:
        endings = {
            'answers.png': 'answers_when_let_go',
            'killed.png': 'asleep',
            'crashes.png': 'exits_when_let_go',
        }
        pictures: dict[str, Optional[bytes]] = {
            name: held.picture(name, worker_pool_compute='killed', worker_alone_compute=action)
            for name, action in endings.items()
        }
        stand_in_reading(r, held, ends_as_it_is_asked(held), able=True)
        async with worker_world(r, pictures) as w:
            result = await w.ended(r, short=lambda row: True)
            by_time = [entry for entry in result['named']['too_large'] if entry['reason'] == 'time']
            assert by_time == [], ('named too large for time by a missing reading', by_time)
            answers = w.answers()
            assert (len(answers), len(w.of_run('/release'))) == (1, 0), (
                'a computing process without a reading, on a worker that can read, has ended by itself: its ending is '
                'read and the unit is answered, once; here the worker gave the unit back as starved',
                answers,
            )
            [answer] = answers
            assert len(answer['samples']) == 3, answer
            assert (w.of_run('/fail'), w.of_run('/release')) == ([], [])
        found = read_result(result)
        assert (found.computed, found.short_of_time, found.counted) == (1, 0, 3), found
        base = {name: {'id': w.f.ids[name], 'filepath': w.f.paths[name]} for name in endings}
        killed = [{**base['killed.png'], 'pixels': PIXELS, 'reason': 'memory'}]
        assert found.named['too_large'] == killed, found.named
        assert found.named['could_not_be_read'] == [{**base['crashes.png'], 'cause': 'undecodable'}], found.named
        await holds_its_numbers(r, w.f, 'answers.png')

    run_scenario(regions_world, scenario)


def test_rule_9_pin_on_a_worker_that_cannot_read_the_pool_names_the_image_at_once_as_today(regions_world, held):
    """A pin. The worker's machine cannot read (stood in): neither the outcome nor the number of tries changes.
    late.png, asleep past its limit in the pool, is too large for time after that one try."""

    async def scenario(r: Regions) -> None:
        late = held.picture(LATE, worker_pool_compute='asleep', worker_alone_compute='asleep')
        stand_in_reading(r, held, lambda asked: None, able=False)
        async with worker_world(r, {'a.png': None, LATE: late}) as w:
            result = await w.ended(r, short=lambda row: True)
            [answer] = w.answers()
            entry = answer['samples'][str(w.f.ids[LATE])]
            assert entry == {'too_large': {'reason': 'time', 'pixels': PIXELS, 'bytes': None}}, entry
        assert held.tries(LATE) == ['worker_pool'], held.tries(LATE)
        too_large_for_time(result, w.f, LATE)
        assert (result['computed'], result.get('short_of_time', 0)) == (1, 0), result

    run_scenario(regions_world, scenario)


# --- Rule 11: an ordinary image's cost ---


def test_rule_11_pin_the_worker_asks_the_reading_of_no_picture_that_ends_within_its_limit(regions_world, held):
    """A pin: a unit of ordinary pictures asks for the processor time of none of their processes."""

    async def scenario(r: Regions) -> None:
        reading = stand_in_reading(r, held, lambda asked: 0.0)
        async with worker_world(r, {'a.png': None, 'b.png': None}) as w:
            result = await w.ended(r)
            assert len(w.answers()) == 1, w.answers()
        assert (result['computed'], result['too_large']) == (2, 0), result
        assert reading.asked == [], reading.asked

    run_scenario(regions_world, scenario)


# --- Rule 12: one line for each that reaches its limit ---


def test_rule_12_the_worker_says_the_samples_id_the_seconds_used_and_the_limit(regions_world, held, capfd, caplog):
    """A limit of 4 seconds. slow.png is still computing at it alone with 3 seconds used, late.png with 2 (the reading
    stood in). For each the worker's output, printed or logged at INFO or above, has a line that holds the sample's id,
    the seconds used and the limit; the words around them are the build's."""

    async def scenario(r: Regions) -> None:
        caplog.set_level(logging.INFO)
        used = {'slow.png': 3.0, LATE: 2.0}
        pictures: dict[str, Optional[bytes]] = {
            name: held.picture(name, worker_pool_compute='killed', worker_alone_compute='asleep') for name in used
        }
        stand_in_reading(r, held, used_by_name(used))
        async with worker_world(r, pictures) as w:
            result = await w.ended(r, short=until_given_back(w), seconds=4.0)
            printed = capfd.readouterr()
        logged = [record.getMessage() for record in caplog.records if record.levelno >= logging.INFO]
        text = '\n'.join([*logged, printed.out, printed.err])
        for name, seconds in used.items():
            lines = says_it_reached_its_limit(text, w.f.ids[name], seconds, 4.0)
            assert lines, (name, w.f.ids[name], seconds, text)
        w.never_answered(LATE)
        too_large_for_time(result, w.f, 'slow.png')

    run_scenario(regions_world, scenario)
