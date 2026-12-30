"""A compute worker computes image metrics (contract g14b), part five: the real SDK worker (`python -m fridge.worker`,
its `main` in a thread of the test, sections 5, 8.4, 8.5, 10.3 and 17): tests T2 (its numbers equal the server's bit
for bit), T15 (refused alike, from the worker's side), T21, T22, T25, T26, T30, T33 and T34 (it keeps to the bound) of
the contract's section 14. Written from the contract, not from the code; the world is in
image_metrics_worker_spec_helpers.py (`sdk_worker`: its HTTP answered by the app, a link's host by a stand-in store,
an unreachable host by a connect timeout; nothing reaches a network). The worker's memory numbers, computing steps
and connect timeout are stood in through `fridge.image_metrics_worker` (17.3, 17.4, 17.15).

Every test here needs the SDK worker, which is built last; on the code before the change the worker cannot register
for `image_metrics` (422 for two kinds) and stops, or `fridge.image_metrics_worker` is not there, so each fails there.
The pins: the worker started without `--kinds` registers for map re-fits alone, and `fridge.worker.KINDS` stays the
map re-fit.
"""

import json
import logging
import os
import time
from pathlib import Path
from typing import Any, List, Optional

import fridge.image_metrics_compute
import pytest
from fastapi import FastAPI, HTTPException, Response
from fridge import worker as sdk
from pydantic import BaseModel, Field

from backend import image_metrics
from backend.tests import image_metrics_seams as seams
from backend.tests import image_metrics_worker_spec_helpers as helpers
from backend.tests import test_image_metrics_spec as spec
from backend.tests.image_metrics_corpus import corpus
from backend.tests.image_metrics_worker_spec_faults import (
    alone_exiting,
    alone_hanging,
    alone_killed,
    alone_memory_error,
    compute_exiting,
    compute_hanging,
    compute_killed,
    compute_memory_error,
)
from backend.tests.image_metrics_worker_spec_helpers import (
    FALLBACK_LINE,
    KIND,
    OBJECTS_HOST,
    REFIT,
    SECRET,
    UNREACHABLE_ENDPOINT,
    UNREACHABLE_HOST,
    LinkStore,
    SdkRun,
    Transport,
    answered_ids,
    doomed_png,
    ended,
    holds_numbers,
    image_farm,
    job_row,
    logged,
    message,
    models_dir,
    noise_png,
    numbers_of,
    object_farm,
    pinned,
    png_of,
    run_with_sdk,
    sdk_worker,
    signing_store,
    started,
    stored_text,
    until,
    worker_memory,
    worker_module,
    worker_steps,
)
from backend.tests.test_image_metrics_spec import causes
from backend.tests.test_regions_spec import Regions

database = spec.database
regions_world = spec.regions_world
pytestmark = spec.pytestmark


def all_answered_by_the_worker(transport: Transport, ids: list[int]) -> None:
    """Every sample of the run was answered by the SDK worker in an accepted answer, once (none fell back to the
    server), and it reported no failure."""
    answered = answered_ids(transport)
    assert sorted(answered) == sorted(ids), (answered, ids)
    assert transport.of('/fail') == [], [call.sent for call in transport.of('/fail')]


async def worker_run(r: Regions, dataset_id: int, **options: Any) -> tuple[str, SdkRun]:
    """A run of the dataset worked on by the SDK worker (`options` as sdk_worker takes them) and a live server runner
    (spec.upkeep(runs_too=True)) until it ends: (its state, the worker's run)."""
    async with spec.upkeep(r, runs_too=True):
        async with sdk_worker(r, **options) as run:
            job_id = await started(r, dataset_id)
            run.job_id = job_id
            state = await run_with_sdk(r, run, job_id)
    return state, run


def corpus_files(folder: Path) -> list[str]:
    """The corpus of rule 3.1's images (image_metrics_corpus), each in a file: PNG, or TIFF for the modes PNG does not
    keep (32-bit and float). Their names."""
    folder.mkdir(parents=True, exist_ok=True)
    names = []
    for index, (_, make) in enumerate(corpus()):
        image = make()
        tiff = image.mode in ('I', 'F')
        name = f'c{index:03d}.{"tif" if tiff else "png"}'
        image.save(folder / name, format='TIFF' if tiff else 'PNG')
        names.append(name)
    return names


