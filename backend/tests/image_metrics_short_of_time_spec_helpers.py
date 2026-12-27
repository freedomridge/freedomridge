"""The shared world of the spec tests of contract g42: the image metrics job calls an image "too large" for time only
when its own computing used the time; one that ran out of time without using it is `short_of_time`. Written from the
contract, not from the code.

The tests: test_image_metrics_short_of_time_server_spec.py (the server's own units),
test_image_metrics_short_of_time_worker_spec.py (the SDK's compute worker, and an old worker's answers) and
test_image_metrics_processor_seconds_spec.py (the reading of a process's processor time).

The world is the image metrics spec tests' (test_image_metrics_spec.py, image_metrics_worker_spec_helpers.py). What is
added:
- A step that is really stopped or asleep, on cue, for one picture (`Held.picture` and the stand-in steps of
  image_metrics_short_of_time_spec_steps.py). It uses no processor time whatever the machine does, so the real reading
  of it does not depend on the machine's load. Nothing here makes load.
- A step that "used its time" is one whose reading the test stands in for (`stand_in_reading`), by the contract's two
  names (rule 10), `processor_seconds` and `can_read_processor_seconds`, on the module of the side it tests:
  `fridge.image_metrics_compute` for the compute worker, `backend.image_metrics_compute` for the server.
- The limit of one image (rule 1: `unit_deadline()`, on the server and, in the unit's file, for a worker) is short only
  while a picture the test holds is still to be judged (`Limit`, `drive`); the ordinary pictures have the app's own.
- Every process that begins a planned step is written down, and `held` ends each with SIGKILL when the test ends,
  however it ends, with the product's own computing processes (kept for the next unit, they would otherwise outlive the
  test). A test that does not end within its ceiling is cancelled and fails."""

import asyncio
import io
import json
import os
import re
import signal
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Iterator, Optional, Sequence

import fridge.image_metrics_compute
import pytest
from PIL import Image, PngImagePlugin

from backend import image_metrics
from backend import image_metrics_compute as server_steps_module
from backend.tests import image_metrics_seams as seams
from backend.tests import image_metrics_short_of_time_spec_steps as steps
from backend.tests import test_image_metrics_spec as spec
from backend.tests.image_metrics_worker_spec_helpers import (
    FINAL,
    SdkRun,
    Transport,
    image_farm,
    job_row,
    models_dir,
    noise_png,
    numbers_of,
    ready_now,
    runner,
    sdk_worker,
    shown,
    started,
    step,
    worker_memory,
    worker_module,
    worker_steps,
)
from backend.tests.test_image_metrics_spec import Farm, Outcome, read_result
from backend.tests.test_regions_spec import Regions

# A picture's limit while the test holds its step, in seconds. A held step has nothing to do before it is held but
# its process's start, without the SDK (image_metrics_short_of_time_spec_steps.py). Rule 1's three quarters of it is
# 2.25 seconds, exactly, far above what such a start uses.
SHORT = 3.0
THREE_QUARTERS = 0.75
# A test's own ceiling: at it the scenario is cancelled, and a while later whatever still runs is ended.
CEILING_SECONDS = 150.0
SIZE = (24, 16)
PIXELS = SIZE[0] * SIZE[1]
# The first id of a test's samples: no other number a log line might hold (seconds, limits, counts) is like it.
FIRST_ID = 7001
MIB = 1024 * 1024

needs_proc = pytest.mark.skipif(
    not Path(f'/proc/{os.getpid()}/task/{os.getpid()}/stat').exists(),
    reason='This platform has no /proc: it gives no reading of a process (rule 9)',
)


# --- The processes a test holds ---


@dataclass(frozen=True)
class Began:
    """One step of a planned picture that began, as its process wrote it down."""

    name: str
    place: str
    step: str
    action: Optional[str]
    pid: int
    started: Optional[int]
    at: float


def running(pid: int, began: Optional[int]) -> bool:
    """Whether this very process is there and has not ended (a stopped one has not)."""
    try:
        state = Path(f'/proc/{pid}/stat').read_text().rpartition(')')[2].split()[0]
    except (OSError, IndexError):
        return False
    return state not in ('Z', 'X') and steps.started_at(pid) == began


