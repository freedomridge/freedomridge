"""A compute worker computes image metrics (contract g14b), part three: what an answer may say, its check, and how it
is written (sections 6 and 7): tests T14 to T17, T27 and T28 of the contract's section 14. Written from the contract,
not from the code; the world is in image_metrics_worker_spec_helpers.py.

On the code before the change no worker can register for `image_metrics` (400), so every test here fails there.
"""

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Optional

import pytest

from backend.tests import image_metrics_seams as seams
from backend.tests import test_image_metrics_spec as spec
from backend.tests.image_metrics_worker_spec_helpers import (
    SECRET,
    LinkStore,
    ScriptedWorker,
    answer_file,
    assert_not_offered,
    ended,
    holds_numbers,
    image_farm,
    job_row,
    models_dir,
    noise_png,
    numbers_of,
    object_farm,
    offer_made,
    outcome_of,
    pause_passes,
    ready_now,
    refused_detail,
    run_to_end,
    runner,
    scripted,
    shown,
    signing_store,
    started,
    step,
)
from backend.tests.test_access_rule_spec import ADMIN
from backend.tests.test_image_metrics_spec import METRICS, Farm, Outcome, causes, holds_none, holds_the_numbers_of
from backend.tests.test_regions_spec import Regions
from backend.tests.test_write_keeps_type_spec import plant

database = spec.database
regions_world = spec.regions_world
pytestmark = spec.pytestmark

# p0, p1, held (the eight numbers already: decided without reading, so not among the unit's ids), p2, p3.
FARM = ['p0.png', 'p1.png', 'held.png', 'p2.png', 'p3.png']
TO_READ = ['p0.png', 'p1.png', 'p2.png', 'p3.png']
SENTINEL = 123456.789
# Rule 6.3's bound on an answer's file: 4,096 bytes plus 512 for each id the unit asks to read.
BOUND_BASE, BOUND_PER_ID = 4096, 512


async def claimed_unit(
    r: Regions,
    *,
    one_a_unit: bool = False,
) -> tuple[Farm, ScriptedWorker, Any, str, dict, list[int]]:
    """FARM, a free worker, a run, its first unit offered and claimed: (farm, worker, slot, job id, job, unit ids)."""
    models_dir(r)
    f = await image_farm(r, FARM, metadata={'held.png': dict.fromkeys(METRICS, 1.5)})
    if one_a_unit:
        seams.one_sample_a_unit(r)
    worker = await scripted(r)
    job_id = await started(r, f.dataset_id)
    slot = runner(r)
    content = await offer_made(r, slot, job_id, unit=1)
    job = await worker.claimed(job_id)
    return f, worker, slot, job_id, job, list(content['ids'])


def wrong_answer(case: str, ids: list[int], right: dict[int, dict[str, Any]], outside: int) -> bytes:
    """T14's wrong answer `case`, made from the right one; `outside`, an id that is not the unit's (the held sample,
    between its ids)."""
    entries = {sample_id: json.loads(json.dumps(entry)) for sample_id, entry in right.items()}
    first, through = ids[0], ids[-1]
    numbers = entries[first]['computed']
    if case == 'an_id_that_is_not_the_units':
        entries[outside] = entries[first]
    elif case == 'a_missing_id':
        del entries[ids[1]]
    elif case == 'an_extra_id':
        through = ids[-2]  # the last id is the unit's, but past `through`
    elif case == 'a_ninth_key':
        numbers['sharpness'] = 1.0
    elif case == 'a_missing_key':
        del numbers['entropy']
    elif case.startswith('not_finite_') or case in ('true_for_a_number', 'false_for_a_number'):
        numbers['brightness'] = SENTINEL
    elif case == 'through_not_one_of_the_units_ids':
        through = ids[-1] + 1000
    else:
        assert case == 'a_file_over_the_bound', case
    raw = answer_file(through, entries)
    tokens = {
        'not_finite_nan': 'NaN',
        'not_finite_infinity': 'Infinity',
        'not_finite_minus_infinity': '-Infinity',
        'not_finite_too_large': '1e999',
        'true_for_a_number': 'true',
        'false_for_a_number': 'false',
    }
    if case in tokens:
        raw = raw.replace(repr(SENTINEL).encode(), tokens[case].encode())
        assert tokens[case].encode() in raw
    if case == 'a_file_over_the_bound':
        # Valid JSON one byte over 6.3's bound: 4,096 bytes plus 512 for each id the unit asks to read.
        over = BOUND_BASE + BOUND_PER_ID * len(ids) + 1
        assert len(raw) < over, (len(raw), over)
        raw = raw[:-1] + b' ' * (over - len(raw)) + raw[-1:]
        assert len(raw) == over
    return raw