def test_t02_the_sdk_workers_numbers_for_the_corpus_equal_a_server_runs_bit_for_bit(regions_world):
    """T2 (rules 5.6, 7.5): the corpus's images, in two datasets. One is run on the server alone (no worker); the
    other by the SDK worker, which answers every unit. Each image's eight values, as the database spells them, are the
    same in both."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        root, _ = spec.roots(r)
        names = corpus_files(root / 'corpus')
        seams.memory_budget(r, 1024**3)
        datasets = {}
        for label in ('server', 'worker'):
            dataset_id = await spec.new_dataset(r, f'corpus-{label}')
            ids = await spec.add_samples(
                r,
                dataset_id,
                [{'filepath': str(root / 'corpus' / name), 'metadata': {}} for name in names],
            )
            datasets[label] = (dataset_id, dict(zip(names, ids)))
        server_job = await started(r, datasets['server'][0])
        async with spec.upkeep(r):
            assert await spec.run_out(r, spec.unit_worker(r), server_job) == 'succeeded'
        state, run = await worker_run(r, datasets['worker'][0])
        assert state == 'succeeded'
        all_answered_by_the_worker(run.transport, list(datasets['worker'][1].values()))
        for name in names:
            on_server = await stored_text(r, datasets['server'][1][name])
            by_worker = await stored_text(r, datasets['worker'][1][name])
            assert by_worker == on_server, (name, by_worker, on_server)

    regions_world(scenario)


BUCKET = 'g14b-sdk'


def objects_of(keys: list[str]) -> dict[str, bytes]:
    return {key: noise_png(index + 1) for index, key in enumerate(keys)}


def fetched(links: LinkStore, key: str) -> set[str]:
    """Every address of `key` the store was asked for."""
    return {url for fetched_key, _, url in links.fetches if fetched_key == key}


def first_answer_ids(transport: Transport) -> list[int]:
    """The sample ids of the first answer `complete` accepted."""
    answered = answered_ids(transport)
    uploads = [call for call in transport.calls if call.method == 'PUT' and call.path.endswith('/files/answer.json')]
    first = [call for call in transport.of('/complete') if call.status == 200][0]
    before = [upload for upload in uploads if upload.began <= first.began][-1]
    ids = [int(key) for key in json.loads(before.sent)['samples']]
    assert set(ids) <= set(answered)
    return ids


def test_t21_links_whose_host_cannot_be_reached_are_read_through_the_server_within_the_time_box(regions_world):
    """T21 (rules 8.5, 17.15): every link of the unit is for a host that cannot be reached; a try times out connecting
    after the worker's connect timeout (`fridge.image_metrics_worker.LINK_CONNECT_SECONDS`, set to 0.5 here: no try
    asks for more). The unit's time box is 10 seconds (WORKER_UNIT_SECONDS); its 40 samples would take 20 seconds at
    one timeout each. The SDK worker reads them through the server after the first host it cannot reach (no try
    begins after the first timed out), answers the whole unit at once within its time box, and their numbers are
    stored."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        r.monkeypatch.setattr(image_metrics, 'WORKER_UNIT_SECONDS', 10)
        r.monkeypatch.setattr(worker_module(), 'LINK_CONNECT_SECONDS', 0.5)
        keys = [f'far{index}.png' for index in range(40)]
        objects = objects_of(keys)
        await signing_store(r, BUCKET, objects, endpoint=UNREACHABLE_ENDPOINT)
        f = await object_farm(r, BUCKET, keys)
        state, run = await worker_run(r, f.dataset_id, unreachable={UNREACHABLE_HOST: 3.0})
        assert state == 'succeeded'
        all_answered_by_the_worker(run.transport, list(f.ids.values()))
        tries = run.transport.unreachable_tries
        assert tries, 'the worker never tried a link'
        assert all(connect is not None and float(connect) <= 0.5 for _, _, connect in tries), tries
        first_timeout = min(ended_at for _, ended_at, _ in tries)
        assert all(began <= first_timeout + 0.05 for began, _, _ in tries), tries
        assert sorted(first_answer_ids(run.transport)) == sorted(f.ids.values())
        claims = [call for call in run.transport.of('/claim') if call.status == 200]
        completes = [call for call in run.transport.of('/complete') if call.status == 200]
        assert completes[0].began - claims[0].ended <= 10 + 3, (claims[0].ended, completes[0].began)
        for key in keys:
            await holds_numbers(r, f.ids[key], numbers_of(objects[key]))

    regions_world(scenario)