def kill(began: Began) -> None:
    try:
        os.kill(began.pid, signal.SIGKILL)
    except ProcessLookupError:  # it ended meanwhile
        pass


@dataclass
class Held:
    """The pictures whose steps a test holds, and the processes that began them."""

    folder: Path
    names: list[str] = field(default_factory=list)

    def picture(self, name: str, **actions: str) -> bytes:
        """A small noise picture that carries its plan: what its steps do, by place and step (`server_pool_compute`,
        `server_alone_header`, `worker_alone_compute`, ...)."""
        self.names.append(name)
        plain = noise_png(100 + len(self.names), SIZE)
        plan = {
            'name': name,
            'folder': str(self.folder),
            'size': SIZE,
            'values': numbers_of(plain),
            'steps': actions,
        }
        info = PngImagePlugin.PngInfo()
        info.add_text('g42', steps.marked(plan))
        buffer = io.BytesIO()
        with Image.open(io.BytesIO(plain)) as image:
            image.save(buffer, format='PNG', pnginfo=info)
        return buffer.getvalue()

    def began(self, name: Optional[str] = None, place: str = '', step: str = 'compute') -> list[Began]:
        """The steps that began, in order: of `name`, in the places that start with `place`; computings, unless
        `step` says another ('' for every step)."""
        found = [Began(**json.loads(path.read_text())) for path in sorted(self.folder.glob('*.json'))]
        return [
            began
            for began in found
            if name in (None, began.name) and began.place.startswith(place) and step in ('', began.step)
        ]

    def tries(self, name: str, place: str = '') -> list[str]:
        """Where the picture's computing began, in order."""
        return [began.place for began in self.began(name, place)]

    def of_process(self, pid: int) -> Optional[Began]:
        """The step this process began (the last one, for a process of a pool)."""
        found = [began for began in self.began(step='') if began.pid == pid]
        return found[-1] if found else None

    def let_go(self, name: str) -> None:
        steps.let_go_path(str(self.folder), name).touch()

    def left(self) -> list[Began]:
        return [began for began in self.began(step='') if running(began.pid, began.started)]

    def end_all(self) -> None:
        """Every process that began a planned step, and the product's computing processes, ended with SIGKILL, which
        ends a stopped one too; then none of the first is left."""
        for _ in range(2):  # the second time for one that began while the first round ran
            for began in self.left():
                kill(began)
            image_metrics.end_processes()
            worker_module().end_processes()
        ends = time.monotonic() + 10
        while self.left() and time.monotonic() < ends:
            time.sleep(0.01)
        assert not self.left(), self.left()


@pytest.fixture
def held(tmp_path: Path) -> Iterator[Held]:
    folder = tmp_path / 'held'
    folder.mkdir()
    found = Held(folder)
    last = threading.Timer(CEILING_SECONDS + 30, found.end_all)  # where the cancelled scenario itself does not end
    last.daemon = True
    last.start()
    try:
        yield found
    finally:
        last.cancel()
        found.end_all()


def run_scenario(regions_world: Any, scenario: Callable[[Regions], Any]) -> None:
    """The scenario in its world, cancelled and failed at the test's own ceiling."""

    async def bounded(r: Regions) -> None:
        try:
            async with asyncio.timeout(CEILING_SECONDS):
                await scenario(r)
        except TimeoutError as error:
            raise AssertionError(f'the test did not end within its ceiling of {CEILING_SECONDS:g} s') from error

    regions_world(bounded)


# --- The reading, stood in ---


@dataclass(frozen=True)
class Asked:
    """One call of the stand-in reading: the step whose process was asked about, whether that process was still there,
    and when."""

    pid: int
    began: Optional[Began]
    alive: bool
    at: float


class Reading:
    """Stands in for `processor_seconds`: `used` says the seconds a held picture's process has used, by the picture's
    name (or None, no reading). Any other process has used a moment, and the caller's own is not written down."""

    def __init__(self, held: Held, used: Callable[[Asked], Optional[float]]):
        self.held, self.used = held, used
        self.asked: list[Asked] = []

    def __call__(self, pid: int) -> Optional[float]:
        if pid == os.getpid():
            return 0.01
        began = self.held.of_process(pid)
        asked = Asked(pid, began, began is not None and running(pid, began.started), time.monotonic())
        self.asked.append(asked)
        return self.used(asked)

    def of(self, name: str) -> list[Asked]:
        return [asked for asked in self.asked if asked.began is not None and asked.began.name == name]


