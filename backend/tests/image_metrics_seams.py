"""What the spec tests of image metrics as a server job (contract g14, first pull request) need from the build that the
contract leaves to it (contract 9.11). Written with those tests, before the code: THE BUILDER FILLS IN EVERY BODY HERE,
keeping each name, signature and what its docstring promises; the tests themselves are not changed. Until a body is
filled in it raises NotImplementedError, and a test that needs it fails saying which.

What is here:
- knobs the app has and the contract leaves unnamed: where the media route and the run read local files from
  (`data_root`), the run's memory (`memory_budget`, and contract 10.1's `memory_free` and `memory_wait`), how many
  samples a unit examines (`one_sample_a_unit`), and how long the run's last step waits for a statistics pass
  (`statistics_wait`);
- two points inside requests where a test can hold one request while it sends another, for the contract's "two
  requests at the same moment, on cue" (section 8): `paused`;
- faults put into the computing of one named file, and a short limit for a unit, for a sample that takes its
  computing process down or outlasts a unit (contract 10.7): `computing_killed`, `computing_raises_memory_error`,
  `computing_crashes`, `unit_time_limit`;
- a stand-in object store for `s3://` samples, whose reads a test can see and slow (contract 10.2, 10.10):
  `object_store`, which answers with an `ObjectStore`; and a short limit for a unit alone: `unit_limit`.

The answers themselves are read as contract section 9 pins them (9.1, 9.2, 9.6), in the tests. What is NOT here,
because the tests find it as the repository's other spec tests find a job kind's: the backend module whose source has
`KIND = 'image_metrics'` on a line of its own, with a `handler(pool)` and a `POLICY`
(test_image_metrics_spec.kind_module). Every knob is set through `r.monkeypatch` (or undone otherwise when the test
ends), so it lasts for one test only.
"""

import asyncio
import dataclasses
import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Optional

from botocore.exceptions import ClientError

from backend import image_metrics, main, media_read
from backend.storage import StorageRoute
from backend.tests.test_regions_spec import Regions

# The pause points `paused` knows (see there).
RUN_REQUEST = 'run-request'
FIELD_OPERATION = 'field-operation'


def _todo(name: str) -> NotImplementedError:
    return NotImplementedError(f'image_metrics_seams.{name} is for the builder to fill in (see its docstring)')


# --- Knobs ---


def data_root(r: Regions, folder: Path) -> None:
    """From now until the test ends, the server's data root (what FRIDGE_DATA_ROOT sets) is `folder`, for the media
    route and for the run alike (rule 2.5: one function decides this for both). A local sample path is read under it,
    a relative one anchored to it, and any path whose real location is outside it is refused, as the media route does
    today."""
    # media_read.resolve_local_path decides for both: the media route passes it its own setting (main.DATA_ROOT), the
    # run reads media_read's.
    r.monkeypatch.setattr(main, 'DATA_ROOT', str(folder))
    r.monkeypatch.setattr(media_read, 'DATA_ROOT', str(folder))


def memory_budget(r: Regions, budget_bytes: int) -> None:
    """From now until the test ends, both of contract 10.1's numbers are `budget_bytes`, whatever memory the machine or
    a container limit gives: the most the runner can have, and free now (rule 2.7's budget, what images computed at
    the same time are admitted against by their pixel count and an object's bytes by twice its length). So a sample
    that alone would need more than it is "too large for this server", and none is ever between the two numbers.
    `memory_free`, called after it, sets free now alone."""
    r.monkeypatch.setattr(image_metrics, 'memory_most', lambda: budget_bytes)
    r.monkeypatch.setattr(image_metrics, 'memory_free', lambda: budget_bytes)


def memory_free(r: Regions, free_bytes: int) -> None:
    """From now until the test ends (or until it is called again), free now (contract 10.1: rule 2.7's budget, read
    when none of the run's images is held, once a unit) is `free_bytes`, whatever memory the machine has; the most the
    runner can have stays what `memory_budget` set. It may be called again during a test, between two units, so that
    memory comes back (or goes): the next unit reads the new number. A sample that alone needs more than free now and
    no more than the most is not counted, and the run waits for memory (10.1)."""
    r.monkeypatch.setattr(image_metrics, 'memory_free', lambda: free_bytes)


def memory_wait(r: Regions, seconds: float) -> None:
    """From now until the test ends, the longest the run waits for memory for one sample (contract 10.1: two minutes in
    the app, its clock kept in the checkpoint and held while a map fit runs here) is `seconds`; then that sample is
    left alone and counted `short_of_memory`, and the run goes on with the next sample."""
    r.monkeypatch.setattr(image_metrics, 'MEMORY_WAIT_SECONDS', seconds)