WRONG = (
    'an_id_that_is_not_the_units',
    'a_missing_id',
    'an_extra_id',
    'a_ninth_key',
    'a_missing_key',
    'not_finite_nan',
    'not_finite_infinity',
    'not_finite_minus_infinity',
    'not_finite_too_large',
    'true_for_a_number',
    'false_for_a_number',
    'through_not_one_of_the_units_ids',
    'a_file_over_the_bound',
)


@pytest.mark.parametrize('case', WRONG)
def test_t14_each_wrong_answer_is_refused_with_422_writes_nothing_and_the_server_has_the_job_at_once(
    regions_world,
    case,
):
    """T14 (rules 4.2, 6.1, 7.1, 16.2 with review 4, 16.5): each wrong answer, alone, is refused by `complete` with
    422 `answer_refused` and its reason: an id that is not the unit's; a missing id; an extra id (past `through`); a
    ninth key; a missing key; a number that is not finite (NaN, Infinity, -Infinity, and a number too large to be
    finite); a true or a false for a number; `through` not one of the unit's ids; a file one byte over 6.3's bound
    (17.9: the upload may refuse it, 413, and `complete` answers 422). Nothing is
    written, no failed try is counted, no lease is left, the worker holds nothing, and a runner has the job at once.
    The run ends with `answers_refused` {count 1, the reason}."""

    async def scenario(r: Regions) -> None:
        f, worker, slot, job_id, job, ids = await claimed_unit(r)
        assert len(ids) == len(TO_READ) and f.ids['held.png'] not in ids, ids
        right = await worker.right(job, ids)
        reason = refused_detail(await worker.answer(job, raw=wrong_answer(case, ids, right, f.ids['held.png'])))
        row = await job_row(r, job_id)
        assert (row['state'], row['placement'], row['failures'], row['lease_token']) == ('queued', 'server', 0, None)
        assert await worker.holds() is None
        for name in TO_READ:
            await holds_none(r, f.ids[name])
        async with spec.upkeep(r):
            assert await step(slot), 'the server did not have the job at once'
            assert await run_to_end(r, slot, job_id) == 'succeeded'
        found, refused = await ended(r, job_id)
        assert refused == {'count': 1, 'last_reason': reason}, refused
        assert (found.computed, found.had_numbers) == (len(TO_READ), 1), found

    regions_world(scenario)


def test_t14_the_result_counts_every_refused_answer_and_names_the_last_reason(regions_world):
    """T14, 16.5: two answers of the run refused (a ninth key, then a missing key, one unit each): the result's
    `answers_refused` counts two and names the second's reason."""

    async def scenario(r: Regions) -> None:
        f, worker, slot, job_id, job, ids = await claimed_unit(r, one_a_unit=True)
        right = await worker.right(job, ids)
        refused_detail(await worker.answer(job, raw=wrong_answer('a_ninth_key', ids, right, f.ids['held.png'])))
        async with spec.upkeep(r):
            assert await step(slot)
            # The pause shortened for the second offer only: after the second refusal the server ends the run alone.
            async with pause_passes(r, job_id):
                second = await offer_made(r, slot, job_id, unit=2)
            job = await worker.claimed(job_id)
            right = await worker.right(job, second['ids'])
            raw = wrong_answer('a_missing_key', second['ids'], right, f.ids['held.png'])
            last = refused_detail(await worker.answer(job, raw=raw))
            assert await run_to_end(r, slot, job_id) == 'succeeded'
        _, refused = await ended(r, job_id)
        assert refused == {'count': 2, 'last_reason': last}, refused

    regions_world(scenario)


BUCKET = 'g14b-refusing'
KEYS = ['o0.png', 'o1.png', 'o2.png']