def test_t22_a_link_answered_404_is_missing_any_403_refused_and_a_token_expired_answer_is_asked_again_once(
    regions_world,
    capfd,
    caplog,
):
    """T22 (rule 8.4, 17.6): one object is not in the store (its link answers 404 NoSuchKey: missing); three are
    refused, each answered 403 with its own code, credentials codes included (AccessDenied, InvalidAccessKeyId,
    SignatureDoesNotMatch: refused); two answer a token-expired answer first (`ExpiredToken`, once at 400 as AWS
    sends it, once at 403): the worker asks for a fresh link once and reads it again, each read exactly twice. Every
    link it uses verifies; the others are computed; the answer is accepted (the refusals are not all alike). Nothing
    the worker printed or logged (8.6: any record of INFO or above, and any of its own) holds a link (rules 5.7,
    8.6)."""

    async def scenario(r: Regions) -> None:
        caplog.set_level(logging.DEBUG)
        models_dir(r)
        keys = [
            'ok0.png',
            'ok1.png',
            'ok2.png',
            'gone.png',
            'denied.png',
            'badkey.png',
            'badsig.png',
            'expired.png',
            'expired403.png',
        ]
        objects = objects_of(keys)
        del objects['gone.png']
        await signing_store(r, BUCKET, objects)
        script: dict[str, list[Optional[str]]] = {
            'denied.png': ['AccessDenied'] * 5,
            'badkey.png': ['InvalidAccessKeyId'] * 5,
            'badsig.png': ['SignatureDoesNotMatch'] * 5,
            'expired.png': ['ExpiredToken'],
            'expired403.png': ['ExpiredToken@403'],
        }
        links = LinkStore(BUCKET, objects, SECRET, script=script)
        f = await object_farm(r, BUCKET, keys)
        state, run = await worker_run(r, f.dataset_id, stores={OBJECTS_HOST: links})
        assert state == 'succeeded'
        assert links.bad == [], links.bad
        all_answered_by_the_worker(run.transport, list(f.ids.values()))
        found, refused = await ended(r, run.job_id)
        assert refused is None, refused
        assert found.computed == 5 and found.could_not_be_read == causes(missing=1, refused=3), found
        for key in ('denied.png', 'badkey.png', 'badsig.png'):
            assert found.entry('could_not_be_read', f.ids[key])['cause'] == 'refused', key
        asked = [json.loads(call.sent)['ids'] for call in run.transport.of('/links')]
        for key in ('expired.png', 'expired403.png'):
            # Read exactly twice (8.4: asked again once; no failure for storage as a whole, above). How often its id
            # is named in links requests is not fixed (8.1: a request may name the samples after it too): at least
            # twice. "Asked again" is shown by the calls' own times, never by the addresses (a link asked again
            # within the same second is the same address): a links request naming the id began after the first
            # read came back, and the second read began after that request was answered.
            assert links.count(key) == 2, (key, links.fetches)
            assert sum(ids.count(f.ids[key]) for ids in asked) >= 2, (key, asked)
            reads = [call for call in run.transport.calls if call.method == 'GET' and call.url in fetched(links, key)]
            reads.sort(key=lambda call: call.began)
            assert len(reads) == 2, (key, len(reads))
            again = []
            for call in run.transport.of('/links'):
                named = f.ids[key] in json.loads(call.sent)['ids']
                if named and call.began >= reads[0].ended and call.ended <= reads[1].began:
                    again.append(call)
            assert again, (key, 'no links request between the two reads')
            await holds_numbers(r, f.ids[key], numbers_of(objects[key]))
        printed = capfd.readouterr()
        said = printed.out + printed.err + logged(caplog.records)  # 8.6: printed, and logged as 8.6 says it
        assert 'X-Amz-Signature' not in said and 'X-Amz-Credential' not in said, said
        for _, _, url in links.fetches:
            assert url not in said, url

    regions_world(scenario)