def one_sample_a_unit(r: Regions) -> None:
    """From now until the test ends, each unit of a run examines at most one of the run's samples (rule 2.1), in the
    order of their ids, as `bulk_jobs.BATCH_SIZE = 1` makes each unit of a bulk job one sample. A sample a unit
    examines and leaves alone (had the numbers, not an image, ...) counts as that unit's one sample. The tests use it
    to act between two units and to read progress (rule 2.9) unit by unit; with a runner slot whose time slice ends
    after one unit (`step_budget_seconds` tiny), each `run_once` then examines one sample."""
    r.monkeypatch.setattr(image_metrics, 'UNIT_SAMPLES', 1)


def statistics_wait(r: Regions, seconds: float) -> None:
    """From now until the test ends, the longest the run's last step waits for a statistics pass that covers its last
    write (rule 2.11, two minutes in the app) is `seconds`; then the run ends all the same, its result saying that
    the ranges come with the next statistics pass (its `ranges` is `next_pass`, contract 9.2)."""
    r.monkeypatch.setattr(image_metrics, 'STATISTICS_WAIT_SECONDS', seconds)


# --- 10.7: a sample that takes its computing process down, or outlasts a unit ---


def computing_killed(r: Regions, file_name: str, *, times: Optional[int] = None) -> None:
    """From now until the test ends, computing the file whose name (the last part of its path) is `file_name` ends the
    process computing it as the kernel's out-of-memory killer would: by SIGKILL, which the runner did not send, while
    that process computes the file. The run sees that computing process lost, its ending a kill (contract 10.7). With
    `times`, only the first `times` computings of the file end so and later ones compute it as usual (so a suspect
    that computes alone after one such loss is computed); without it, every computing of the file does. Every other
    file computes as usual, in whatever process."""
    # The runner hands the fault to the process that computes the file (image_metrics_compute._act_out: SIGKILL).
    r.monkeypatch.setitem(image_metrics.COMPUTE_FAULTS, file_name, image_metrics.Fault('kill', times))


def computing_raises_memory_error(r: Regions, file_name: str, *, times: Optional[int] = None) -> None:
    """From now until the test ends, computing the file whose name (the last part of its path) is `file_name` raises
    MemoryError inside the process computing it, as decoding an image too large for the memory there would; the
    process itself is not ended by it. The run sees a MemoryError from that file's computing (contract 10.7). `times`
    as for `computing_killed`. Every other file computes as usual."""
    r.monkeypatch.setitem(image_metrics.COMPUTE_FAULTS, file_name, image_metrics.Fault('memory', times))


def computing_crashes(r: Regions, file_name: str, *, times: Optional[int] = None) -> None:
    """From now until the test ends, the process computing the file whose name (the last part of its path) is
    `file_name` ends by itself while it computes that file, with a non-zero exit and no signal from outside, as a
    decoder's crash or abort ends one. The run sees that computing process lost, its ending not a kill (contract
    10.7: "any other ending"). `times` as for `computing_killed`. Every other file computes as usual."""
    # os._exit(70) in the process computing it (image_metrics_compute._act_out).
    r.monkeypatch.setitem(image_metrics.COMPUTE_FAULTS, file_name, image_metrics.Fault('crash', times))


def unit_time_limit(r: Regions, seconds: float, file_name: str) -> None:
    """From now until the test ends, the kind's limit for one unit is `seconds` (in the `POLICY` the tests read from
    the kind's module when they make a runner slot after this call, and in the unit's own deadline of contract 10.7,
    a little under it), and computing the file whose name (the last part of its path) is `file_name` does not end
    within that limit, alone or beside others: it outlasts every unit that computes it. Every other file computes as
    usual, well within the limit. The run sees a unit reach its deadline with that file still being computed. The
    tests give `seconds` of 15, room for the last step's five-second looks for a statistics pass (10.4 (12))."""
    # The unit's own deadline (image_metrics.unit_deadline) is read from POLICY when each unit starts.
    r.monkeypatch.setattr(image_metrics, 'POLICY', dataclasses.replace(image_metrics.POLICY, max_unit_seconds=seconds))
    r.monkeypatch.setitem(image_metrics.COMPUTE_FAULTS, file_name, image_metrics.Fault('hang'))