@pytest.mark.parametrize('servers_own_reads', ['work', 'are_refused_alike_too'])
def test_t15_links_refused_alike_make_a_refused_answer_and_only_the_servers_own_reads_judge_storage(
    regions_world,
    servers_own_reads,
):
    """T15 (rules 7.3, 7.7, review 1 M3): every link of a unit is refused the same way (AccessDenied): the worker's
    answer, every read refused alike, is a refused answer (422), nothing written. Where the server's own reads work,
    the run finishes on the server with every object computed and `answers_refused` counting one. Where they are
    refused alike too, g14 2.3 holds as today: each server unit is a failed try (storage as a whole), and the run
    fails after the queue's limit, saying what storage answered; though the worker stays free, no unit is offered
    meanwhile (17.13: the 10 minutes start when the server's handler first holds the job again, and its failing
    units do not undo that)."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        objects = {key: noise_png(index + 1) for index, key in enumerate(KEYS)}
        store = await signing_store(r, BUCKET, objects)
        if servers_own_reads == 'are_refused_alike_too':
            store.server_refuses['*'] = 'AccessDenied'
        f = await object_farm(r, BUCKET, KEYS)
        links = LinkStore(BUCKET, objects, SECRET, every='AccessDenied')
        worker = await scripted(r)
        worker.fetch = links.answer
        job_id = await started(r, f.dataset_id)
        slot = runner(r)
        async with spec.upkeep(r):
            await offer_made(r, slot, job_id, unit=1)
            job = await worker.claimed(job_id)
            refused_detail(await worker.answer(job))
            assert links.bad == [] and len(links.fetches) == len(KEYS), (links.bad, links.fetches)
            for key in KEYS:
                await holds_none(r, f.ids[key])
            if servers_own_reads == 'work':
                assert await run_to_end(r, slot, job_id) == 'succeeded'
                found, refused = await ended(r, job_id)
                assert found.computed == len(KEYS) and refused is not None and refused['count'] == 1, (found, refused)
                for key in KEYS:
                    await holds_numbers(r, f.ids[key], numbers_of(objects[key]))
                return
            assert await run_to_end(r, slot, job_id) == 'failed'
        failed = await shown(r, job_id)
        assert 'AccessDenied' in json.dumps(failed['error']), failed['error']
        for key in KEYS:
            await holds_none(r, f.ids[key])

    regions_world(scenario)


T16 = [
    'memory.png',
    'time.png',
    'short.png',
    'gone.png',
    'denied.png',
    'guard.png',
    'broken.png',
    'stranger.png',
    'stranger.txt',
    'fine.png',
]


def t16_entries(f: Farm) -> dict[int, dict[str, Any]]:
    """Each allowed entry of 16.2 but `computed`, by sample."""
    entries: dict[str, dict[str, Any]] = {
        'memory.png': {'too_large': {'reason': 'memory', 'pixels': 4_000_000, 'bytes': None}},
        'time.png': {'too_large': {'reason': 'time', 'pixels': None, 'bytes': 1234}},
        'short.png': {
            'short_of_memory': {'needed': 900_000_000, 'free': 100_000_000, 'pixels': 30_000_000, 'bytes': None},
        },
        'gone.png': {'not_read': {'cause': 'missing', 'code': None}},
        'denied.png': {'not_read': {'cause': 'refused', 'code': 'AccessDenied'}},
        'guard.png': {'not_read': {'cause': 'size_guard', 'code': None}},
        'broken.png': {'not_read': {'cause': 'undecodable', 'code': None}},
        'stranger.png': {'not_read': {'cause': 'unidentified', 'code': None}},
        'stranger.txt': {'not_read': {'cause': 'unidentified', 'code': None}},
    }
    return {f.ids[name]: entry for name, entry in entries.items()}


def test_t16_each_allowed_entry_is_counted_as_the_servers_own_would_be(regions_world):
    """T16 (rules 6.1, 6.2, 7.4): an answer with each allowed entry is accepted and counted as a server unit's
    outcomes are: too large by memory (its pixels) and by time (its bytes), short of memory (needed, free, pixels),
    could not be read for each cause (missing, refused, the size guard, undecodable), "not identified" as cannot be
    decoded for an image and as not an image for a sample of unknown kind; the one computed is stored. Each is named
    as g14's result names it."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        f = await image_farm(r, T16)
        worker = await scripted(r)
        job_id = await started(r, f.dataset_id)
        slot = runner(r)
        async with spec.upkeep(r):
            content = await offer_made(r, slot, job_id, unit=1)
            assert sorted(content['ids']) == sorted(f.ids.values()), content
            job = await worker.claimed(job_id)
            await worker.answers(job, entries=t16_entries(f))
            assert await run_to_end(r, slot, job_id) == 'succeeded'
        found, refused = await ended(r, job_id)
        assert refused is None, refused
        assert (found.computed, found.too_large, found.short_of_memory, found.not_an_image) == (1, 2, 1, 1), found
        assert found.could_not_be_read == causes(missing=1, refused=1, size_guard=1, undecodable=2), found
        assert found.counted == len(T16), found
        await holds_the_numbers_of(r, f, 'fine.png')

        def named(kind: str, name: str) -> dict[str, Any]:
            return found.entry(kind, f.ids[name])

        base = {name: {'id': f.ids[name], 'filepath': f.paths[name]} for name in T16}
        assert named('too_large', 'memory.png') == {**base['memory.png'], 'pixels': 4_000_000, 'reason': 'memory'}
        assert named('too_large', 'time.png') == {**base['time.png'], 'bytes': 1234, 'reason': 'time'}
        short = {'needed': 900_000_000, 'free': 100_000_000, 'pixels': 30_000_000}
        assert named('short_of_memory', 'short.png') == {**base['short.png'], **short}
        for name, cause in (
            ('gone.png', 'missing'),
            ('denied.png', 'refused'),
            ('guard.png', 'size_guard'),
            ('broken.png', 'undecodable'),
            ('stranger.png', 'undecodable'),
        ):
            assert named('could_not_be_read', name) == {**base[name], 'cause': cause}, name
        assert named('not_an_image', 'stranger.txt') == base['stranger.txt']
        for name in T16[:-1]:
            await holds_none(r, f.ids[name])

    regions_world(scenario)