class MovedOn:
    """The clock of the worker and of the test's helpers: the machine's own, moved on by `by` seconds."""

    def __init__(self) -> None:
        self.by = 0.0

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)

    def monotonic(self) -> float:
        return time.monotonic() + self.by


class FirstReadIsLong(LinkStore):
    """Its first answer comes 36 seconds late on `clock` (`delay` on the machine's: the others get their links in it).
    Until a host's first answer the worker reads nothing else there, so the clock moves while no link lies between the
    worker's look at its age and its use."""

    clock: MovedOn

    def answer(self, url: str) -> tuple[int, bytes, Optional[str]]:
        answered = super().answer(url)
        self.delay, self.clock.by = 0.0, 36.0
        return answered


def test_t22_a_link_past_half_its_life_is_never_used_the_worker_asks_again(regions_world):
    """T22 (rule 8.4): links live 60 seconds (LINK_SECONDS); the first read by link takes 36 seconds of the worker's
    clock, while the others wait for it; the unit has more samples than a machine reads at once, so later reads come
    after their first links are past half their life. The worker never sends a link more than half its seconds after it
    got it (so never one past its expiry) and asks again for the ones it has not used in time; every sample is
    computed."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        r.monkeypatch.setattr(image_metrics, 'LINK_SECONDS', 60)
        clock = MovedOn()
        r.monkeypatch.setattr(helpers, 'time', clock)
        r.monkeypatch.setattr(worker_module(), 'time', clock)
        keys = [f'half{index}.png' for index in range(4 * (os.cpu_count() or 1) + 8)]
        objects = objects_of(keys)
        await signing_store(r, BUCKET, objects)
        links = FirstReadIsLong(BUCKET, objects, SECRET, delay=1.2)
        links.clock = clock
        f = await object_farm(r, BUCKET, keys)
        state, run = await worker_run(r, f.dataset_id, stores={OBJECTS_HOST: links})
        assert state == 'succeeded'
        assert links.bad == [], links.bad
        # Each address with every time it was given (a link asked again within the same second is the same address):
        # a read is held to the latest giving of its address before it.
        given: dict[str, list[tuple[float, int]]] = {}
        for call in run.transport.of('/links'):
            for link in json.loads(call.answer)['links'].values():
                if 'url' in link:
                    given.setdefault(link['url'], []).append((call.ended, link['seconds']))
        for _, used, url in links.fetches:
            before = [(received, seconds) for received, seconds in given.get(url, []) if received <= used]
            assert before, ('a link read before it was given', url)
            received, seconds = max(before)
            assert used - received <= seconds / 2, (used - received, seconds, url)
        asked = [json.loads(call.sent)['ids'] for call in run.transport.of('/links')]
        assert sum(len(ids) for ids in asked) > len(keys), 'no link was asked for again'
        all_answered_by_the_worker(run.transport, list(f.ids.values()))
        found, _ = await ended(r, run.job_id)
        assert found.computed == len(keys), found

    regions_world(scenario)


def test_t15_with_the_sdk_worker_links_refused_alike_by_a_credentials_code_make_a_refused_answer(regions_world):
    """T15 with the SDK worker (rules 7.3, 8.4, 4.2): every link of the unit answers 403 SignatureDoesNotMatch (keys
    the bucket does not accept). The worker answers each sample refused with that code; the answer, every read
    refused alike, is refused (422) and the worker reports no failure after it; the run finishes on the server, whose
    own reads work, with `answers_refused` counting one."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        keys = ['r0.png', 'r1.png', 'r2.png']
        objects = objects_of(keys)
        await signing_store(r, BUCKET, objects)
        links = LinkStore(BUCKET, objects, SECRET, every='SignatureDoesNotMatch')
        f = await object_farm(r, BUCKET, keys)
        state, run = await worker_run(r, f.dataset_id, stores={OBJECTS_HOST: links})
        assert state == 'succeeded'
        statuses = [call.status for call in run.transport.of('/complete')]
        assert statuses and set(statuses) == {422}, statuses  # refused; how many answers is not the point
        assert run.transport.of('/fail') == []
        found, refused = await ended(r, run.job_id)
        assert found.computed == len(keys) and refused is not None and refused['count'] == 1, (found, refused)
        for key in keys:
            await holds_numbers(r, f.ids[key], numbers_of(objects[key]))

    regions_world(scenario)