def stand_in_reading(
    r: Regions,
    held: Held,
    used: Callable[[Asked], Optional[float]],
    *,
    able: Optional[bool] = None,
    module: Any = fridge.image_metrics_compute,
) -> Reading:
    """From now until the test ends, `processor_seconds` is a Reading of `used`; with `able`,
    `can_read_processor_seconds` says that. Both on `module`, where that side looks them up as it judges (rule 10):
    the compute worker's, unless the test says the server's (`backend.image_metrics_compute`)."""
    reading = Reading(held, used)
    r.monkeypatch.setattr(module, 'processor_seconds', reading, raising=False)
    if able is not None:
        r.monkeypatch.setattr(module, 'can_read_processor_seconds', lambda: able, raising=False)
    return reading


def used_by_name(seconds: dict[str, float]) -> Callable[[Asked], Optional[float]]:
    """A reading by the picture's name. A process that had not come to its step yet is the only picture's, if there is
    but one."""

    def used(asked: Asked) -> Optional[float]:
        if asked.began is None:
            return next(iter(seconds.values())) if len(seconds) == 1 else 0.0
        return seconds.get(asked.began.name, 0.0)

    return used


def ends_as_it_is_asked(held: Held) -> Callable[[Asked], Optional[float]]:
    """No reading, because the process ended by itself in that moment (rule 9): asked about, a step that waits to be
    let go is let go and one asleep is killed, not by the product, as the out-of-memory killer would; then, once the
    process has gone, None."""

    def used(asked: Asked) -> Optional[float]:
        born = steps.started_at(asked.pid)
        for name in held.names if asked.began is None else [asked.began.name]:
            held.let_go(name)
        ends = time.monotonic() + 30
        while running(asked.pid, born):
            began = held.of_process(asked.pid)
            if began is not None and began.action == 'asleep':
                kill(began)
            assert time.monotonic() < ends, ('the process let go did not end', asked)
            time.sleep(0.005)
        return None

    return used


# --- The limit, and driving a run ---


class Limit:
    """What `unit_deadline()` says from now until the test ends: the limit of a unit of the server's and of one image on
    a compute worker (rule 1). The app's own until the test makes it short."""

    def __init__(self, r: Regions):
        self.own = self.seconds = image_metrics.unit_deadline()
        r.monkeypatch.setattr(image_metrics, 'unit_deadline', lambda: self.seconds)


def server_steps(patch: pytest.MonkeyPatch) -> None:
    """The server hands its steps to the stand-ins, for the pictures that carry a plan."""
    patch.setattr(server_steps_module, 'header', steps.server_header)
    patch.setattr(server_steps_module, 'compute', steps.server_compute)
    patch.setattr(server_steps_module, 'alone', steps.server_alone)


def to_judge(row: dict[str, Any], ids: Sequence[int]) -> bool:
    """Whether the run has one of these samples still before it: past its cursor, and not counted ahead of it by a unit
    of suspects. It only decides which limit the next unit gets (`drive`), never an outcome."""
    checkpoint = row['checkpoint'] or {}
    ahead = checkpoint.get('ahead', [])
    return any(sample_id > checkpoint.get('cursor', 0) and sample_id not in ahead for sample_id in ids)


def settled(transport: Transport) -> bool:
    """Whether every unit the worker downloaded has ended by a call of its own that came back (complete, fail or
    release): the job is the server's a moment before the worker's side of that call is written down."""
    units = [call for call in transport.of('/files/unit.json', 'GET') if call.status == 200]
    endings = [call for path in ('/complete', '/fail', '/release') for call in transport.of(path)]
    return len([call for call in endings if call.status in (200, 422)]) >= len(units)