# A farm of every kind of outcome a run counts: images, a text file (not an image), a missing file, a sample with the
# numbers, a sample whose brightness holds a text (holds something else).
T17 = ['i0.png', 'i1.png', 'notes.txt', 'i2.png', 'lost.png', 'had.png', 'i3.png', 'other.png', 'i4.png', 'i5.png']


async def t17_farm(r: Regions, name: str) -> Farm:
    f = await image_farm(r, T17, metadata={'had.png': dict.fromkeys(METRICS, 2.5)}, name=name)
    await plant(r, f.ids['other.png'], 'brightness', 'bright')
    return f


def comparable(found: Outcome, f: Farm) -> dict[str, Any]:
    """A result with its sample ids and paths as the farm's names, so two farms' results compare."""
    names = {sample_id: name for name, sample_id in f.ids.items()}
    named = {
        kind: [{**entry, 'id': names[entry['id']], 'filepath': names[entry['id']]} for entry in entries]
        for kind, entries in found.named.items()
    }
    # The ranges' readiness is the statistics pass's timing, not the run's counting: left out.
    return {**{key: value for key, value in found.__dict__.items() if key != 'ranges'}, 'named': named}


async def reference(r: Regions) -> dict[str, Any]:
    """The result of a server-only run over the same farm (no worker registered yet)."""
    f = await t17_farm(r, 'reference')
    job_id = await started(r, f.dataset_id)
    slot = runner(r)
    async with spec.upkeep(r):
        assert await run_to_end(r, slot, job_id) == 'succeeded'
    found, _ = await ended(r, job_id)
    return comparable(found, f)


