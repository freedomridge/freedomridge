"""Image metrics computed by a job on the server (contract g14, first pull request), part one: the shared world and
asking for a run (rules 1.1 to 1.3). Written from the contract, not from the code, and tested where a user meets it:
the HTTP API signed in with real API tokens (the region tests' world: a database of its own per test, the app in the
test's process), the job run by a runner slot of the app's own, each stored value read back as the database holds it.

The other files: test_image_metrics_spec_one_run.py (1.4, one run a dataset), test_image_metrics_spec_run.py (2.1 to
2.5, 2.7, 2.9, 2.10: what a run does, its values and its result), test_image_metrics_spec_beside.py (2.6, 2.8, 2.11,
2.12: what goes on beside a run), test_image_metrics_spec_sdk.py (1.5 and 3.3, the SDK). The page is
frontend/e2e/image-metrics.spec.ts.

The test dataset (`farm`) is the one contract section 8 lists, its files made by the test in a temporary folder that
is the server's data root for the test (image_metrics_seams.data_root):
- `photo.png` an image (a flat colour), `gradient.png` an image (a colour gradient), `car.png` an object of
  photo.png with its own crop file (a flat colour), `scan.tif` (ingest marks a .tif `unknown`) a real TIFF image;
- `clip.mp4` a video and `voice.wav` an audio file, each file holding a PNG image's bytes, so that a run that read
  them would find an image;
- `notes.txt` (`unknown`) a file that is no image; `lost.png` an image whose file is missing;
  `https://example.invalid/remote.png` an http(s) path (the .invalid name never resolves: no network);
  `huge.png` an image of 4000 x 3000 pixels, too large for the small memory budget the farm sets (64 MiB: at the
  contract's 26 bytes a pixel it needs about 300 MB), whose file holds a valid header and pixel data cut short, so
  that only a run that reads its header and decodes nothing classifies it "too large";
- `outside.png` a real image at an absolute path outside the data root.
So a default run computes the first four (FOUR), leaves notes.txt (not an image), huge.png (too large) and three it
could not read (lost, remote, outside), and leaves the video and the audio file alone, unread: nine samples of a run's
kinds (RUN_KINDS), two of video or audio.

How a run is run: asked for through the route (with job_wait.ANSWER_SECONDS at 0 the request answers 202 at once,
the run queued); then the job is run by a runner slot of the app's own (`ServerWorker`) with the handler and policy
of the backend module whose source says `KIND = 'image_metrics'` (as test_stored_values_fit_spec_change.unit_by_unit
finds a kind), its time slice shorter than any unit, so each `run_once` runs one unit and gives the run back. A second
slot of the app's own runs statistics jobs as they come (`upkeep`), since a run's last step waits for a statistics
pass (2.11). A wait for a job's end is bounded and fails the test when it runs out.

The answers are read as contract section 9 pins them (`read_overview`, `read_result`): 9.1's counts, 9.2's result
with its eleven keys (10.6) and contract g42's `short_of_time`, 9.3's causes, 9.6's 409 naming a job. What a test
must set and the contract leaves to the build are the seams of image_metrics_seams.py (9.11): the data root, the
memory budget, units of one sample, the statistics wait's limit, and the two pause points. Where the contract still
leaves a point open, these tests read it this way:
- "Edit level, as the quality routes": a user below edit (view, tag) or without access is refused with 403 and no job
  is made; edit or above gets the run.
- 9.5's 422: exactly the keys detail, code, fields (as the quality routes' refusal); one entry per field at fault,
  each exactly {field, type}, compared as a set; the detail names each field and says to change the type, or rename
  or clear the field (the words "type", "rename" and "clear").
- 9.6's 409 naming a job: at least detail, code and job_id. A second request that meets the first one's field gate
  "at the same moment" may be refused as busy instead (the job path's gate is a try); only its status is asked there.
- "A dataset being deleted" is refused 409 or 404 (as every job), with no run made.
- "Nothing queued": no job of kind image_metrics exists for the dataset, and nothing of the dataset changed.
- 9.2's `keys`: the list of the sample's keys that hold something else, compared as a set.
"""

import asyncio
import importlib
import io
import json
import math
import os
import re
import struct
import time
import zlib
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Optional
from uuid import UUID

import httpx
import pytest
from PIL import Image

from backend import field_kinds, job_wait, statistics
from backend.field_registry import lock_field_lifecycle
from backend.job_heartbeat import heartbeat_connector
from backend.job_runner import ServerWorker
from backend.tests import image_metrics_seams as seams
from backend.tests import test_regions_spec, test_upgrade_paths
from backend.tests.test_access_rule_spec import ADMIN, GUEST, OTHER_GUEST, OTHER_POWER, POWER
from backend.tests.test_regions_spec import Regions, post
from backend.tests.test_write_keeps_type_spec import everything, field_type, plant

ROOT = test_upgrade_paths.ROOT
database = test_upgrade_paths.database
regions_world = test_regions_spec.regions_world
pytestmark = pytest.mark.skipif(
    not (os.getenv('FRIDGE_TEST_POSTGRES_DSN') and os.getenv('FRIDGE_TEST_POSTGRES_CONTAINER')),
    reason='Requires disposable PostgreSQL',
)

KIND = 'image_metrics'
METRICS = (
    'brightness',
    'blurriness',
    'contrast',
    'entropy',
    'salt_and_pepper',
    'saturation',
    'pct_underexposed',
    'pct_overexposed',
)
CODE = 'value_does_not_fit'
RUNNING = 'image_metrics_running'
FIELD_JOB = 'field_job_unfinished'
LANE = 'background'
CAUSES = ('missing', 'refused', 'remote_path', 'not_allowed', 'size_guard', 'undecodable')
NAMED_KINDS = (
    'holds_something_else',
    'not_an_image',
    'too_large',
    'short_of_memory',
    'short_of_time',
    'could_not_be_read',
)
RESULT_KEYS = {
    'computed',
    'had_numbers',
    'holds_something_else',
    'not_an_image',
    'too_large',
    'short_of_memory',
    'short_of_time',
    'could_not_be_read',
    'gone',
    'video_or_audio',
    'named',
    'ranges',
}
SMALL_BUDGET = 64 * 1024 * 1024
UNFINISHED = ('queued', 'running')