async def drive(
    r: Regions,
    slot: Any,
    job_id: str,
    limit: Limit,
    *,
    short: Callable[[dict[str, Any]], bool] = lambda row: False,
    seconds: float = SHORT,
    run: Optional[SdkRun] = None,
    stop: Callable[[dict[str, Any]], bool] = lambda row: False,
) -> str:
    """Steps the run, a step of the slot at a time, until it ends (its state then) or `stop(row)` says so; a compute
    worker's unit is waited for. The step's limit is `seconds` where `short(row)` says so, else the app's own."""
    while True:
        row = await job_row(r, job_id)
        the_servers = (row['state'], row['placement']) == ('queued', 'server')
        if the_servers and run is not None and not settled(run.transport):
            await asyncio.sleep(0.02)
            continue
        if row['state'] in FINAL or stop(row):
            return row['state']
        if the_servers:
            limit.seconds = seconds if short(row) else limit.own
            await ready_now(r, job_id)
            assert await step(slot), ('the slot claimed nothing', await shown(r, job_id))
            continue
        assert run is not None, ('an offer or a lease this test has no worker for', row)
        assert not run.task.done(), ('the compute worker stopped during the run', run.task.result())
        await asyncio.sleep(0.05)


async def prepared(r: Regions) -> None:
    """The next sample's id is FIRST_ID, and a run's last step does not wait for a statistics pass."""
    await r.database.execute("SELECT setval(pg_get_serial_sequence('samples', 'id'), $1, false)", FIRST_ID)
    seams.statistics_wait(r, 0.05)


async def held_farm(r: Regions, pictures: dict[str, Optional[bytes]]) -> Farm:
    """A dataset of local samples in this order: a picture's own bytes, or, for None, what image_farm makes for the
    name."""
    await prepared(r)
    f = await image_farm(r, list(pictures), name='g42')
    for name, data in pictures.items():
        if data is not None:
            Path(f.paths[name]).write_bytes(data)
    assert min(f.ids.values()) == FIRST_ID, f.ids
    return f


async def server_run(
    r: Regions,
    f: Farm,
    limit: Limit,
    *,
    judged: Sequence[str] = (),
    seconds: float = SHORT,
) -> dict[str, Any]:
    """A run of the farm on the server alone, asked for and driven to its end, the limit `seconds` while a picture of
    `judged` is still before it. It must succeed. The job as GET /api/jobs/{id} shows it."""
    job_id = await started(r, f.dataset_id)
    ids = [f.ids[name] for name in judged]
    state = await drive(r, runner(r), job_id, limit, short=lambda row: to_judge(row, ids), seconds=seconds)
    found = await shown(r, job_id)
    assert state == 'succeeded', found
    return found


# --- What a run says ---


def none_too_large(result: dict[str, Any], *ids: int) -> None:
    """The rule itself, read before anything else of the result: none of these samples is named too large."""
    found = [entry for entry in result['named']['too_large'] if entry['id'] in ids]
    assert found == [], ('named too large, though the computing did not use the time', found)


def short_of_time(result: dict[str, Any], f: Farm, sizes: dict[str, dict[str, Any]]) -> Outcome:
    """Exactly the samples of `sizes` are counted `short_of_time`, each named by its id, its file path and its size
    (`pixels`, or `bytes`) and nothing else (rule 2), and none is too large. The result, checked for its shape."""
    none_too_large(result, *(f.ids[name] for name in sizes))
    assert result.get('short_of_time') == len(sizes), result
    found = read_result(result)
    expected = [{'id': f.ids[name], 'filepath': f.paths[name], **size} for name, size in sizes.items()]
    assert sorted(found.named['short_of_time'], key=lambda entry: entry['id']) == expected, found.named
    assert found.too_large == 0, found
    return found


def too_large_for_time(result: dict[str, Any], f: Farm, name: str) -> None:
    """The picture is too large with the reason `time` and its pixels, as on the base. Read from the raw result, so
    that a pin holds before the change too."""
    found = [entry for entry in result['named']['too_large'] if entry['id'] == f.ids[name]]
    entry = {'id': f.ids[name], 'filepath': f.paths[name], 'pixels': PIXELS, 'reason': 'time'}
    assert found == [entry], result


def says_it_reached_its_limit(text: str, sample_id: int, used: float, limit: float) -> list[str]:
    """The lines of `text` that hold rule 12's three numbers, however they are worded and rounded: the sample's id, the
    seconds its computing used and the limit."""
    found = []
    for line in text.splitlines():
        plain = re.sub(r'(?<=\d),(?=\d{3}\b)', '', line)
        numbers = [float(number) for number in re.findall(r'(?<![\w.])\d+(?:\.\d+)?(?=s?(?!\w))', plain)]
        if sample_id in numbers and all(any(abs(n - wanted) <= 0.05 for n in numbers) for wanted in (used, limit)):
            found.append(line)
    return found