def unit_limit(r: Regions, seconds: float) -> None:
    """From now until the test ends, the kind's limit for one unit is `seconds`, in the `POLICY` the tests read from
    the kind's module when they make a runner slot after this call, and in the unit's own deadline of contract 10.7
    (10.9: the limit less a fifth of it, at most ten seconds less). Nothing else changes: unlike `unit_time_limit`, no
    file is made to outlast it. The tests give `seconds` of 15."""
    # The unit's own deadline (image_metrics.unit_deadline) is read from POLICY when each unit starts.
    r.monkeypatch.setattr(image_metrics, 'POLICY', dataclasses.replace(image_metrics.POLICY, max_unit_seconds=seconds))


# --- 10.2, 10.10: objects in storage ---


@dataclass
class ObjectStore:
    """The stand-in object store `object_store` puts in place, and what the run asked of it, kept up to date as the run
    reads."""

    bucket: str
    # Every read of an object's body begun through the stand-in (the run's, the media route's too), in the order begun:
    # the object's key, and the byte range asked for as (first, last), both inclusive, or None for the whole body.
    reads: list[tuple[str, Optional[tuple[int, int]]]] = field(default_factory=list)
    # The most objects whose bytes were held at one moment, by the run or any other reader through the stand-in. An
    # object counts from the moment a read of its body begins until its reader has let those bytes go: for the run,
    # until the computing process has finished with them, or the runner gave them back to wait (contract 10.2). A
    # ranged read of its first bytes counts as well, for as long as it is held.
    most_held: int = 0


def object_store(
    r: Regions,
    bucket: str,
    objects: dict[str, bytes],
    *,
    slow: Optional[dict[str, float]] = None,
    slow_after: int = 0,
) -> ObjectStore:
    """From now until the test ends, every sample whose path is `s3://<bucket>/<key>`, of any dataset, is read from this
    stand-in, as that dataset's storage would answer it (contract 2.5: through the one reader the media route uses
    too), and nothing is fetched from anywhere else:
    - `objects` holds each object's bytes by its key. A key it does not hold answers as storage's "no such key" does
      (could not be read, `missing`).
    - An object's length, the length of its bytes, is known to the run before its body is read, as storage gives it
      with an answer's headers (contract 10.2). A ranged read answers the bytes it asks for.
    - `slow`: for each key in it, the body of a read of that object arrives only that many seconds after the read
      began (its length is known at once). With `slow_after`, the first `slow_after` reads of each such key's body are
      not slow, and every later one is. A slow read the run gave up is let go when the test ends.
    - The answer records every read of a body begun through this stand-in (`reads`) and the most objects whose bytes
      were held at one moment (`most_held`): the run's reads, and every other read through it, the media route's too
      (contract 10.13); the test reads them. Other objects' reads are not slowed."""
    store = ObjectStore(bucket)
    client = _StandInClient(store, dict(objects), dict(slow or {}), slow_after)
    route = StorageRoute(_STAND_IN, None)  # no storage configuration has this id: it stands for the stand-in

    def routed(original):
        async def route_s3_bucket(dataset_id, wanted, source=None):
            return route if wanted == bucket else await original(dataset_id, wanted, source)

        return route_s3_bucket

    async def get_s3_client():
        return client

    def served(original):
        async def backend_for_route(wanted, source=None):
            return SimpleNamespace(get_s3_client=get_s3_client) if wanted == route else await original(wanted, source)

        return backend_for_route

    # The one reader (media_read) for the run, and the media route's own names for it (main._media_rules).
    for module in (media_read, main):
        r.monkeypatch.setattr(module, 'route_s3_bucket', routed(module.route_s3_bucket))
        r.monkeypatch.setattr(module, 'backend_for_route', served(module.backend_for_route))
    # A slow read the run gave up is let go when the test ends, as monkeypatch puts the attribute back.
    r.monkeypatch.setattr(_Ending(client.ended), 'live', True)
    return store


# A storage configuration id no row has: the route `object_store` answers for its bucket.
_STAND_IN = -20261203


class _Ending:
    """Sets `ended` when monkeypatch puts `live` back at the test's end."""

    ended: threading.Event
    live: bool

    def __init__(self, ended: threading.Event):
        object.__setattr__(self, 'ended', ended)
        object.__setattr__(self, 'live', False)

    def __setattr__(self, name: str, value: Any) -> None:
        object.__setattr__(self, name, value)
        if name == 'live' and not value:
            self.ended.set()