PHOTO, GRADIENT, CAR, SCAN = 'photo.png', 'gradient.png', 'car.png', 'scan.tif'
CLIP, VOICE, NOTES, LOST = 'clip.mp4', 'voice.wav', 'notes.txt', 'lost.png'
REMOTE, HUGE, OUTSIDE = 'remote.png', 'huge.png', 'outside.png'
REMOTE_PATH = 'https://example.invalid/remote.png'
FOUR = (PHOTO, GRADIENT, CAR, SCAN)
UNREAD = (LOST, REMOTE, OUTSIDE)
EVERY = (PHOTO, GRADIENT, CAR, SCAN, CLIP, VOICE, NOTES, LOST, REMOTE, HUGE, OUTSIDE)
RUN_KINDS = tuple(name for name in EVERY if name not in (CLIP, VOICE))
FLAT = {PHOTO: (200, 100, 50), CAR: (30, 60, 90), SCAN: (120, 120, 120)}
HUGE_SIZE = (4000, 3000)


# --- Files, made by the test ---


def chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xFFFFFFFF)


def header_only_png(width: int, height: int) -> bytes:
    """A PNG whose header says width x height grey pixels and whose pixel data stops after a few bytes: Pillow opens
    it and reads its size from the header; decoding it fails."""
    header = struct.pack('>IIBBBBB', width, height, 8, 0, 0, 0, 0)
    signature = b'\x89PNG\r\n\x1a\n'
    return signature + chunk(b'IHDR', header) + chunk(b'IDAT', zlib.compress(b'\x00' * 16)) + chunk(b'IEND', b'')


def gradient_image() -> Image.Image:
    width, height = 32, 24
    pixels = bytes(
        channel
        for y in range(height)
        for x in range(width)
        for channel in ((x * 8) % 256, (y * 10) % 256, (x * y * 3) % 256)
    )
    return Image.frombytes('RGB', (width, height), pixels)


def png_bytes(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format='PNG')
    return buffer.getvalue()


def write_file(root: Path, outside: Path, name: str) -> str:
    """The file of the sample `name` made (or, for lost.png and the http path, not made); the filepath it is added
    with."""
    path = root / name
    if name in FLAT:
        Image.new('RGB', (16, 12) if name == PHOTO else (8, 6), FLAT[name]).save(
            path,
            format='TIFF' if name == SCAN else 'PNG',
        )
    elif name == GRADIENT:
        gradient_image().save(path, format='PNG')
    elif name in (CLIP, VOICE):
        path.write_bytes(png_bytes(Image.new('RGB', (8, 8), (10, 200, 30))))
    elif name == NOTES:
        path.write_text('These are notes, not an image.\n')
    elif name == HUGE:
        path.write_bytes(header_only_png(*HUGE_SIZE))
    elif name == OUTSIDE:
        path = outside / name
        Image.new('RGB', (8, 8), (90, 90, 200)).save(path, format='PNG')
    elif name == REMOTE:
        return REMOTE_PATH
    return str(path)


# --- The world ---


@dataclass
class Farm:
    """A dataset of samples with files: its id, its samples' ids and filepaths by name, its data root."""

    dataset_id: int
    ids: dict[str, int]
    paths: dict[str, str]
    root: Path

    def file(self, name: str) -> Path:
        return Path(self.paths[name])

    def named(self, *names: str) -> set[tuple[int, str]]:
        return {(self.ids[name], self.paths[name]) for name in names}


async def ok(response: httpx.Response, status: int = 200) -> Any:
    assert response.status_code == status, (response.status_code, response.text)
    return response.json()


async def new_dataset(r: Regions, name: str) -> int:
    body = await ok(await post(r, '/api/datasets', {'name': name}))
    return int(body['id'])


async def add_samples(r: Regions, dataset_id: int, samples: list[dict[str, Any]]) -> list[int]:
    body = await ok(await post(r, f'/api/datasets/{dataset_id}/samples', {'samples': samples}))
    return [int(sample_id) for sample_id in body['ids']]


def roots(r: Regions) -> tuple[Path, Path]:
    """The data root of the test (made, and made the server's), and a folder outside it."""
    root, outside = r.folder / 'data', r.folder / 'elsewhere'
    root.mkdir(exist_ok=True)
    outside.mkdir(exist_ok=True)
    seams.data_root(r, root)
    return root, outside


async def farm(
    r: Regions,
    names: tuple[str, ...] = EVERY,
    *,
    name: str = 'metrics',
    budget: int = SMALL_BUDGET,
    metadata: Optional[dict[str, dict[str, Any]]] = None,
) -> Farm:
    """The test dataset of section 8 (or the samples of it named), made through the API, its files written, the data
    root and the memory budget set. `metadata`: what samples carry when added, by name. car.png, an object, is added
    after the images (it names photo.png as its image, which must be among `names`)."""
    root, outside = roots(r)
    seams.memory_budget(r, budget)
    dataset_id = await new_dataset(r, name)
    paths = {item: write_file(root, outside, item) for item in names}
    extra = metadata or {}
    images = [item for item in names if item != CAR]
    ids = dict(
        zip(
            images,
            await add_samples(
                r,
                dataset_id,
                [{'filepath': paths[item], 'metadata': extra.get(item, {})} for item in images],
            ),
        ),
    )
    if CAR in names:
        sent = {
            'filepath': paths[CAR],
            'media_type': 'object',
            'metadata': {'parent_id': ids[PHOTO], **extra.get(CAR, {})},
        }
        [ids[CAR]] = await add_samples(r, dataset_id, [sent])
    return Farm(dataset_id, ids, paths, root)