def test_t17_through_before_the_units_end_leaves_the_rest_to_the_next_unit_none_twice_none_skipped(regions_world):
    """T17 (rules 5.1, 7.4): each answer stops at the unit's second id; the rest is the next unit's, which starts at
    the first id after `through`. Over the whole run no sample is answered twice, none is skipped, and every count is
    the same as a server-only run's over the same farm."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        expected = await reference(r)
        f = await t17_farm(r, 'worker')
        worker = await scripted(r)
        job_id = await started(r, f.dataset_id)
        slot = runner(r)
        answered: list[int] = []
        previous: Optional[int] = None

        async def partly(job: dict[str, Any]) -> None:
            nonlocal previous
            ids = (await worker.unit(job))['ids']
            if previous is not None:
                assert ids[0] > previous, (previous, ids)
            through = ids[1] if len(ids) > 1 else ids[0]
            answered.extend(sample_id for sample_id in ids if sample_id <= through)
            previous = through
            await worker.answers(job, through=through)

        async with spec.upkeep(r):
            assert await run_to_end(r, slot, job_id, worker=worker, on_offer=partly) == 'succeeded'
        assert len(answered) == len(set(answered)), answered
        # Every sample was answered for but the one decided without reading (17.12: a missing local file is found
        # when it is read, and answered "not read, missing").
        assert set(answered) == set(f.ids.values()) - {f.ids['had.png']}, (answered, f.ids)
        found, refused = await ended(r, job_id)
        assert refused is None and comparable(found, f) == expected, (comparable(found, f), expected)

    regions_world(scenario)


def test_t17_units_alternating_between_a_worker_and_the_server_count_as_a_server_only_run(regions_world):
    """T17: one sample a unit, and units alternating between the worker and the server, keyed on what happened (not
    on steps, 17.14): the worker is heard from until it has answered a unit, then silent until a sample it did not
    answer has been given numbers by the server, then heard from again. Every count is the same as a server-only
    run's over the same farm, and both the worker (two units or more) and the server (two samples or more)
    computed."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        expected = await reference(r)
        seams.one_sample_a_unit(r)
        f = await t17_farm(r, 'alternating')
        worker = await scripted(r)
        job_id = await started(r, f.dataset_id)
        slot = runner(r)
        answered: list[int] = []
        units = 0
        had_them = {f.ids['had.png']}  # holds the numbers from the start

        async def by_the_server_so_far() -> set[int]:
            rows = await r.database.fetch(
                "SELECT id FROM samples WHERE dataset_id = $1 AND jsonb_typeof(metadata -> 'entropy') = 'number'",
                f.dataset_id,
            )
            return {row['id'] for row in rows} - had_them - set(answered)

        async with spec.upkeep(r):
            heard = True
            server_before: set[int] = set()
            deadline = time.monotonic() + 240
            while (row := await job_row(r, job_id))['state'] not in ('succeeded', 'failed', 'cancelled'):
                assert time.monotonic() < deadline, row
                if row['state'] == 'queued' and row['placement'] == 'compute':
                    job = await worker.claimed(job_id)
                    answered.extend((await worker.unit(job))['ids'])
                    await worker.answers(job)
                    units += 1
                    heard, server_before = False, await by_the_server_so_far()
                    continue
                if not heard and await by_the_server_so_far() - server_before:
                    heard = True  # the server has computed a sample since the worker's last unit
                await (worker.heard_now() if heard else worker.silent())
                await ready_now(r, job_id)
                if not await step(slot):
                    await asyncio.sleep(0.05)
        assert units >= 2 and len(answered) == len(set(answered)), (units, answered)
        by_the_server = set(f.ids.values()) - had_them - set(answered)
        assert len(by_the_server) >= 2, (answered, f.ids)
        found, refused = await ended(r, job_id)
        assert refused is None and comparable(found, f) == expected, (comparable(found, f), expected)

    regions_world(scenario)