class _StandInClient:
    """An S3 client for `object_store`: get_object answers the object's length with its headers, and a body read later,
    whole or by a byte range."""

    def __init__(self, store: ObjectStore, objects: dict[str, bytes], slow: dict[str, float], slow_after: int):
        self.store, self.objects, self.slow, self.slow_after = store, objects, slow, slow_after
        self.lock = threading.Lock()
        self.ended = threading.Event()
        self.held = 0
        self.slowed: dict[str, int] = {}  # reads of a slow key's body begun

    def get_object(self, Bucket: str, Key: str, Range: Optional[str] = None, **_: Any) -> dict:
        if Key not in self.objects:
            error = {'Code': 'NoSuchKey', 'Message': 'The specified key does not exist.'}
            raise ClientError({'Error': error, 'ResponseMetadata': {'HTTPStatusCode': 404}}, 'GetObject')
        data = self.objects[Key]
        span: Optional[tuple[int, int]] = None
        answer: dict[str, Any] = {'ContentType': 'image/png'}
        if Range is not None:
            first, last = (int(part) for part in Range.removeprefix('bytes=').split('-'))
            last = min(last, len(data) - 1)
            span = (first, last)
            answer['ContentRange'] = f'bytes {first}-{last}/{len(data)}'
            data = data[first : last + 1]
        answer['ContentLength'] = len(data)
        answer['Body'] = _StandInBody(self, Key, data, span)
        return answer

    def began(self, key: str, span: Optional[tuple[int, int]]) -> float:
        """A read of a body begins: recorded and counted as held; answers how long its bytes take to arrive."""
        with self.lock:
            self.store.reads.append((key, span))
            self.held += 1
            self.store.most_held = max(self.store.most_held, self.held)
            if key not in self.slow:
                return 0.0
            self.slowed[key] = self.slowed.get(key, 0) + 1
            return self.slow[key] if self.slowed[key] > self.slow_after else 0.0

    def let_go(self) -> None:
        with self.lock:
            self.held -= 1


class _StandInBody:
    """An object's body: its read counts as held from its start until the body is closed, which is when the runner
    lets the bytes go (media_read.close_s3_body); closing it ends a slow read still waiting."""

    def __init__(self, client: _StandInClient, key: str, data: bytes, span: Optional[tuple[int, int]]):
        self.client, self.key, self.data, self.span = client, key, data, span
        self.position = 0
        self.started = self.counted = False
        self.closed = threading.Event()

    def _given_up(self) -> bool:
        return self.closed.is_set() or self.client.ended.is_set()

    def read(self, amt: Optional[int] = None) -> bytes:
        if not self.started:
            self.started = True
            if self.closed.is_set():
                return b''
            self.counted = True
            delay = self.client.began(self.key, self.span)
            waited = 0.0
            while waited < delay and not self._given_up():
                self.closed.wait(min(0.05, delay - waited))
                waited += 0.05
            if self._given_up():
                return b''
        end = len(self.data) if amt is None else min(len(self.data), self.position + amt)
        chunk = self.data[self.position : end]
        self.position = end
        return chunk

    def close(self) -> None:
        if not self.closed.is_set():
            self.closed.set()
            if self.counted:
                self.client.let_go()


# --- Two requests at the same moment ---


@dataclass
class Pause:
    """A request held at a pause point: `reached` is set when it gets there; it goes on when `go` is set."""

    reached: asyncio.Event = field(default_factory=asyncio.Event)
    go: asyncio.Event = field(default_factory=asyncio.Event)


@asynccontextmanager
async def paused(r: Regions, point: str) -> AsyncIterator[Pause]:
    """Within the block, the FIRST request (served by the app in this test's event loop) that reaches `point` sets
    `pause.reached` and waits there, holding whatever it holds at that point, until the test sets `pause.go`; any
    later request passes the point without stopping. Leaving the block sets `go`, so nothing stays held. The points:

    - RUN_REQUEST: in POST /datasets/{id}/image-metrics, after every check of rules 1.3 and 1.4 has been made (a
      field job in the way, one run a dataset) under the field gate held at least shared and the lock of rule 1.4,
      and before the run is queued and the request's transaction commits; a request whose check found an
      unfinished run of the dataset stops here too, before it answers with that run (or is refused for the other
      `recompute`). Both stay held while paused.
    - FIELD_OPERATION: in a rename, clone or clear of a field (inline, and asked for as a job), after its check of
      rule 2.6 for an unfinished run, under the field gate held exclusive, and before the request's transaction
      commits. The gate stays held while paused.
    """
    pause = Pause()
    held = False

    async def hold(name: str) -> None:
        nonlocal held
        if name != point or held:
            return
        held = True
        pause.reached.set()
        await pause.go.wait()

    r.monkeypatch.setattr(image_metrics, 'pause_point', hold)
    try:
        yield pause
    finally:
        pause.go.set()
        held = True  # any later request passes, until the test ends and the point is put back