async def add_image(r: Regions, f: Farm, name: str, colour: tuple[int, int, int] = (60, 120, 180)) -> int:
    """A new image sample of the farm, with its file."""
    path = f.root / name
    Image.new('RGB', (8, 8), colour).save(path, format='PNG')
    f.paths[name] = str(path)
    [f.ids[name]] = await add_samples(r, f.dataset_id, [{'filepath': str(path), 'metadata': {}}])
    return f.ids[name]


# --- Asking, and reading a run ---


def route(dataset_id: int) -> str:
    return f'/api/datasets/{dataset_id}/image-metrics'


async def ask(r: Regions, dataset_id: int, *, recompute: bool = False, user: int = ADMIN) -> httpx.Response:
    return await post(r, route(dataset_id), {'recompute': recompute}, user)


def answer_at_once(r: Regions) -> None:
    """Job-backed requests answer 202 at once instead of waiting up to five seconds for the job's end."""
    r.monkeypatch.setattr(job_wait, 'ANSWER_SECONDS', 0)


async def asked(r: Regions, dataset_id: int, *, recompute: bool = False, user: int = ADMIN) -> str:
    """A run asked for, answered 202 at once: its job id."""
    answer_at_once(r)
    body = await ok(await ask(r, dataset_id, recompute=recompute, user=user), 202)
    return str(body['job_id'])


def whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


@dataclass(frozen=True)
class Overview:
    """GET /datasets/{id}/image-metrics (9.1)."""

    samples: int
    with_numbers: int
    without_numbers: int
    video_or_audio: int
    run: Optional[dict[str, Any]]


def read_overview(body: Any) -> Overview:
    """9.1: exactly the five keys; whole numbers, with and without adding up to samples; run null or exactly
    {job_id, recompute}."""
    assert isinstance(body, dict) and set(body) == {
        'samples',
        'with_numbers',
        'without_numbers',
        'video_or_audio',
        'run',
    }
    counts = [body[key] for key in ('samples', 'with_numbers', 'without_numbers', 'video_or_audio')]
    assert all(whole(count) for count in counts), body
    assert body['with_numbers'] + body['without_numbers'] == body['samples'], body
    run = body['run']
    assert run is None or (isinstance(run, dict) and set(run) == {'job_id', 'recompute'}), body
    if run is not None:
        assert isinstance(run['recompute'], bool), body
        run = {'job_id': str(run['job_id']), 'recompute': run['recompute']}
    return Overview(
        samples=body['samples'],
        with_numbers=body['with_numbers'],
        without_numbers=body['without_numbers'],
        video_or_audio=body['video_or_audio'],
        run=run,
    )


async def get_overview(r: Regions, dataset_id: int, user: int = ADMIN) -> Overview:
    return read_overview(await ok(await r.call(user, 'GET', route(dataset_id))))


@dataclass(frozen=True)
class Outcome:
    """A run's result (9.2), checked for its shape when read."""

    computed: int
    had_numbers: int
    holds_something_else: int
    not_an_image: int
    too_large: int
    short_of_memory: int
    short_of_time: int
    could_not_be_read: dict[str, int]
    gone: int
    video_or_audio: int
    named: dict[str, list[dict[str, Any]]]
    ranges: str

    @property
    def unread(self) -> int:
        return sum(self.could_not_be_read.values())

    @property
    def counted(self) -> int:
        """Every sample of the run, counted once in its kind."""
        kinds = (
            self.computed,
            self.had_numbers,
            self.holds_something_else,
            self.not_an_image,
            self.too_large,
            self.short_of_memory,
            self.short_of_time,
        )
        return sum(kinds) + self.unread + self.gone

    def named_as(self, kind: str) -> set[tuple[int, str]]:
        return {(entry['id'], entry['filepath']) for entry in self.named[kind]}

    def entry(self, kind: str, sample_id: int) -> dict[str, Any]:
        found = [entry for entry in self.named[kind] if entry['id'] == sample_id]
        assert len(found) == 1, (kind, sample_id, self.named)
        return found[0]


def read_result(result: Any) -> Outcome:
    """9.2 and 10.6: exactly the eleven keys and `short_of_time` (contract g42, rule 8: in every result, 0 where there
    was none); whole numbers; could_not_be_read with every cause of 9.3 and no other; named with its six lists, each
    the lowest ids of its kind, exactly twenty where there are more, each entry {id, filepath} with `reason` (`memory`
    or `time`) and exactly one of `pixels` and `bytes` (too large, 10.6; `bytes` a whole number, or null where storage
    never gave the length, 10.13), `needed` and `free` and exactly one of `pixels` and `bytes` (short of memory, 10.6),
    exactly one of `pixels` and `bytes`, null as for too large (short of time, g42 rule 2), `cause` (could not be read)
    and `keys` (a sample holding something else) beside them and nothing else; ranges `ready` or `next_pass`."""
    assert isinstance(result, dict) and set(result) == RESULT_KEYS, result
    counts = {key: result[key] for key in RESULT_KEYS - {'could_not_be_read', 'named', 'ranges'}}
    assert all(whole(count) for count in counts.values()), result
    unread = result['could_not_be_read']
    assert isinstance(unread, dict) and set(unread) == set(CAUSES), unread
    assert all(whole(count) for count in unread.values()), unread
    named = result['named']
    assert isinstance(named, dict) and set(named) == set(NAMED_KINDS), named
    totals = {**counts, 'could_not_be_read': sum(unread.values())}
    for kind in NAMED_KINDS:
        entries = named[kind]
        assert isinstance(entries, list) and len(entries) == min(20, totals[kind]), (kind, totals[kind], entries)
        for entry in entries:
            sized = kind in ('too_large', 'short_of_memory', 'short_of_time')
            size = [key for key in ('pixels', 'bytes') if key in entry] if sized else []
            required = {
                'id',
                'filepath',
                *size,
                *({'reason'} if kind == 'too_large' else ()),
                *({'needed', 'free'} if kind == 'short_of_memory' else ()),
                *({'cause'} if kind == 'could_not_be_read' else ()),
            }
            assert required <= set(entry) <= required | {'keys'}, (kind, entry)
            assert whole(entry['id']) and isinstance(entry['filepath'], str), entry
            if sized:
                assert len(size) == 1, entry  # exactly one of pixels and bytes
                read = kind in ('too_large', 'short_of_time')
                unknown_length = read and size == ['bytes'] and entry['bytes'] is None  # 10.13
                assert whole(entry[size[0]]) or unknown_length, entry
            if kind == 'too_large':
                assert entry['reason'] in ('memory', 'time'), entry
            if kind == 'short_of_memory':
                assert whole(entry['needed']) and whole(entry['free']), entry
            if kind == 'could_not_be_read':
                assert entry['cause'] in CAUSES, entry
            if 'keys' in entry or kind == 'holds_something_else':
                assert isinstance(entry.get('keys'), list) and entry['keys'], entry
                assert set(entry['keys']) <= set(METRICS), entry
    assert result['ranges'] in ('ready', 'next_pass'), result
    return Outcome(
        computed=result['computed'],
        had_numbers=result['had_numbers'],
        holds_something_else=result['holds_something_else'],
        not_an_image=result['not_an_image'],
        too_large=result['too_large'],
        short_of_memory=result['short_of_memory'],
        short_of_time=result['short_of_time'],
        could_not_be_read=dict(unread),
        gone=result['gone'],
        video_or_audio=result['video_or_audio'],
        named={kind: list(named[kind]) for kind in NAMED_KINDS},
        ranges=result['ranges'],
    )