# --- The SDK's compute worker ---


@dataclass
class WorkerWorld:
    """A run of a farm that the real SDK worker and the server's slot work on, and what the worker sent."""

    f: Farm
    run: SdkRun
    slot: Any
    limit: Limit
    job_id: str

    @property
    def transport(self) -> Transport:
        return self.run.transport

    def of_run(self, ending: str) -> list[Any]:
        """The worker's calls to a path ending so (`/release`, `/fail`, `/complete`), in order."""
        return self.transport.of(ending)

    def units(self) -> list[dict[str, Any]]:
        """The units' files the worker downloaded, in order."""
        calls = self.transport.of('/files/unit.json', 'GET')
        return [json.loads(call.answer) for call in calls if call.status == 200]

    def answers(self) -> list[dict[str, Any]]:
        """The answers the worker uploaded, in order, accepted or not."""
        calls = [call for call in self.transport.calls if call.method == 'PUT' and call.path.endswith('/answer.json')]
        return [json.loads(call.sent) for call in calls]

    def reads(self, *, before: float = float('inf')) -> dict[int, float]:
        """When the worker first read each sample through the server, of the reads that began before `before`."""
        found: dict[int, float] = {}
        for call in sorted(self.transport.calls, key=lambda call: call.began):
            if '/media/' in call.path and call.began < before:
                found.setdefault(int(call.path.rpartition('/')[2]), call.began)
        return found

    def never_answered(self, name: str) -> None:
        """The rule itself, read before anything else: no answer of the worker says anything of this picture."""
        found = [answer['samples'][str(self.f.ids[name])] for answer in self.answers() if self.named(answer, name)]
        assert found == [], ('the worker answered for a picture its computing had no time for', found)

    def named(self, answer: dict[str, Any], name: str) -> bool:
        return str(self.f.ids[name]) in answer['samples']

    async def drive(self, r: Regions, **options: Any) -> str:
        return await drive(r, self.slot, self.job_id, self.limit, run=self.run, **options)

    async def ended(self, r: Regions, **options: Any) -> dict[str, Any]:
        """The run driven to its end, which must be a success: its result."""
        state = await self.drive(r, **options)
        found = await shown(r, self.job_id)
        assert state == 'succeeded', found
        return found['result']


def computing_processes_started(folder: Path, count: int) -> None:
    """New computing processes of the compute worker, `count` of them, each started before the unit whose time counts:
    their start and the SDK's import are not in an ordinary picture's time."""
    module = worker_module()
    module.end_processes()
    pool = module._processes()
    folder.mkdir()
    ready = [pool.submit(steps.here, str(folder), count, 60.0) for _ in range(count)]
    pids = {future.result(timeout=90) for future in ready}
    assert len(pids) == count, pids


@asynccontextmanager
async def worker_world(
    r: Regions,
    pictures: dict[str, Optional[bytes]],
    *,
    cpus: int = 4,
    one_a_unit: bool = False,
) -> AsyncIterator[WorkerWorld]:
    """The farm of `pictures`, the real SDK worker (python -m fridge.worker's main, in a thread) computing with `cpus`
    processes, and a run asked for, its first step not made yet: the test steps the server's slot itself (`drive`), so
    it says which units have the short limit. The server's and the worker's steps are the stand-ins."""
    models_dir(r)
    limit = Limit(r)
    f = await held_farm(r, pictures)
    if one_a_unit:
        seams.one_sample_a_unit(r)
    server_steps(r.monkeypatch)
    worker_steps(r, steps.worker_compute, steps.worker_alone)
    worker_memory(r, most=64 * MIB, free=64 * MIB)
    r.monkeypatch.setattr(worker_module(), '_cpus', lambda: cpus)
    await asyncio.to_thread(computing_processes_started, r.folder / 'computing-processes', cpus)
    async with sdk_worker(r) as run:
        job_id = await started(r, f.dataset_id)
        run.job_id = job_id
        yield WorkerWorld(f, run, runner(r), limit, job_id)


async def holds_its_numbers(r: Regions, f: Farm, *names: str) -> None:
    for name in names:
        await spec.holds_the_numbers_of(r, f, name)