MIB = 1024 * 1024
BIG = (512, 512)  # a flat colour: its PNG is small, its pixels need 512 x 512 x 26 bytes, about 6.8 MB


def test_t25_on_the_worker_a_sample_over_its_most_is_too_large_for_memory(regions_world):
    """T25 (rules 5.4, 17.3): the worker's most and free now stood in at 1 MiB each; big.png's pixels need about
    6.8 MB: the SDK worker answers it too large, reason memory, with its pixels; the small others are computed."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        f = await image_farm(r, ['a.png', 'big.png', 'b.png'])
        Path(f.paths['big.png']).write_bytes(png_of(size=BIG))
        worker_memory(r, most=MIB, free=MIB)
        state, run = await worker_run(r, f.dataset_id)
        assert state == 'succeeded'
        all_answered_by_the_worker(run.transport, list(f.ids.values()))
        found, _ = await ended(r, run.job_id)
        assert (found.computed, found.too_large) == (2, 1), found
        entry = found.entry('too_large', f.ids['big.png'])
        assert (entry['reason'], entry.get('pixels')) == ('memory', BIG[0] * BIG[1]), entry

    regions_world(scenario)


@pytest.mark.parametrize('judged_by', ['its_pixels', 'a_length_stated_before_it_is_read'])
def test_t25_on_the_worker_a_sample_between_its_two_numbers_waits_then_is_short_of_memory(regions_world, judged_by):
    """T25 (rules 5.4, 5.5, 16.6, 17.3): the worker's most stood in at 64 MiB and its free now at 1 MiB. A sample
    between the two, by its pixels (a local image of about 6.8 MB, read through the server) or by a length its link's
    answer states (8 MiB, twice it judged before the body is read), waits in the worker for the time the unit names
    (memory_wait_seconds: 6 here), while the job's message says so in g14 10.17's words; then it is answered short of
    memory with what it needed, what was free (1 MiB) and its pixels or bytes. The other sample is computed."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        seams.memory_wait(r, 6)
        stores: dict[str, LinkStore] = {}
        stated = 8 * MIB
        if judged_by == 'its_pixels':
            f = await image_farm(r, ['a.png', 'between.png'])
            Path(f.paths['between.png']).write_bytes(png_of(size=BIG))
            length = Path(f.paths['between.png']).stat().st_size
        else:
            keys = ['a.png', 'between.png']
            objects = objects_of(keys)
            await signing_store(r, BUCKET, objects)
            stores[OBJECTS_HOST] = LinkStore(BUCKET, objects, SECRET, lengths={'between.png': stated})
            f = await object_farm(r, BUCKET, keys)
        worker_memory(r, most=64 * MIB, free=MIB)
        waiting = f"waiting for memory for sample {f.ids['between.png']}"
        async with spec.upkeep(r, runs_too=True):
            async with sdk_worker(r, stores=stores) as run:
                job_id = await started(r, f.dataset_id)

                async def says_so() -> bool:
                    text = await message(r, job_id) or ''
                    return waiting in text and 'MiB' in text

                await until(says_so, 'the message to say the sample waits for memory', seconds=60)
                assert await run_with_sdk(r, run, job_id) == 'succeeded'
        all_answered_by_the_worker(run.transport, list(f.ids.values()))
        found, _ = await ended(r, job_id)
        assert (found.short_of_memory, found.computed) == (1, 1), found
        entry = found.entry('short_of_memory', f.ids['between.png'])
        assert entry['free'] == MIB, entry
        if judged_by == 'its_pixels':
            pixels = BIG[0] * BIG[1]
            assert entry.get('pixels') == pixels, entry
            assert pixels * 26 <= entry['needed'] <= pixels * 26 + 2 * length, entry
        else:
            assert (entry['needed'], entry.get('bytes')) == (2 * stated, stated), entry

    regions_world(scenario)