def causes(**counts: int) -> dict[str, int]:
    """could_not_be_read with these counts by cause and 0 for every other cause."""
    return {**dict.fromkeys(CAUSES, 0), **counts}


def lowest(ids: list[int], count: int = 20) -> list[int]:
    return sorted(ids)[:count]


def naming_a_job(response: httpx.Response, job_id: str, code: str) -> dict[str, Any]:
    """9.6: a 409 carrying the job's id beside its detail and the code."""
    assert response.status_code == 409, (response.status_code, response.text)
    body = response.json()
    assert isinstance(body, dict) and {'detail', 'code', 'job_id'} <= set(body), body
    assert (body['code'], str(body['job_id'])) == (code, job_id), body
    return body


async def runs(r: Regions, dataset_id: int) -> list[str]:
    """The ids of the dataset's image_metrics jobs, oldest first."""
    rows = await r.database.fetch(
        'SELECT id FROM jobs WHERE kind = $1 AND dataset_id = $2 ORDER BY created_at, id',
        KIND,
        dataset_id,
    )
    return [str(row['id']) for row in rows]


async def state(r: Regions, job_id: str) -> str:
    return await r.database.fetchval('SELECT state FROM jobs WHERE id = $1', UUID(job_id))


async def job(r: Regions, job_id: str, user: int = ADMIN) -> dict[str, Any]:
    """What GET /api/jobs/{id} shows of the job."""
    return await ok(await r.call(user, 'GET', f'/api/jobs/{job_id}'))


async def result_of(r: Regions, job_id: str) -> Outcome:
    """The ended run's result, as its submitter (the admin) reads it."""
    shown = await job(r, job_id)
    assert shown['state'] == 'succeeded', shown
    return read_result(shown['result'])


async def cancel(r: Regions, job_id: str, user: int = ADMIN) -> httpx.Response:
    return await post(r, f'/api/jobs/{job_id}/cancel', {}, user)


async def asked_to_stop(r: Regions, job_id: str) -> bool:
    """Whether the run was asked to stop, as GET /api/jobs/{id} shows it: its cancel flag set, or already cancelled."""
    shown = await job(r, job_id)
    return bool(shown['cancel_requested']) or shown['state'] == 'cancelled'


def kind_module() -> Any:
    """The backend module whose source says `KIND = 'image_metrics'` on a line of its own; it has handler(pool) and
    POLICY (as every job kind's module here has)."""
    pattern = re.compile(rf"^KIND(\s*:\s*\w+)?\s*=\s*['\"]{KIND}['\"]\s*$", re.MULTILINE)
    for path in sorted((ROOT / 'backend').rglob('*.py')):
        relative = path.relative_to(ROOT).with_suffix('')
        if 'tests' in relative.parts or not pattern.search(path.read_text()):
            continue
        return importlib.import_module('.'.join(relative.parts))
    pytest.fail(f'no backend module names {KIND!r} as its KIND, with a handler(pool) and a POLICY')


def unit_worker(r: Regions) -> ServerWorker:
    """A runner slot of the app's own for runs, whose time slice ends after one unit."""
    module = kind_module()
    return ServerWorker(
        r.database.pool,
        {KIND: module.handler(r.database.pool)},
        heartbeat_connect=heartbeat_connector(r.url),
        policies={KIND: module.POLICY},
        step_budget_seconds=1e-6,
    )


def live_worker(r: Regions, kind: str, handler: Any, policy: Any) -> ServerWorker:
    return ServerWorker(
        r.database.pool,
        {kind: handler},
        heartbeat_connect=heartbeat_connector(r.url),
        policies={kind: policy},
        poll_seconds=0.05,
    )


@asynccontextmanager
async def upkeep(r: Regions, *, runs_too: bool = False, field_kinds_too: bool = False) -> AsyncIterator[None]:
    """For the block, a runner slot of the app's own running statistics jobs as they come, polling every 50 ms; with
    `runs_too`, a second slot running runs the same way (two slots, so that a run waiting for a statistics pass never
    holds up the pass); with `field_kinds_too`, the statistics slot runs the field kinds checks a statistics pass
    queues too, with the real handler a runner has."""
    workers = [live_worker(r, statistics.KIND, statistics.handler(r.database.pool), statistics.POLICY)]
    if field_kinds_too:
        workers = [
            ServerWorker(
                r.database.pool,
                {
                    statistics.KIND: statistics.handler(r.database.pool),
                    field_kinds.KIND: field_kinds.handler(r.database.pool),
                },
                heartbeat_connect=heartbeat_connector(r.url),
                policies={statistics.KIND: statistics.POLICY, field_kinds.KIND: field_kinds.POLICY},
                poll_seconds=0.05,
            ),
        ]
    if runs_too:
        module = kind_module()
        workers.append(live_worker(r, KIND, module.handler(r.database.pool), module.POLICY))
    tasks = [asyncio.create_task(worker.run()) for worker in workers]
    try:
        yield
    finally:
        for worker in workers:
            worker.stop()
        await asyncio.wait_for(asyncio.gather(*tasks), 60)