@pytest.mark.parametrize('recompute', [False, True], ids=['fill_in_what_is_missing', 'compute_again_for_all'])
def test_t27_through_a_worker_compute_again_for_all_overwrites_and_the_default_fills_only_what_is_missing(
    regions_world,
    recompute,
):
    """T27 (rule 7.4, g14 2.4): through a worker, the default run fills in only the keys a sample lacks (a brightness
    of 7.5 stays) and leaves a sample with all eight alone (it is not among the unit's ids); "compute again for all"
    writes all eight of both, as on the server."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        f = await image_farm(
            r,
            ['part.png', 'full.png'],
            metadata={'part.png': {'brightness': 7.5}, 'full.png': dict.fromkeys(METRICS, 1.5)},
        )
        worker = await scripted(r)
        job_id = await started(r, f.dataset_id, recompute=recompute)
        slot = runner(r)
        async with spec.upkeep(r):
            content = await offer_made(r, slot, job_id, unit=1)
            expected_ids = sorted(f.ids.values()) if recompute else [f.ids['part.png']]
            assert content['ids'] == expected_ids, content
            await worker.answers(await worker.claimed(job_id))
            assert await run_to_end(r, slot, job_id) == 'succeeded'
        part = numbers_of(Path(f.paths['part.png']).read_bytes())
        if recompute:
            await holds_numbers(r, f.ids['part.png'], part)
            await holds_numbers(r, f.ids['full.png'], numbers_of(Path(f.paths['full.png']).read_bytes()))
        else:
            await holds_numbers(r, f.ids['part.png'], {**part, 'brightness': 7.5})
            await holds_numbers(r, f.ids['full.png'], dict.fromkeys(METRICS, 1.5))

    regions_world(scenario)


@pytest.mark.parametrize('meanwhile', ['a_fields_type_changed', 'a_sample_deleted', 'a_number_written_by_someone'])
def test_t28_what_changed_between_offer_and_writing_is_judged_at_writing_as_today(regions_world, meanwhile):
    """T28 (rule 7.4): between the offer and the server's writing of the answer, brightness is made a text field (the
    run fails with g14 9.5's answer, nothing of the unit written), a sample is deleted (counted gone), or someone
    writes a brightness of 1.0 into a sample (it stays; the other keys are written from the answer)."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        f = await image_farm(r, ['p0.png', 'p1.png', 'p2.png'], metadata={'p0.png': {'brightness': 7.5}})
        worker = await scripted(r)
        job_id = await started(r, f.dataset_id)
        slot = runner(r)
        async with spec.upkeep(r):
            await offer_made(r, slot, job_id, unit=1)
            job = await worker.claimed(job_id)
            if meanwhile == 'a_fields_type_changed':
                changed = await r.call(
                    ADMIN,
                    'PATCH',
                    f'/api/datasets/{f.dataset_id}/fields/brightness/type',
                    json={'field_type': 'string'},
                )
                assert changed.is_success, changed.text
            elif meanwhile == 'a_sample_deleted':
                gone = await r.call(ADMIN, 'DELETE', f"/api/datasets/{f.dataset_id}/samples/{f.ids['p1.png']}")
                assert gone.is_success, gone.text
            else:
                written = await r.call(
                    ADMIN,
                    'PATCH',
                    f"/api/datasets/{f.dataset_id}/samples/{f.ids['p1.png']}",
                    json={'metadata': {'brightness': 1.0}},
                )
                assert written.is_success, written.text
            await worker.answers(job)  # the check is the answer's shape (7.1, 7.2): accepted
            state = await run_to_end(r, slot, job_id)
        if meanwhile == 'a_fields_type_changed':
            assert state == 'failed', await shown(r, job_id)
            error = json.dumps((await shown(r, job_id))['error'])
            assert all(word in error for word in (spec.CODE, 'brightness', 'string')), error
            await holds_none(r, f.ids['p1.png'])
            return
        assert state == 'succeeded', await shown(r, job_id)
        found, _ = outcome_of((await shown(r, job_id))['result'])
        p1 = numbers_of(Path(f.paths['p1.png']).read_bytes())
        if meanwhile == 'a_sample_deleted':
            assert (found.gone, found.computed) == (1, 2), found
            assert await r.database.fetchval('SELECT count(*) FROM samples WHERE id = $1', f.ids['p1.png']) == 0
        else:
            assert found.computed == 3, found
            await holds_numbers(r, f.ids['p1.png'], {**p1, 'brightness': 1.0})

    regions_world(scenario)


def test_t17_outcomes_the_offer_decided_after_through_are_counted_once_in_a_later_unit(regions_world):
    """Rule 7.4 (review 1, nit 1): outcomes the offer decided for ids after `through` are not counted, and those ids
    come again in the next unit: a sample with the numbers after `through` is counted once, as having them, over the
    run."""

    async def scenario(r: Regions) -> None:
        f, worker, slot, job_id, job, ids = await claimed_unit(r)
        await worker.answers(job, through=ids[1])  # held.png (decided: had the numbers) lies after ids[1]
        async with spec.upkeep(r):
            assert await run_to_end(r, slot, job_id, worker=worker, on_offer=worker.answers) == 'succeeded'
        found, _ = await ended(r, job_id)
        assert (found.had_numbers, found.computed, found.counted) == (1, len(TO_READ), len(FARM)), found
        await assert_not_offered(r, job_id)

    regions_world(scenario)