# fault: (the stand-in computing steps, 17.4; the kind its sample is counted under; the reason or cause it is named
# with). The time limit is the unit's own (`image_seconds`), which g14's `unit_limit` seam sets on the server.
FAULTS = {
    'killed_as_the_kernel_would': ((compute_killed, alone_killed), 'too_large', 'memory'),
    'a_memory_error': ((compute_memory_error, alone_memory_error), 'too_large', 'memory'),
    'any_other_ending': ((compute_exiting, alone_exiting), 'could_not_be_read', 'undecodable'),
    'past_the_time_limit': ((compute_hanging, alone_hanging), 'too_large', 'time'),
}


@pytest.mark.parametrize('fault', list(FAULTS))
def test_t26_a_computing_that_ends_badly_on_the_worker_is_counted_as_the_server_counts_it(regions_world, fault):
    """T26 (rules 5.3, 17.4): the SDK worker's computing steps are stood in by functions of the tests' own that end
    the computing of doomed.png badly, every time it is computed: its process killed as the out-of-memory killer
    would (the samples the pool held are computed each alone, and the one that kills again is too large, reason
    memory), a memory error (too large, reason memory), any other ending (cannot be decoded), or a computing past the
    longest one image may take (the unit's `image_seconds`, 12 seconds here) whose process used all of that time on a
    processor (contract g42, rule 1; the stand-in only sleeps, so the reading is stood in): too large, reason time. The
    unit's others are stored, and the worker answered the whole run."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        steps, kind, detail = FAULTS[fault]
        if fault == 'past_the_time_limit':
            seams.unit_limit(r, 15.0)
            used = image_metrics.unit_deadline()
            r.monkeypatch.setattr(fridge.image_metrics_compute, 'processor_seconds', lambda pid: used, raising=False)
        names = ['a.png', 'b.png', 'doomed.png', 'c.png', 'd.png']
        f = await image_farm(r, names)
        Path(f.paths['doomed.png']).write_bytes(doomed_png())
        worker_steps(r, *steps)
        state, run = await worker_run(r, f.dataset_id)
        assert state == 'succeeded'
        all_answered_by_the_worker(run.transport, list(f.ids.values()))
        found, _ = await ended(r, run.job_id)
        assert found.computed == 4, found
        entry = found.entry(kind, f.ids['doomed.png'])
        assert entry.get('reason' if kind == 'too_large' else 'cause') == detail, entry
        for name in names:
            if name != 'doomed.png':
                await holds_numbers(r, f.ids[name], numbers_of(Path(f.paths[name]).read_bytes()))

    regions_world(scenario)


def old_server(*, kinds_at_most: int, refuse_every: bool = False) -> FastAPI:
    """A server that does not know `image_metrics`, as 3.1.0's registration answers (routers/workers.py there): at most
    `kinds_at_most` kinds (3.1.0: one, so two are refused 422 by validation), and 400 for a kind it does not know;
    with `refuse_every`, 400 for every registration. Its claims find nothing (204)."""
    app = FastAPI()

    class Registration(BaseModel):
        name: str
        hostname: str = Field('', max_length=255)
        sdk_version: str = Field('', max_length=64)
        kinds: List[str] = Field(min_length=1, max_length=kinds_at_most)
        capabilities: dict = Field(default_factory=dict)

    @app.post('/api/workers/register')
    async def register(registration: Registration) -> dict:
        unknown = sorted(set(registration.kinds) - {REFIT})
        if unknown or refuse_every:
            named = ', '.join(unknown or registration.kinds)
            raise HTTPException(status_code=400, detail=f'Not compute job kinds: {named}. A worker can take: map_refit')
        return {'worker_id': 'compute-old-server', 'heartbeat_seconds': 20}

    @app.post('/api/workers/{worker_id}/claim')
    async def claim(worker_id: str) -> Response:
        return Response(status_code=204)

    return app


def registrations(transport: Transport) -> list[tuple[list[str], int]]:
    """Each registration the worker sent: (its kinds, the status it got)."""
    return [(json.loads(call.sent)['kinds'], call.status) for call in transport.of('/workers/register')]


@pytest.mark.parametrize('answer', [422, 400], ids=['answered_422_by_3_1_0', 'answered_400'])
def test_t30_against_a_server_without_the_kind_the_worker_registers_once_more_for_map_refits_alone(
    regions_world,
    capfd,
    answer,
):
    """T30 (rules 10.3, 17.5): started with `--kinds map_refit,image_metrics` against a server that does not know the
    kind, answered 422 (3.1.0: one kind only) or 400 (an unknown kind), the SDK worker registers once more for map
    re-fits alone, prints exactly the line 17.5 pins, and goes on claiming."""

    async def scenario(r: Regions) -> None:
        app = old_server(kinds_at_most=1 if answer == 422 else 2)
        async with sdk_worker(r, app=app, wait_registered=False) as run:

            async def twice() -> bool:
                again = len(registrations(run.transport)) >= 2 and bool(run.transport.of('/claim'))
                return again or run.task.done()

            await until(twice, 'the worker to register again and claim, or to stop', seconds=60)
        assert registrations(run.transport) == [([REFIT, KIND], answer), ([REFIT], 200)], registrations(run.transport)
        printed = capfd.readouterr()
        lines = [line.strip() for line in (printed.out + printed.err).splitlines()]
        assert lines.count(FALLBACK_LINE) == 1, lines

    regions_world(scenario)


@pytest.mark.parametrize('case', ['a_second_refusal', 'image_metrics_alone'])
def test_t30_a_second_refusal_or_image_metrics_alone_stops_the_worker_with_the_servers_message(regions_world, case):
    """T30 (rule 10.3): a second refusal (the server refuses map re-fits alone too) stops the worker after its two
    registrations; started with `--kinds image_metrics` alone, the 400 stops it at once. Either way it stops with the
    server's message."""

    async def scenario(r: Regions) -> None:
        if case == 'a_second_refusal':
            app, argv = old_server(kinds_at_most=1, refuse_every=True), ['--kinds', f'{REFIT},{KIND}']
        else:
            app, argv = old_server(kinds_at_most=1), ['--kinds', KIND]
        async with sdk_worker(r, app=app, argv=argv, wait_registered=False) as run:
            await until(lambda: run.task.done(), 'the worker to stop', seconds=60)
        said = run.task.result() or ''
        assert 'Not compute job kinds' in said, said
        expected = [([REFIT, KIND], 422), ([REFIT], 400)] if case == 'a_second_refusal' else [([KIND], 400)]
        assert registrations(run.transport) == expected, registrations(run.transport)

    regions_world(scenario)