async def unit(r: Regions, worker: ServerWorker, job_id: str) -> None:
    """One unit of the run, published; the run is given back, unfinished."""
    assert await worker.run_once(), 'no run to claim'
    assert await state(r, job_id) in UNFINISHED, await job(r, job_id)


async def run_out(r: Regions, worker: ServerWorker, job_id: str, *, seconds: float = 180) -> str:
    """The run's units run until it ends (a deferred run waits for its time to come round); its state then."""
    deadline = time.monotonic() + seconds
    while (current := await state(r, job_id)) in UNFINISHED:
        assert time.monotonic() < deadline, ('the run did not end in time', await job(r, job_id))
        if not await worker.run_once():
            await asyncio.sleep(0.05)
    return current


async def run_through(r: Regions, dataset_id: int, *, recompute: bool = False) -> tuple[str, Outcome]:
    """A run asked for and run to its end, statistics running beside it; it must succeed. Its id and result."""
    job_id = await asked(r, dataset_id, recompute=recompute)
    async with upkeep(r):
        assert await run_out(r, unit_worker(r), job_id) == 'succeeded', await job(r, job_id)
    return job_id, await result_of(r, job_id)


# --- Reading the samples ---


async def stored(r: Regions, sample_id: int) -> dict[str, Any]:
    """The eight keys the sample holds, as decoded JSON (a number as a float, exactly as stored)."""
    texts = await r.database.fetchrow(
        'SELECT ' + ', '.join(f"(metadata -> '{name}')::text AS {name}" for name in METRICS) + ' FROM samples '
        'WHERE id = $1',
        sample_id,
    )
    assert texts is not None, f'sample {sample_id} is gone'
    return {name: json.loads(texts[name]) for name in METRICS if texts[name] is not None}


def expected_metrics(path: Path) -> dict[str, float]:
    """The eight numbers of the file by the SDK's one function (rule 3.1: the server and the SDK run one function)."""
    import fridge

    with Image.open(path) as image:
        image.load()
        return dict(fridge.compute_image_metrics(image))


async def holds_the_numbers_of(r: Regions, f: Farm, name: str) -> None:
    """The sample holds the eight numbers of its own file, each stored exactly as the function gives it."""
    found = await stored(r, f.ids[name])
    expected = expected_metrics(f.file(name))
    assert set(found) == set(METRICS), (name, found)
    for key in METRICS:
        assert isinstance(found[key], float | int) and not isinstance(found[key], bool), (name, key, found[key])
        assert float(found[key]) == expected[key], (name, key, found[key], expected[key])


async def holds_none(r: Regions, sample_id: int) -> None:
    assert await stored(r, sample_id) == {}, await stored(r, sample_id)


async def records(r: Regions, dataset_id: int) -> dict[str, tuple[str, str]]:
    """The field records of the eight names the dataset has: {name: (type, origin)}."""
    rows = await r.database.fetch(
        'SELECT field_name, field_type, origin FROM dataset_fields WHERE dataset_id = $1 AND field_name = ANY($2)',
        dataset_id,
        list(METRICS),
    )
    return {row['field_name']: (row['field_type'], row['origin']) for row in rows}


async def unknown_record(r: Regions, dataset_id: int, name: str) -> None:
    """A field record of `name` that says `unknown` (no type yet), written straight into dataset_fields."""
    await r.database.execute(
        "INSERT INTO dataset_fields (dataset_id, field_name, field_type, origin) "
        "VALUES ($1, $2, 'unknown', 'metadata')",
        dataset_id,
        name,
    )


def flat_known_values(colour: tuple[int, int, int]) -> dict[str, float]:
    """The numbers the contract's definitions give a flat colour whose grey level is neither near black nor near white
    (docs: COMPUTED_FIELD_DESCRIPTIONS), but saturation and entropy: the brightness of the mean colour, no Laplacian
    variance, the spread of the channel values, no specks, no clipped pixels."""
    red, green, blue = (float(value) for value in colour)
    return {
        'brightness': float(math.sqrt(0.241 * red * red + 0.691 * green * green + 0.068 * blue * blue)),
        'blurriness': 0.0,
        'contrast': float(max(colour) - min(colour)),
        'salt_and_pepper': 0.0,
        'pct_underexposed': 0.0,
        'pct_overexposed': 0.0,
    }


# --- Two requests at the same moment ---


async def blocked_or_done(r: Regions, task: asyncio.Task, *, seconds: float = 30) -> None:
    """Until the request in `task` has answered, or some session of the test's database waits for a lock (the request
    queued behind the one held at a pause point)."""
    deadline = time.monotonic() + seconds
    waiting = (
        'SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid '
        'WHERE NOT l.granted AND a.datname = current_database()'
    )
    while not task.done() and not await r.database.fetchval(waiting):
        assert time.monotonic() < deadline, 'the second request neither answered nor waited for a lock'
        await asyncio.sleep(0.01)