def test_t30_pin_started_without_kinds_the_worker_registers_for_map_refits_alone(regions_world):
    """T30 (point 0.4, rule 10.4), a pin: the SDK worker started without `--kinds` registers for map re-fits alone,
    and is never offered a unit (a run asked meanwhile is computed on the server)."""

    async def scenario(r: Regions) -> None:
        async with sdk_worker(r, argv=[]) as run:
            await until(lambda: bool(run.transport.of('/claim')) or run.task.done(), 'the worker to claim', seconds=60)
        assert registrations(run.transport) == [([REFIT], 200)], registrations(run.transport)

    regions_world(scenario)


def test_t30_the_sdks_kinds_the_default_and_every_kind_it_may_name(regions_world):
    """Section 16.7: `fridge.worker.KINDS`, the default, stays `("map_refit",)` (a pin); `fridge.worker.ALL_KINDS`
    is `("map_refit", "image_metrics")`, what `--kinds` may name."""

    async def scenario(r: Regions) -> None:
        assert sdk.KINDS == (REFIT,)
        assert pinned(sdk, 'ALL_KINDS') == (REFIT, KIND)

    regions_world(scenario)


# How storage fails as a whole on the worker's side (rule 5.8): every link answered 503 SlowDown; one object's link
# answered a token-expired answer twice, asked again once between (8.4); the server's read route answering one
# object's first read 503 with storage's SlowDown (a `gcs` configuration: every read through the server). The code
# the worker's failure names.
WHOLE = {
    'every_link_slows_down': 'SlowDown',
    'a_second_token_expired_answer': 'ExpiredToken',
    'the_read_route_answers_503': 'SlowDown',
}


@pytest.mark.parametrize('case', list(WHOLE))
def test_t33_storage_failing_as_a_whole_on_the_worker_is_a_failure_that_may_pass_and_the_server_computes(
    regions_world,
    case,
):
    """T33 (rules 5.8, 8.4, 17.6): storage fails as a whole on the worker's side, each way alone. The SDK worker
    answers no sample for that unit: it reports a failure that may pass, naming storage's code, and no answer is
    accepted; the run goes on, on the server, whose own reads work, and every object's numbers are stored."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        keys = ['s0.png', 's1.png', 's2.png']
        objects = objects_of(keys)
        stores: dict[str, LinkStore] = {}
        if case == 'the_read_route_answers_503':
            store = await signing_store(r, BUCKET, objects, storage_type='gcs')
            store.server_script['s1.png'] = ['SlowDown']
        else:
            await signing_store(r, BUCKET, objects)
            if case == 'every_link_slows_down':
                stores[OBJECTS_HOST] = LinkStore(BUCKET, objects, SECRET, every='SlowDown')
            else:
                script: dict[str, list[Optional[str]]] = {'s1.png': ['ExpiredToken', 'ExpiredToken']}
                stores[OBJECTS_HOST] = LinkStore(BUCKET, objects, SECRET, script=script)
        f = await object_farm(r, BUCKET, keys)
        state, run = await worker_run(r, f.dataset_id, stores=stores)
        assert state == 'succeeded'
        assert answered_ids(run.transport) == []
        failures = [json.loads(call.sent) for call in run.transport.of('/fail')]
        assert failures and all(failure['retryable'] is True for failure in failures), failures
        assert any(WHOLE[case] in json.dumps(failure['error']) for failure in failures), failures
        for key in keys:
            await holds_numbers(r, f.ids[key], numbers_of(objects[key]))
        assert (await job_row(r, run.job_id))['state'] == 'succeeded'

    regions_world(scenario)


def test_t34_the_sdk_worker_keeps_to_the_bound_of_reads_through_the_server(regions_world):
    """T34 (rule 9.3): SERVER_READS is 2 (the unit's file names it); every object is read through the server (a `gcs`
    configuration) and each read takes 0.4 seconds at the store. The SDK worker never has more than 2 reads through
    the server going at once, and the store never more than 2 bodies; every sample is computed by the worker."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        r.monkeypatch.setattr(image_metrics, 'SERVER_READS', 2)
        keys = [f'b{index}.png' for index in range(12)]
        objects = objects_of(keys)
        store = await signing_store(r, BUCKET, objects, storage_type='gcs')
        store.slow = 0.4
        f = await object_farm(r, BUCKET, keys)
        state, run = await worker_run(r, f.dataset_id)
        assert state == 'succeeded'
        all_answered_by_the_worker(run.transport, list(f.ids.values()))
        assert run.transport.most_in_flight.get('media', 0) <= 2, run.transport.most_in_flight
        assert store.most_in_flight <= 2, store.most_in_flight
        found, _ = await ended(r, run.job_id)
        assert found.computed == len(keys), found

    regions_world(scenario)