async def held_at(pause: seams.Pause, task: asyncio.Task, *, seconds: float = 30) -> None:
    """Until the request in `task` reached the pause point; it must not answer without reaching it."""
    reached = asyncio.ensure_future(pause.reached.wait())
    await asyncio.wait({reached, task}, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
    reached.cancel()
    answered = task.result() if task.done() else None
    assert pause.reached.is_set(), ('the request did not reach its pause point', answered)


# --- Field operations, as a user asks for them ---


async def rename(r: Regions, dataset_id: int, name: str, new_name: str, *, as_job: bool = False) -> httpx.Response:
    body = {'new_name': new_name, **({'background': True} if as_job else {})}
    return await post(r, f'/api/datasets/{dataset_id}/fields/{name}/rename', body)


async def clone(r: Regions, dataset_id: int, name: str, new_name: str, *, as_job: bool = False) -> httpx.Response:
    body = {'new_name': new_name, **({'background': True} if as_job else {})}
    return await post(r, f'/api/datasets/{dataset_id}/fields/{name}/clone', body)


async def clear(r: Regions, dataset_id: int, name: str, *, as_job: bool = False) -> httpx.Response:
    suffix = '?background=true' if as_job else ''
    return await post(r, f'/api/datasets/{dataset_id}/fields/{name}/clear{suffix}', {})


FIELD_JOBS = {
    'a-rename-of-brightness': lambda r, d: rename(r, d, 'brightness', 'shine', as_job=True),
    'a-clear-of-contrast': lambda r, d: clear(r, d, 'contrast', as_job=True),
    'a-rename-onto-entropy': lambda r, d: rename(r, d, 'note', 'entropy', as_job=True),
    'a-clone-onto-saturation': lambda r, d: clone(r, d, 'note', 'saturation', as_job=True),
}


async def with_own_fields(r: Regions) -> Farm:
    """photo.png and gradient.png, photo.png carrying a number `brightness`, a number `contrast` and a text `note`
    (fields made by that write)."""
    f = await farm(r, (PHOTO, GRADIENT), metadata={PHOTO: {'brightness': 7.5, 'contrast': 3, 'note': 'kept'}})
    assert await field_type(r, f.dataset_id, 'brightness') == 'number'
    return f


def refused_or_busy(response: httpx.Response, job_id: str, code: str) -> None:
    """A second request that met the first one's field gate: a 409, either naming the first's job (9.6) or refused as
    busy by the gate."""
    assert response.status_code == 409, (response.status_code, response.text)
    body = response.json()
    if isinstance(body, dict) and body.get('code') == code:
        assert str(body.get('job_id')) == job_id, body


# --- 1.1 Asking ---


def test_1_1_a_user_below_edit_level_is_refused_and_one_with_edit_gets_a_queued_run(regions_world):
    """Edit level, as the quality routes: no access, view and tag are refused (403) and make no job; edit gets 202
    with the job's id, a job of kind image_metrics of the dataset, queued."""

    async def scenario(r):
        f = await farm(r, (PHOTO,))
        await r.share(f.dataset_id, GUEST, 'view')
        await r.share(f.dataset_id, POWER, 'tag')
        await r.share(f.dataset_id, OTHER_POWER, 'edit')
        answer_at_once(r)
        for user in (OTHER_GUEST, GUEST, POWER):
            response = await ask(r, f.dataset_id, user=user)
            assert response.status_code == 403, (user, response.status_code, response.text)
        assert await runs(r, f.dataset_id) == []
        response = await ask(r, f.dataset_id, user=OTHER_POWER)
        body = await ok(response, 202)
        assert await runs(r, f.dataset_id) == [str(body['job_id'])]
        assert await state(r, str(body['job_id'])) == 'queued'
        assert (await job(r, str(body['job_id'])))['lane'] == LANE  # 9.10

    regions_world(scenario)


def test_1_1_a_run_that_ends_within_the_wait_is_answered_with_its_result(regions_world):
    """The app's five-second rule (job_wait): a run that ended while the request waited is answered with its end, the
    result of 2.9. The wait is made long here, and a runner runs beside it, so the run surely ends within it."""

    async def scenario(r):
        f = await farm(r, (PHOTO,))
        r.monkeypatch.setattr(job_wait, 'ANSWER_SECONDS', 120)
        async with upkeep(r, runs_too=True):
            body = await ok(await ask(r, f.dataset_id))
        found = read_result(body)
        assert (found.computed, found.had_numbers, found.gone, found.ranges) == (1, 0, 0, 'ready'), found
        await holds_the_numbers_of(r, f, PHOTO)

    regions_world(scenario)


# --- 1.2 What the page shows before starting ---


def test_1_2_the_counts_before_a_run_while_it_is_unfinished_and_after(regions_world):
    """Of a run's kinds (image, object, unknown), how many have the numbers and how many lack them; how many are video
    or audio; the unfinished run, while there is one. Dataset access (view) is enough; no access is refused."""

    async def scenario(r):
        f = await farm(r)
        await r.share(f.dataset_id, GUEST, 'view')
        before = await get_overview(r, f.dataset_id, GUEST)
        assert before == Overview(len(RUN_KINDS), 0, len(RUN_KINDS), 2, None), before
        job_id = await asked(r, f.dataset_id, recompute=True)
        assert (await get_overview(r, f.dataset_id, GUEST)).run == {'job_id': job_id, 'recompute': True}
        worker = unit_worker(r)
        async with upkeep(r):
            seams.one_sample_a_unit(r)
            await unit(r, worker, job_id)  # started, given back: unfinished still
            assert (await get_overview(r, f.dataset_id, GUEST)).run == {'job_id': job_id, 'recompute': True}
            assert await run_out(r, worker, job_id) == 'succeeded'
        after = await get_overview(r, f.dataset_id, GUEST)
        assert after == Overview(len(RUN_KINDS), len(FOUR), len(RUN_KINDS) - len(FOUR), 2, None), after
        refused = await r.call(OTHER_GUEST, 'GET', route(f.dataset_id))
        assert refused.status_code in (403, 404), refused.text

    regions_world(scenario)


def test_1_2_a_sample_with_seven_numbers_and_a_text_lacks_them_and_one_with_eight_has_them(regions_world):
    """ "Has the numbers: all eight keys hold a number. Lacks them: anything else." A sample with the eight numbers has
    them; one whose brightness holds a text (planted, as an older write left it in a number field) lacks them."""

    async def scenario(r):
        eight = dict.fromkeys(METRICS, 1.5)
        f = await farm(r, (PHOTO, GRADIENT), metadata={PHOTO: eight, GRADIENT: eight})
        await plant(r, f.ids[GRADIENT], 'brightness', 'bright')
        found = await get_overview(r, f.dataset_id)
        assert (found.samples, found.with_numbers, found.without_numbers) == (2, 1, 1), found

    regions_world(scenario)


# --- 1.3 Refused when asked for ---


def test_1_3_a_mirror_is_refused_with_409_and_nothing_queued(regions_world):
    async def scenario(r):
        f = await farm(r, (PHOTO,))
        await r.database.execute(
            'INSERT INTO mirrors (dataset_id, origin_dataset_id, feed_cursor) VALUES ($1, 7, 0)',
            f.dataset_id,
        )
        answer_at_once(r)
        before = await everything(r, f.dataset_id)
        response = await ask(r, f.dataset_id)
        assert response.status_code == 409, response.text
        assert await runs(r, f.dataset_id) == []
        assert await everything(r, f.dataset_id) == before

    regions_world(scenario)


def test_1_3_a_dataset_being_deleted_is_refused_and_nothing_queued(regions_world):
    async def scenario(r):
        f = await farm(r, (PHOTO,))
        assert (await get_overview(r, f.dataset_id)).samples == 1  # the route answers before the deletion
        deleting = await r.call(ADMIN, 'DELETE', f'/api/datasets/{f.dataset_id}')
        assert deleting.status_code == 202, deleting.text
        answer_at_once(r)
        response = await ask(r, f.dataset_id)
        assert response.status_code in (404, 409), response.text
        assert await runs(r, f.dataset_id) == []

    regions_world(scenario)


@pytest.mark.parametrize('first', ['mirror', 'deleting'])
def test_10_5_a_mirror_and_a_dataset_being_deleted_are_refused_as_such_before_the_fields_types(regions_world, first):
    """The order of 1.3's refusals (10.5): a mirror; a dataset being deleted; an unfinished field job; the fields'
    types. A dataset whose `brightness` is a text field, made a mirror or being deleted, is refused as that (409, or
    404 for the deleted one as every job), never with the types' 422; nothing is queued."""

    async def scenario(r):
        f = await farm(r, (PHOTO,), metadata={PHOTO: {'brightness': 'bright'}})
        assert await field_type(r, f.dataset_id, 'brightness') == 'string'
        assert (await get_overview(r, f.dataset_id)).samples == 1  # the route answers before either change
        if first == 'mirror':
            await r.database.execute(
                'INSERT INTO mirrors (dataset_id, origin_dataset_id, feed_cursor) VALUES ($1, 7, 0)',
                f.dataset_id,
            )
        else:
            deleting = await r.call(ADMIN, 'DELETE', f'/api/datasets/{f.dataset_id}')
            assert deleting.status_code == 202, deleting.text
        answer_at_once(r)
        response = await ask(r, f.dataset_id)
        assert response.status_code in ((409,) if first == 'mirror' else (404, 409)), response.text
        assert await runs(r, f.dataset_id) == []

    regions_world(scenario)


def refusal_of_fields(response: httpx.Response, expected: dict[str, str]) -> dict[str, Any]:
    """9.5's 422, the quality routes' own: code value_does_not_fit, one entry {field, type} per field at fault; the
    detail names each and says to change the type, or rename or clear the field."""
    assert response.status_code == 422, (response.status_code, response.text)
    body = response.json()
    assert set(body) == {'detail', 'code', 'fields'} and body['code'] == CODE, body
    entries = body['fields']
    assert all(set(entry) == {'field', 'type'} for entry in entries), entries
    assert {entry['field']: entry['type'] for entry in entries} == expected and len(entries) == len(expected), body
    detail = body['detail']
    assert all(name in detail for name in expected), detail
    assert all(word in detail.lower() for word in ('type', 'rename', 'clear')), detail
    return body


def test_1_3_a_text_field_among_the_eight_refuses_the_whole_run_naming_it_and_its_type(regions_world):
    """`brightness` is a text field (made so by a write of a text): 422 naming it as `string`, nothing queued,
    nothing written. Not the other seven either: a sample has the numbers only with all eight."""

    async def scenario(r):
        f = await farm(r, (PHOTO, GRADIENT), metadata={PHOTO: {'brightness': 'bright'}})
        assert await field_type(r, f.dataset_id, 'brightness') == 'string'
        answer_at_once(r)
        before = await everything(r, f.dataset_id)
        refusal_of_fields(await ask(r, f.dataset_id), {'brightness': 'string'})
        assert await runs(r, f.dataset_id) == []
        assert await everything(r, f.dataset_id) == before

    regions_world(scenario)


def test_1_3_every_one_of_the_eight_that_is_not_a_number_field_is_named(regions_world):
    """`contrast` a yes/no field and `entropy` a list field (each made by a write), `brightness` a number field: the
    422 names contrast and entropy, each with its type, and not brightness."""

    async def scenario(r):
        sent = {'contrast': True, 'entropy': ['a'], 'brightness': 3.0}
        f = await farm(r, (PHOTO,), metadata={PHOTO: sent})
        answer_at_once(r)
        refusal_of_fields(await ask(r, f.dataset_id), {'contrast': 'boolean', 'entropy': 'list'})
        assert await runs(r, f.dataset_id) == []

    regions_world(scenario)


def test_1_3_a_list_column_named_as_one_of_the_eight_is_refused_with_the_same_422(regions_world):
    """`saturation` made a list field kept in a column of its own (POST array-fields): the same 422, naming it with
    type `list` (9.5)."""

    async def scenario(r):
        f = await farm(r, (PHOTO,))
        made = await r.call(
            ADMIN,
            'POST',
            f'/api/datasets/{f.dataset_id}/array-fields',
            json={'field_name': 'saturation'},
        )
        assert made.is_success, made.text
        answer_at_once(r)
        refusal_of_fields(await ask(r, f.dataset_id), {'saturation': 'list'})
        assert await runs(r, f.dataset_id) == []

    regions_world(scenario)


def test_1_3_a_field_with_no_type_yet_and_a_number_field_are_fine(regions_world):
    """`entropy`'s record says `unknown` (no type yet), `brightness` is a number field: the run is asked for."""

    async def scenario(r):
        f = await farm(r, (PHOTO,), metadata={PHOTO: {'brightness': 4.0}})
        await unknown_record(r, f.dataset_id, 'entropy')
        job_id = await asked(r, f.dataset_id)
        assert await runs(r, f.dataset_id) == [job_id]

    regions_world(scenario)


@pytest.mark.parametrize('field_job', list(FIELD_JOBS))
def test_1_3_a_run_asked_for_while_a_field_job_touching_one_of_the_eight_is_unfinished_is_refused(
    regions_world,
    field_job,
):
    """A field job of the dataset, unfinished (queued, no runner takes it), that renames or clears one of the eight or
    renames or clones onto one: the run is refused (409, field_job_unfinished) naming that job, nothing queued."""

    async def scenario(r):
        f = await with_own_fields(r)
        field_job_id = str((await ok(await FIELD_JOBS[field_job](r, f.dataset_id), 202))['job_id'])
        answer_at_once(r)
        naming_a_job(await ask(r, f.dataset_id), field_job_id, FIELD_JOB)
        assert await runs(r, f.dataset_id) == []

    regions_world(scenario)


def test_1_3_a_field_job_on_another_field_does_not_refuse_a_run(regions_world):
    """A rename of `note` to `memo` as a job, unfinished: no name of the eight is touched, so the run is asked for."""

    async def scenario(r):
        f = await with_own_fields(r)
        await ok(await rename(r, f.dataset_id, 'note', 'memo', as_job=True), 202)
        job_id = await asked(r, f.dataset_id)
        assert await runs(r, f.dataset_id) == [job_id]

    regions_world(scenario)


def test_1_3_on_cue_a_field_job_held_after_its_check_makes_a_run_asked_meanwhile_refused(regions_world):
    """At the same moment: a rename of `brightness` asked for as a job is held after its check for a run (under the
    field gate, exclusive); a run asked for meanwhile cannot find the field job absent. Once the rename goes on it is
    queued (202), and the run is refused (409), nothing queued."""

    async def scenario(r):
        f = await with_own_fields(r)
        answer_at_once(r)
        async with seams.paused(r, seams.FIELD_OPERATION) as pause:
            renaming = asyncio.create_task(rename(r, f.dataset_id, 'brightness', 'shine', as_job=True))
            await held_at(pause, renaming)
            asking = asyncio.create_task(ask(r, f.dataset_id))
            await blocked_or_done(r, asking)
            pause.go.set()
            renamed, response = await asyncio.wait_for(asyncio.gather(renaming, asking), 60)
        field_job_id = str((await ok(renamed, 202))['job_id'])
        refused_or_busy(response, field_job_id, FIELD_JOB)
        assert await runs(r, f.dataset_id) == []
        naming_a_job(await ask(r, f.dataset_id), field_job_id, FIELD_JOB)

    regions_world(scenario)


def test_1_3_on_cue_a_run_held_after_its_check_makes_a_field_job_asked_meanwhile_refused(regions_world):
    """At the same moment, the other way round: the run's request is held after its checks (under the field gate,
    shared); a clear of `contrast` asked for as a job meanwhile cannot find the run absent. Once the run's request
    goes on, the run is queued (202) and the clear is refused (409); `contrast` is still there."""

    async def scenario(r):
        f = await with_own_fields(r)
        answer_at_once(r)
        async with seams.paused(r, seams.RUN_REQUEST) as pause:
            asking = asyncio.create_task(ask(r, f.dataset_id))
            await held_at(pause, asking)
            clearing = asyncio.create_task(clear(r, f.dataset_id, 'contrast', as_job=True))
            await blocked_or_done(r, clearing)
            pause.go.set()
            response, cleared = await asyncio.wait_for(asyncio.gather(asking, clearing), 60)
        job_id = str((await ok(response, 202))['job_id'])
        refused_or_busy(cleared, job_id, RUNNING)
        assert await runs(r, f.dataset_id) == [job_id]
        assert (await stored(r, f.ids[PHOTO]))['contrast'] == 3
        naming_a_job(await clear(r, f.dataset_id, 'contrast', as_job=True), job_id, RUNNING)

    regions_world(scenario)


def test_1_3_the_field_gate_held_by_a_field_operation_holds_the_run_request_back(regions_world):
    """The run's request holds the field gate at least shared, so while a field operation holds it exclusive (taken
    here as a field operation takes it, field_registry.lock_field_lifecycle) the request does not get past it: it
    waits, or is refused as busy; it never answers 202 before the gate is let go."""

    async def scenario(r):
        f = await farm(r, (PHOTO,))
        answer_at_once(r)
        async with r.database.pool.acquire() as connection:
            transaction = connection.transaction()
            await transaction.start()
            try:
                await lock_field_lifecycle(connection, f.dataset_id, exclusive=True)
                asking = asyncio.create_task(ask(r, f.dataset_id))
                await blocked_or_done(r, asking)
                if asking.done():
                    assert asking.result().status_code == 409, asking.result().text
                assert await runs(r, f.dataset_id) == []
            finally:
                await transaction.commit()
        response = await asyncio.wait_for(asking, 60)
        assert response.status_code in (202, 409), response.text

    regions_world(scenario)


# --- 9.11 Units ---


def test_9_11_a_units_time_limit_is_sixty_seconds_or_more():
    """A unit aims at ten seconds and the kind's limit for one unit is 60 seconds or more."""
    assert kind_module().POLICY.max_unit_seconds >= 60
