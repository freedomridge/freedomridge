"""Image metrics computed by a job on the server (docs/DATASET_MANAGEMENT.md, "Image metrics"): the eight numbers
fridge.compute_image_metrics gives (EIGHT), for the images and objects of a dataset, each from its own file, read as
the media route reads it (backend/media_read.py). Started from Dataset Settings or the SDK
(POST /datasets/{id}/image-metrics, routers/image_metrics.py), one job of KIND a dataset at a time.

What a run takes and what it writes:
- Its samples are those of RUN_KINDS (image, object, unknown: a `.tif` is unknown) the dataset had when the run was
  asked for, up to the highest id then; which samples are read is decided by media_type before any file is opened,
  so a video or an audio file is never downloaded.
- By default it fills in what is missing: a sample whose eight keys all hold a number is left alone, a key that holds
  something else (a text an older write left) is left as it is, and the missing keys are written. Which keys are
  missing is decided in the unit's own UPDATE, on the row as it is written, so a value written while the unit
  computed stays. With `recompute` all eight are written, whatever is stored.
- A unit registers what it writes, after writing it, in one transaction, and judges it by the types registration gives
  back, as every writer does (field_registry.register_fields): a field's record exists only where a value was written.
  A field it newly registers gets the SDK's description and unit (fridge.COMPUTED_FIELD_DESCRIPTIONS) with that
  registration. A field of the eight that is not a number field fails the run (9.5's answer, as the request refuses it).
- A sample's failure never fails the run: a file that is missing, refused, outside what the media route may read, an
  http(s):// path, no image, too large for this server or refused by Pillow's size guard is left alone and counted.
  Storage that does not answer as it should (connection errors, 5xx, throttling, credentials; or every read of a unit
  refused the same way) is tried again as the queue retries, and fails the run only after the queue's limit.

How it runs:
- In lane `background`, its own (docs/architecture/JOBS.md): no other job of the dataset waits for it, and it waits
  for none. Each unit takes the field gate shared by try-lock and gives way when it is busy.
- A unit aims at UNIT_SECONDS whatever the images' size. Images are decoded and measured in processes of their own at
  the lowest CPU priority (image_metrics_compute), as many at once as the runner has CPUs, admitted by their pixel
  count against the memory free now, read when none of the run's images is held (memory_free, map_refit's). A sample
  is judged alone against two numbers (10.1): one that needs more than the most the runner can have (memory_most) is
  not decoded and is counted as too large for this server; one that needs more than is free now ends the unit just
  before it, and the run gives its slot up and waits for memory, at most MEMORY_WAIT_SECONDS a sample, its clock in
  the checkpoint and held while a map fit runs here; when that runs out the sample is counted as short of memory.
- A sample whose computing takes its process down (a crash, the out-of-memory killer, a MemoryError) or outlasts a
  unit fails that unit's try, which names the samples then in a computing process (ComputeLost); the next unit
  computes them first, each alone in processes of its own (_suspects_unit), and counts one that fails alone (too
  large, for memory or time, or undecodable), so no sample fails the run. One that outlasts the unit alone too is too
  large for time only where its computing used the time itself (image_metrics_compute.used_its_time). Otherwise the
  machine was busy, or its file came slowly: it is counted short of time, and a later run takes it, as it takes every
  sample without its numbers.
- Its last step asks the ordinary statistics refresh and waits up to STATISTICS_WAIT_SECONDS for the pass that covers
  its last write, so the sidebar shows the numbers' ranges when the run ends; then it ends all the same.
- A compute worker started with this kind (python -m fridge.worker --kinds map_refit,image_metrics) that is free and
  may take the run is offered a unit in place of the server's, computes it on its own machine and answers; the server
  checks the answer and writes it as its own. An offer no worker claims within OFFER_SECONDS, and any unit a worker
  does not answer, the server computes ("A compute worker's units", below).

The result counts each of the run's samples once, by the first of these that applies: gone, too large, could not be
read where the header shows it (Pillow's size guard: never waited for), short of memory, short of time, could not be
read otherwise (by cause), not an image, holds something else, computed, had the numbers; names up to NAMED of each
kind it left alone; and says how many of the dataset are video or audio and whether the ranges are ready.
"""

import asyncio
import copy
import json
import logging
import math
import multiprocessing
import os
import signal
import threading
import time
import uuid
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import asyncpg

from . import field_types, image_metrics_compute, job_queue, job_wait, media_read
from .api_errors import CodedHTTPException
from .field_registry import invalidate_values, register_fields
from .job_runner import StepResult
from .map_artifacts import LocalArtifactStore

logger = logging.getLogger(__name__)
KIND = 'image_metrics'
# A compute worker's units (contract g14b). An offer waits OFFER_SECONDS for a worker's claim, counted on the
# database's clock from the later of the job's available_at and updated_at; then a server runner takes the unit back
# (job_queue.claim_job, through POLICY: built from it once, here). After an offer that ended without an accepted
# answer, no unit of the run is offered for OFFER_PAUSE_SECONDS. A worker computes a unit for about
# WORKER_UNIT_SECONDS; a link to an object lives LINK_SECONDS at most; SERVER_READS reads through the server go at once
# (routers/workers.py: the pool of those reads, made from it). Each but OFFER_SECONDS is read where it is used.
OFFER_SECONDS = 60
OFFER_PAUSE_SECONDS = 600
WORKER_UNIT_SECONDS = 60
LINK_SECONDS = 600
# One (contract g14b, 9.4, measured on two CPUs with 3 MP photos): a worker reading through the server back to back,
# one read at a time, slows a page's thumbnail by 6% (p95 12%), its reads' threads at the lowest CPU priority
# (routers/workers.py); at normal priority it was 13% to 19%, and more at two or four at once.
SERVER_READS = 1
# A unit aims at UNIT_SECONDS. Its own deadline (unit_deadline) is a little under the limit for one unit here: a unit
# that reaches it with images still being computed ends those processes and fails its try, naming them (10.7).
POLICY = job_queue.JobPolicy(
    max_unit_seconds=120,
    max_failures=6,
    retry_seconds=5,
    max_retry_seconds=300,
    compute_offer_seconds=OFFER_SECONDS,
)
LANE = 'background'

# The eight numbers, in the order compute_image_metrics gives them.
EIGHT = (
    'brightness',
    'blurriness',
    'contrast',
    'entropy',
    'salt_and_pepper',
    'saturation',
    'pct_underexposed',
    'pct_overexposed',
)
RUN_KINDS = ('image', 'object', 'unknown')  # the media types a run reads; video and audio never
UNIT_SECONDS = 10.0
# The most samples one unit examines: a unit's write then commits within the queue's publication budget. Tests make it
# one (tests/image_metrics_seams.py).
UNIT_SAMPLES = 10_000
_WINDOW = 1000  # samples read from the database at a time
# Bytes a pixel computing needs at its peak (measured: 21 to 22 for RGB, 26 with alpha; the Laplacian's two float64
# arrays are the peak), beside the encoded file where it is held in memory.
BYTES_PER_PIXEL = 26
STATISTICS_WAIT_SECONDS = 120.0
_STATISTICS_POLL_SECONDS = 5.0  # in one step, before the run gives its slot up and looks again later
# The longest one sample waits for free memory (10.1), not counting the time a map fit runs here; a test sets it.
MEMORY_WAIT_SECONDS = 120.0
NAMED = 20  # samples named of each kind left alone
CAUSES = ('missing', 'refused', 'remote_path', 'not_allowed', 'size_guard', 'undecodable')
KINDS = (
    'gone',
    'too_large',
    'short_of_memory',
    'short_of_time',
    'could_not_be_read',
    'not_an_image',
    'holds_something_else',
    'computed',
    'had_numbers',
)
_NAMED_KINDS = (
    'holds_something_else',
    'not_an_image',
    'too_large',
    'short_of_memory',
    'short_of_time',
    'could_not_be_read',
)
# A map fit running here (10.1): a running map_refit whose lease holds, under a runner of this server; a remote
# worker's id is `compute-` and a UUID and nothing else (routers/workers.py), a runner's its host's name, a colon and
# a UUID (job_runner.py), and a host may be named `compute-01`.
_FIT_RUNNING = """SELECT EXISTS (
    SELECT 1 FROM jobs WHERE kind = 'map_refit' AND state = 'running' AND lease_expires_at > clock_timestamp()
       AND worker_id !~ '^compute-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')"""
# Points where a test may hold a request (tests/image_metrics_seams.py, `paused`).
RUN_REQUEST = 'run-request'
FIELD_OPERATION = 'field-operation'
_RUN_LOCK = 'image-metrics:{}'  # hashtextextended key: one run request of a dataset at a time (rule 1.4)


async def pause_point(point: str) -> None:
    """A point where a test may hold a request (tests/image_metrics_seams.py); in the app it does nothing."""


@dataclass
class Fault:
    """A fault a test puts into the computing of one file (tests/image_metrics_seams.py): 'kill', 'memory', 'crash'
    or 'hang' (image_metrics_compute._act_out), for the next `times` computings of it, or every one (None)."""

    kind: str
    times: Optional[int] = None


# By a file's name (the last part of its path). Empty in the app: nothing is ever put into a computing there.
COMPUTE_FAULTS: dict[str, Fault] = {}


def _fault(path: str) -> Optional[str]:
    """The fault for this computing of `path`, if a test put one in, counted off its `times`."""
    fault = COMPUTE_FAULTS.get(path.rstrip('/').rsplit('/', 1)[-1])
    if fault is None or fault.times == 0:
        return None
    if fault.times is not None:
        fault.times -= 1
    return fault.kind


def unit_deadline() -> float:
    """Seconds a unit may run before it ends its computing and fails its try (10.7): a little under the kind's limit
    for one unit, leaving it the time to end the computing processes and say which samples they held."""
    limit = POLICY.max_unit_seconds
    return limit - min(10.0, limit * 0.2)


def memory_free() -> int:
    """Free now (rule 2.7, 10.1): what the images computed at once may use, read when none of the run's images is
    held; what the map fit sizes itself on, the memory available less a fifth of the machine's, and never more than
    the job runner's own container leaves. Zero and below when the server is busy (a map fit takes what is free)."""
    from . import map_refit

    return map_refit.fit_allowance()[0]


def memory_most() -> int:
    """The most the runner's images can ever have (10.1): the machine's memory less the fifth kept free, and never
    more than the job runner's own container limit where one is set. A sample that alone needs more is too large for
    this server; without a limit it overstates, counting what other services hold for good."""
    from . import map_refit

    total = map_refit.host_memory()[0]
    most = total - int(map_refit.KEEP_FREE_FRACTION * total)
    limit = map_refit.cgroup_limit()
    return most if limit is None else min(most, limit)


async def fit_running(source: Any) -> bool:
    """Whether a map fit is running here (10.1): the one job that takes the free memory on purpose, and it ends; a
    sample's wait for memory does not run meanwhile. A row a dead runner left behind, its lease run out, is none."""
    return bool(await source.fetchval(_FIT_RUNNING))


def _cpus() -> int:
    # os.process_cpu_count is Python 3.13+ (requires-python is 3.12); either can answer None.
    return max(1, getattr(os, 'process_cpu_count', os.cpu_count)() or 1)


class StorageUnavailable(ConnectionError):
    """Storage as a whole is not answering as it should (rule 2.3): the unit is tried again as the queue retries,
    and the run fails only after the queue's limit, saying what storage answered. No sample is counted for it."""


class ComputeLost(ConnectionError):
    """A unit's computing was lost (10.7): a computing process died (a decoder's crash, the out-of-memory killer), one
    raised MemoryError, or the unit reached its deadline with images still being computed (their processes are ended).
    It fails the try, a transient error the queue tries again; `job_error` names the samples then being computed, the
    suspects, which the queue records with the error and the next unit computes first, each alone."""

    def __init__(self, message: str, suspects: list[int], why: str):
        super().__init__(message)
        self.job_error = {'code': why, 'suspects': suspects}


# --- Refusals ------------------------------------------------------------------------------------------------------


def _not_numbers_detail(fields: list[dict], prefix: str) -> str:
    named = ', '.join(f"'{field['field']}' ({field['type']})" for field in fields)
    one = len(fields) == 1
    return (
        f"{prefix}{named} {'is not a number field' if one else 'are not number fields'}, and the image metrics are "
        f"numbers written under these fixed names. Change {'its' if one else 'their'} type to number, or rename or "
        f"clear {'that field' if one else 'those fields'}. Retrying won't pass."
    )


async def not_numbers(source: Any, dataset_id: int) -> list[dict]:
    """The fields of the eight that exist with a type other than number or no type yet, a list column with type
    `list` among them: [{"field", "type"}] in the eight's order."""
    rows = await source.fetch(
        """SELECT field_name, field_type FROM dataset_fields
           WHERE dataset_id = $1 AND field_name = ANY($2::text[]) AND origin <> 'system'
             AND field_type NOT IN ('number', 'unknown')""",
        dataset_id,
        list(EIGHT),
    )
    types = {row['field_name']: row['field_type'] for row in rows}
    return [{'field': name, 'type': types[name]} for name in EIGHT if name in types]


def refusal(fields: list[dict]) -> CodedHTTPException:
    """The request's 422 for fields of the eight that are not number fields (contract g14, 9.5: the quality routes'
    own)."""
    return CodedHTTPException(
        422,
        _not_numbers_detail(fields, 'Nothing was computed: '),
        'value_does_not_fit',
        body={'fields': fields},
    )


def _unit_refusal(fields: list[dict]) -> job_wait.JobUnprocessable:
    """A unit's: the run fails with 9.5's answer, the units before it written."""
    error = job_wait.JobUnprocessable(
        _not_numbers_detail(fields, 'This unit wrote nothing (the units before it stay written): '),
    )
    error.job_error = {'code': 'value_does_not_fit', 'fields': fields}  # type: ignore[attr-defined]
    return error


async def unfinished_run(source: Any, dataset_id: int) -> Optional[asyncpg.Record]:
    """The dataset's unfinished run (queued or started, a unit waiting to be tried again included), if any."""
    return await source.fetchrow(
        f"""SELECT {job_queue.JOB_COLUMNS} FROM {job_queue.JOB_TABLE}
            WHERE kind = $1 AND dataset_id = $2 AND state IN ('queued', 'running')
            ORDER BY created_at, jobs.id LIMIT 1""",
        KIND,
        dataset_id,
    )


def _touched(operation: str, field: str, new_name: Optional[str]) -> list[str]:
    """Which of the eight a rename, clone or clear touches: a rename or a clear of one, a rename or clone onto one."""
    named: dict[str, list[Optional[str]]] = {'rename': [field, new_name], 'clone': [new_name], 'clear': [field]}
    names = named.get(operation, [])
    return [name for name in EIGHT if name in names]


async def refuse_while_running(
    connection: Any,
    dataset_id: int,
    operation: str,
    field: str,
    new_name: Optional[str] = None,
) -> None:
    """Rule 2.6: a rename or a clear of one of the eight, or a rename or clone onto one, is refused while a run of the
    dataset is unfinished (409 image_metrics_running, naming it): the run would go on writing the name ahead of it.
    Called under the field gate held exclusive, which a run's request holds shared."""
    touched = _touched(operation, field, new_name)
    run = await unfinished_run(connection, dataset_id) if touched else None
    if run is not None:
        raise CodedHTTPException(
            409,
            f"Image metrics are being computed on this dataset (job {run['id']}), and '{touched[0]}' is one of the "
            f'fields it writes: cancel the run in Jobs, or wait for it to end, then {operation} the field.',
            'image_metrics_running',
            body={'job_id': str(run['id'])},
        )


async def _field_job(connection: Any, dataset_id: int) -> Optional[asyncpg.Record]:
    """An unfinished field job of the dataset that renames or clears one of the eight, or renames or clones onto one
    (rule 1.3)."""
    return await connection.fetchrow(
        """SELECT id, args->>'operation' AS operation FROM jobs
           WHERE dataset_id = $1 AND kind = 'bulk_mutation' AND state IN ('queued', 'running')
             AND ((args->>'operation' IN ('rename', 'clear') AND args->>'field_name' = ANY($2::text[]))
               OR (args->>'operation' IN ('rename', 'clone') AND args->>'new_name' = ANY($2::text[])))
           ORDER BY created_at, id LIMIT 1""",
        dataset_id,
        list(EIGHT),
    )


# --- The request ---------------------------------------------------------------------------------------------------


async def request_run(connection: Any, dataset_id: int, user: dict, recompute: bool) -> tuple[dict, bool]:
    """Ask for a run, in the caller's transaction: (the run, whether it was there already). One run a dataset (rule
    1.4): under the field gate held shared and this dataset's run lock, a request finds any unfinished run, whoever
    asked for it, and with the same `recompute` answers with it; with another it is refused (409). Refused before,
    in this order (contract 10.5): a deleting dataset (as every job), an unfinished field job renaming, clearing or
    cloning onto one of the eight (409), a field of the eight that is not a number field (422). The run's samples and
    its progress total are counted here, with the highest id, under the lock."""
    from .field_registry import lock_field_lifecycle

    await lock_field_lifecycle(connection, dataset_id)
    await connection.execute('SELECT pg_advisory_xact_lock(hashtextextended($1, 0))', _RUN_LOCK.format(dataset_id))
    await connection.execute('SELECT require_writable_dataset($1)', dataset_id)
    # The field job before the types (contract 10.5): a rename or clone onto one of the eight makes the target's record
    # at once with the source's type, and "change its type" is the wrong advice for a field a job is still making.
    blocking = await _field_job(connection, dataset_id)
    if blocking is not None:
        raise CodedHTTPException(
            409,
            f"An unfinished {blocking['operation']} of one of the image metrics' fields (job {blocking['id']}) would "
            'move the field the run writes: let it finish, or cancel it, then start the run.',
            'field_job_unfinished',
            body={'job_id': str(blocking['id'])},
        )
    fields = await not_numbers(connection, dataset_id)
    if fields:
        raise refusal(fields)
    existing = await unfinished_run(connection, dataset_id)
    await pause_point(RUN_REQUEST)
    if existing is not None:
        if bool(existing['args'].get('recompute')) != recompute:
            doing = 'computing all samples again' if existing['args'].get('recompute') else 'filling in what is missing'
            raise CodedHTTPException(
                409,
                f"Image metrics are already being computed on this dataset (job {existing['id']}), {doing}: wait for "
                'it to end, or cancel it in Jobs, then start the run you want.',
                'image_metrics_running',
                body={'job_id': str(existing['id'])},
            )
        return dict(existing), True
    counted = await connection.fetchrow(
        """SELECT COALESCE(max(id), 0) AS last, count(*) FILTER (WHERE media_type = ANY($2::text[])) AS samples,
                  count(*) FILTER (WHERE media_type IN ('video', 'audio')) AS video_or_audio
           FROM samples WHERE dataset_id = $1""",
        dataset_id,
        list(RUN_KINDS),
    )
    job = await job_queue.enqueue_job(
        connection,
        KIND,
        dataset_id=dataset_id,
        args={'recompute': recompute, 'total': counted['samples'], 'video_or_audio': counted['video_or_audio']},
        barrier={'max_id': counted['last']},
        lane=LANE,
        created_by=user['id'],
    )
    await connection.execute(
        'UPDATE jobs SET progress_total = $2, message = $3 WHERE id = $1',
        job['id'],
        counted['samples'],
        _progress_message(0, counted['samples']),
    )
    return {**job, 'progress_total': counted['samples']}, False


async def overview(source: Any, dataset_id: int) -> dict:
    """What the page shows before starting (rule 1.2, contract 9.1): the samples of a run's kinds, how many have the
    eight numbers and how many lack them, how many are video or audio, and the unfinished run. It reads every
    sample's metadata, so the page asks it when the tab opens and when a run ends, never on a timer."""
    every = ' AND '.join(f"jsonb_typeof(metadata -> '{name}') = 'number'" for name in EIGHT)
    counted = await source.fetchrow(
        f"""SELECT count(*) FILTER (WHERE media_type = ANY($2::text[])) AS samples,
                   count(*) FILTER (WHERE media_type = ANY($2::text[]) AND {every}) AS with_numbers,
                   count(*) FILTER (WHERE media_type IN ('video', 'audio')) AS video_or_audio
            FROM samples WHERE dataset_id = $1""",
        dataset_id,
        list(RUN_KINDS),
    )
    run = await unfinished_run(source, dataset_id)
    return {
        'samples': counted['samples'],
        'with_numbers': counted['with_numbers'],
        'without_numbers': counted['samples'] - counted['with_numbers'],
        'video_or_audio': counted['video_or_audio'],
        'run': None if run is None else {'job_id': str(run['id']), 'recompute': bool(run['args'].get('recompute'))},
    }


# --- Computing -----------------------------------------------------------------------------------------------------

_executor: Optional[ProcessPoolExecutor] = None


def _context():
    methods = multiprocessing.get_all_start_methods()
    return multiprocessing.get_context('forkserver' if 'forkserver' in methods else 'spawn')


def _processes() -> ProcessPoolExecutor:
    """The computing processes, started on first use and kept for the runner's life (image_metrics_compute)."""
    global _executor
    if _executor is None:
        _executor = ProcessPoolExecutor(
            max_workers=_cpus(),
            mp_context=_context(),
            initializer=image_metrics_compute.start,
        )
    return _executor


def end_processes() -> None:
    """End the computing processes now, whatever they compute (a unit that reached its deadline, or one of them
    lost): the next unit starts new ones."""
    global _executor
    executor, _executor = _executor, None
    if executor is None:
        return
    for process in list((getattr(executor, '_processes', None) or {}).values()):
        if process.is_alive():
            process.kill()
    executor.shutdown(wait=False, cancel_futures=True)


class _Lost(Exception):
    """A unit's computing process was lost (the unit's `lost` names the suspects)."""


class _Deadline(Exception):
    """The unit reached its deadline."""


async def _by(awaitable, deadline: float):
    """`awaitable` within the unit's deadline (time.monotonic()), else _Deadline."""
    try:
        return await asyncio.wait_for(awaitable, timeout=max(0.0, deadline - time.monotonic()))
    except (TimeoutError, asyncio.TimeoutError):
        raise _Deadline() from None


async def _alone(step: str, source: str | bytes, fault: Optional[str], seconds: float) -> tuple[str, Any]:
    """One step of one suspect computed alone, in a process of its own whose ending is read (10.7): its answer
    (('ok', ...), ('error', why), ('memory', None) for a MemoryError); ('limit', the processor time it had used, or
    None without a reading) when it outlasted `seconds` and was ended here; or ('ended', how) where it gave none: 'kill'
    when a SIGKILL this runner did not send ended it (the out-of-memory killer's), 'crash' for any other ending (a
    signal of its own such as SIGSEGV or SIGABRT, or a non-zero exit)."""
    context = _context()
    receiving, sending = context.Pipe(duplex=False)
    process = context.Process(
        target=image_metrics_compute.alone,
        args=(sending, step, source, fault),
        daemon=True,
    )
    process.start()
    sending.close()
    answer: Any = None
    try:
        if not await asyncio.to_thread(receiving.poll, max(0.0, seconds)):
            able = image_metrics_compute.can_read_processor_seconds()
            used = image_metrics_compute.processor_seconds(process.pid) if able else None
            # A platform that gives the reading gives none of a process that has ended: it ended by itself just now, and
            # its ending is read as any other's.
            if not able or used is not None or not await asyncio.to_thread(receiving.poll, 5):
                answer = 'limit', used
                process.kill()
        if answer is None:
            try:
                answer = receiving.recv()
            except EOFError:  # it ended without answering
                pass
        await asyncio.to_thread(process.join, 30)
    finally:
        if process.is_alive():  # cancelled meanwhile: nothing goes on computing for a unit that is over
            process.kill()
        receiving.close()
    if answer is not None:
        return answer
    return 'ended', 'kill' if process.exitcode == -signal.SIGKILL else 'crash'


class _Budget:
    """The memory of a unit's images held or being computed, taken against the unit's budget (rule 2.7): an S3
    object's bytes (twice its length) from before its body is read, and its pixels' need from before it is decoded
    (contract 10.2). Only a sample that holds nothing waits for room (take); one that holds bytes only takes what fits
    now (try_take), so no two samples can each wait for room the other's bytes take."""

    def __init__(self, total: int):
        self.total, self.used = total, 0
        self._waiting: list[asyncio.Future] = []

    def try_take(self, need: int) -> bool:
        if self.used + need > self.total:
            return False
        self.used += need
        return True

    async def take(self, need: int) -> None:
        while not self.try_take(need):
            waiter = asyncio.get_running_loop().create_future()
            self._waiting.append(waiter)
            try:
                await waiter
            finally:
                if waiter in self._waiting:
                    self._waiting.remove(waiter)

    def give(self, need: int) -> None:
        self.used -= need
        waiting, self._waiting = self._waiting, []
        for waiter in waiting:
            if not waiter.done():
                waiter.set_result(None)


class _Opening:
    """An object's open, in a thread: given up before the call ends (the unit's deadline, a cancel), the answer's
    body is closed when it ends, so it holds no connection (10.13)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._given_up = False
        self._body: Any = None

    def open(self, client: Any, bucket: str, key: str) -> tuple[Optional[int], Any]:
        length, body = media_read.open_s3_object(client, bucket, key)
        with self._lock:
            if not self._given_up:
                self._body = body
                return length, body
        media_read.close_s3_body(body)
        return length, None

    def give_up(self) -> None:
        with self._lock:
            self._given_up, body = True, self._body
        if body is not None:  # it ended just before it was given up
            media_read.close_s3_body(body)


class _Unit:
    """One unit's reading and computing: each sample's outcome, by id. In the shared computing processes, or, for a
    suspect (`alone_until`, a deadline), each step in a process of its own."""

    def __init__(self, pool: Any, dataset_id: int, free: Optional[int] = None):
        self.pool, self.dataset_id = pool, dataset_id
        self.most = memory_most()
        # Free now, read when none of the run's images is held (or as the look before the unit read it).
        self.budget = _Budget(max(0, memory_free()) if free is None else free)
        self.slots = asyncio.Semaphore(_cpus())
        self.storage_reads: list[Optional[str]] = []  # each S3 read's refusal code, None for one that was read
        self.computing: set[int] = set()  # the samples in a computing process now
        self.reading: set[int] = set()  # the samples whose object is being opened or read now (10.10)
        self.lost: Optional[list[int]] = None  # the suspects, when a computing process was lost
        self.wait_from: Optional[int] = None  # the lowest sample that waits for memory (10.1): the unit ends before it
        self.abandoned = False  # a computing given up while its process went on with it

    def at_risk(self) -> list[int]:
        """The suspects when the unit reaches its deadline (10.10): those lost with a process, those in a process now,
        and those whose object is being read."""
        return sorted({*(self.lost or []), *self.computing, *self.reading})

    async def _pooled(self, sample: asyncpg.Record, step: str, source: str | bytes) -> tuple[str, Any]:
        sample_id = sample['id']
        async with self.slots:  # one sample a process: a sample in `computing` is in a process
            if self.lost is not None:  # the unit's try has failed: nothing more is computed in it
                raise _Lost()
            args: tuple[Any, ...] = (source,) if step == 'header' else (source, _fault(sample['filepath']))
            function = image_metrics_compute.header if step == 'header' else image_metrics_compute.compute
            self.computing.add(sample_id)
            try:
                return await asyncio.get_running_loop().run_in_executor(_processes(), function, *args)
            except (BrokenProcessPool, MemoryError):
                if self.lost is None:  # every sample in a process now: the pool's other tasks fail with it
                    self.lost = sorted(self.computing)
                end_processes()
                raise _Lost() from None
            except asyncio.CancelledError:
                self.abandoned = True  # its process may go on computing it
                raise
            finally:
                self.computing.discard(sample_id)

    async def _storage(self, sample_id: int, call, *args):
        """A call to storage for this sample in a thread, the sample counted as being read meanwhile (10.10)."""
        self.reading.add(sample_id)
        try:
            return await asyncio.to_thread(call, *args)
        finally:
            self.reading.discard(sample_id)

    def _storage_failed(self, error: media_read.StorageError, target: media_read.S3Object) -> dict:
        """A sample's storage error as its outcome (missing, refused), or storage as a whole (StorageUnavailable)."""
        failure = media_read.storage_failure(error)
        if failure == 'storage':
            raise StorageUnavailable(
                f"Storage didn't answer as it should for s3://{target.bucket}: "
                f'{error.code or "no answer"} ({error.__cause__ or error})',
            ) from error
        return _unread(failure)

    async def _open(self, sample_id: int, client: Any, target: media_read.S3Object, *, first: bool) -> tuple | dict:
        """(length, body not read yet), the length from storage's answer before its body (10.2), None where the
        answer gave none; or the sample's outcome where storage refused or has no such object. The first open of a
        sample is one of the unit's reads (2.3). An open given up before it ends (the deadline, a cancel) has its
        body closed when the call ends (10.13)."""
        opening = _Opening()
        try:
            opened = await self._storage(sample_id, opening.open, client, target.bucket, target.key)
        except media_read.StorageError as error:
            outcome = self._storage_failed(error, target)
            if first:
                self.storage_reads.append(
                    (error.code or str(error.status)) if outcome.get('cause') == 'refused' else None,
                )
            return outcome
        except BaseException:
            opening.give_up()
            raise
        if first:
            self.storage_reads.append(None)
        return opened

    async def _read(self, sample_id: int, target: media_read.S3Object, body: Any) -> bytes | dict:
        """The body `body`, or the sample's outcome where storage failed mid-body. Given up (the unit's deadline, a
        cancel), the body is closed, which ends the read in its thread."""
        try:
            return await self._storage(sample_id, media_read.read_s3_body, body, target.bucket, target.key)
        except media_read.StorageError as error:
            media_read.close_s3_body(body)
            return self._storage_failed(error, target)
        except BaseException:
            media_read.close_s3_body(body)
            raise

    async def outcome(self, sample: asyncpg.Record, alone_until: Optional[float] = None) -> dict:
        """{'kind': ..., and 'cause', 'pixels' or 'bytes', 'reason' or 'values'} for a sample whose file is read; or,
        for one that waits for memory (10.1), {'kind': 'wait', 'needed', 'free', and 'pixels' or 'bytes'}, which is
        never counted: the unit ends before the lowest such sample (`wait_from`)."""
        outcome = await self._outcome(sample, alone_until)
        if outcome['kind'] == 'wait' and (self.wait_from is None or sample['id'] < self.wait_from):
            self.wait_from = sample['id']
        return outcome

    async def _outcome(self, sample: asyncpg.Record, alone_until: Optional[float]) -> dict:
        try:
            target = await media_read.locate(self.dataset_id, sample['filepath'], source=self.pool)
        except media_read.RemotePath:
            return _unread('remote_path')
        except (media_read.NotAllowed, media_read.UnsafePath):
            return _unread('not_allowed')
        except media_read.MalformedPath:  # no bucket or no key: no object
            return _unread('missing')
        if isinstance(target, media_read.LocalFile):
            # Opened by the computing process from its path, never held here: its length is not counted.
            if not os.path.exists(target.path):
                return _unread('missing')
            if alone_until is not None:
                return await self._alone(sample, target.path, 0, alone_until)
            return await self._pooled_local(sample, target.path)
        try:
            client = await media_read.s3_client(target, self.pool)
        except media_read.NotConfigured as error:  # its configuration went between the routing and the read
            raise StorageUnavailable(f'Storage for s3://{target.bucket} is not configured: {error}') from error
        if alone_until is not None:
            return await self._alone_object(sample, client, target, alone_until)
        return await self._pooled_object(sample, client, target)

    async def _pooled_local(self, sample: asyncpg.Record, path: str) -> dict:
        status, value = await self._pooled(sample, 'header', path)
        if status != 'ok':
            return self._failed(sample, value)
        pixels = value[0] * value[1]
        judged = self._judged(pixels, 0)
        if judged is not None:
            return judged
        need = pixels * BYTES_PER_PIXEL
        await self.budget.take(need)  # holding nothing
        try:
            return self._computed(sample, await self._pooled(sample, 'compute', path))
        finally:
            self.budget.give(need)

    async def _pooled_object(self, sample: asyncpg.Record, client: Any, target: media_read.S3Object) -> dict:
        """An S3 object (contract 10.2): its length from storage's answer, twice it judged alone (10.1) and taken from
        the budget before its body is read; one whose bytes alone are too large, or wait for memory, is not read. An
        answer without a length is read, then judged (10.13). A sample waits for room only holding nothing: one whose
        bytes are not taken at once closes the answer and opens it again after its wait, and one whose whole need does
        not fit beside the unit's others gives its bytes back, waits for its whole need, and reads the object again."""
        sample_id = sample['id']
        opened = await self._open(sample_id, client, target, first=True)
        if isinstance(opened, dict):
            return opened
        length, body = opened
        if length is not None:
            judged = self._memory(2 * length, {'bytes': length})
            if judged is not None:  # its bytes alone are too large here, or more than is free now: not read
                media_read.close_s3_body(body)
                return judged
        taken = 0
        held = None  # the body whose bytes are held, closed when they are let go
        try:
            if length is not None:
                if not self.budget.try_take(2 * length):
                    media_read.close_s3_body(body)
                    body = None
                    await self.budget.take(2 * length)  # holding nothing
                taken = 2 * length
            got = await self._body(sample_id, client, target, body)
            if isinstance(got, dict):
                return got
            source, held = got
            if length is None:  # storage gave no length: its bytes are judged with its pixels
                length = len(source)
            status, value = await self._pooled(sample, 'header', source)
            if status != 'ok':
                return self._failed(sample, value)
            pixels = value[0] * value[1]
            judged = self._judged(pixels, length)
            if judged is not None:
                return judged
            whole = pixels * BYTES_PER_PIXEL + 2 * length
            if self.budget.try_take(whole - taken):
                taken = whole
            else:  # nothing waits while it holds: give the bytes back, wait for the whole need, read it again
                media_read.close_s3_body(held)
                held, source = None, b''
                self.budget.give(taken)
                taken = 0
                await self.budget.take(whole)  # holding nothing
                taken = whole
                got = await self._body(sample_id, client, target, None)
                if isinstance(got, dict):
                    return got
                source, held = got
            return self._computed(sample, await self._pooled(sample, 'compute', source))
        finally:
            if held is not None:
                media_read.close_s3_body(held)
            if taken:
                self.budget.give(taken)

    async def _body(
        self,
        sample_id: int,
        client: Any,
        target: media_read.S3Object,
        body: Any,
    ) -> tuple[bytes, Any] | dict:
        """(the object's bytes, its body, to close when they are let go), reading `body`, or opening the object
        again first where it is None."""
        if body is None:
            opened = await self._open(sample_id, client, target, first=False)
            if isinstance(opened, dict):
                return opened
            body = opened[1]
        got = await self._read(sample_id, target, body)
        return got if isinstance(got, dict) else (got, body)

    async def _alone_object(
        self,
        sample: asyncpg.Record,
        client: Any,
        target: media_read.S3Object,
        until: float,
    ) -> dict:
        """A suspect's object (10.10): opened and read within the unit's deadline; one whose read runs out is short of
        time (nothing of it was computed) with its length, null where storage never gave it (10.13)."""
        sample_id = sample['id']
        length: Optional[int] = None
        try:
            opened = await _by(self._open(sample_id, client, target, first=True), until)
            if isinstance(opened, dict):
                return opened
            length, body = opened
            if length is not None:
                judged = self._memory(2 * length, {'bytes': length})
                if judged is not None:  # its bytes alone are too large here, or more than is free now: not read
                    media_read.close_s3_body(body)
                    return judged
            got = await _by(self._read(sample_id, target, body), until)
        except _Deadline:
            self._say_limit(sample_id, 'its file was still being read, so there is no reading of its processor time')
            return {'kind': 'short_of_time', 'bytes': length}
        if isinstance(got, dict):
            return got
        try:
            return await self._alone(sample, got, len(got) if length is None else length, until)
        finally:
            media_read.close_s3_body(body)

    def _computed(self, sample: asyncpg.Record, answer: tuple[str, Any]) -> dict:
        status, value = answer
        if status != 'ok':
            return self._failed(sample, value)
        return {'kind': 'computed', 'values': value}

    def _memory(self, need: int, size: dict) -> Optional[dict]:
        """A sample's need judged alone against the two numbers (10.1): more than the most is too large for this
        server; more than is free now waits for memory (by itself: one that fits free now alone but not beside the
        unit's others waits inside the unit for their memory instead)."""
        if need > self.most:
            return {'kind': 'too_large', **size, 'reason': 'memory'}
        if need > self.budget.total:
            return {'kind': 'wait', 'needed': need, 'free': self.budget.total, **size}
        return None

    def _judged(self, pixels: int, length: int) -> Optional[dict]:
        """From the header: too large for this server (10.1); more than Image.open would refuse (9.3), counted at
        once, never waited for, since no memory makes it computable (10.16 D); or waiting for memory."""
        # An object's bytes are held here and once more on their way to the computing process.
        need = pixels * BYTES_PER_PIXEL + 2 * length
        if need > self.most:
            return {'kind': 'too_large', 'pixels': pixels, 'reason': 'memory'}
        from PIL import Image

        if Image.MAX_IMAGE_PIXELS and pixels > 2 * Image.MAX_IMAGE_PIXELS:
            return _unread('size_guard')
        return self._memory(need, {'pixels': pixels})

    async def _alone(self, sample: asyncpg.Record, source: str | bytes, length: int, until: float) -> dict:
        """A suspect (10.7): its header, then its computing, each in a process of its own. One that fails alone is
        counted: a MemoryError or a kill this runner did not send is too large (memory); outlasting the unit's
        deadline is too large (time) where its computing used the time, judged against the whole of it whatever a slow
        read had left, and short of time where it did not; any other ending could not be decoded. Its size is the
        picture's pixels, or the file's length where the header was what failed."""
        size: dict[str, int] = {'bytes': length or _length(source)}
        for step in ('header', 'compute'):
            fault = _fault(sample['filepath']) if step == 'compute' else None
            status, value = await _alone(step, source, fault, until - time.monotonic())
            if status == 'error':
                return self._failed(sample, value)
            if status == 'memory' or (status == 'ended' and value == 'kill'):
                return {'kind': 'too_large', **size, 'reason': 'memory'}
            if status == 'limit':
                no_reading = 'there is no reading of the processor time it used'
                self._say_limit(
                    sample['id'],
                    no_reading if value is None else f'it had used {value:.2f} s of processor time',
                )
                if image_metrics_compute.used_its_time(value, unit_deadline()):
                    return {'kind': 'too_large', **size, 'reason': 'time'}
                return {'kind': 'short_of_time', **size}
            if status == 'ended':
                return _unread('undecodable')
            if step == 'header':
                width, height = value
                size = {'pixels': width * height}
                judged = self._judged(size['pixels'], length)
                if judged is not None:
                    return judged
        return {'kind': 'computed', 'values': value}

    def _say_limit(self, sample_id: int, said: str) -> None:
        """The only record of what an image that reached its limit had used."""
        logger.warning(
            'Image metrics of dataset %s: sample %s reached its limit of %g s: %s',
            self.dataset_id,
            sample_id,
            unit_deadline(),
            said,
        )

    @staticmethod
    def _failed(sample: asyncpg.Record, why: str) -> dict:
        if why == image_metrics_compute.UNIDENTIFIED:
            # A sample whose kind is unknown is an image only if Pillow knows it as one; an image's or an object's
            # file that it doesn't know could not be decoded.
            return {'kind': 'not_an_image'} if sample['media_type'] == 'unknown' else _unread('undecodable')
        return _unread(why if why in CAUSES else 'undecodable')


def _length(source: str | bytes) -> int:
    if isinstance(source, bytes):
        return len(source)
    try:
        return os.path.getsize(source)
    except OSError:
        return 0


def _unread(cause: str) -> dict:
    return {'kind': 'could_not_be_read', 'cause': cause}


def _held(kinds: list[Optional[str]]) -> tuple[list[str], list[str]]:
    """(missing keys, keys holding something else) of a sample, from the jsonb types of its eight keys."""
    missing = [name for name, kind in zip(EIGHT, kinds) if kind in (None, 'null')]
    other = [name for name, kind in zip(EIGHT, kinds) if kind not in (None, 'null', 'number')]
    return missing, other


_KINDS_SQL = (
    'ARRAY(SELECT jsonb_typeof(metadata -> name) FROM unnest($2::text[]) WITH ORDINALITY AS keys(name, place) '
    'ORDER BY place) AS kinds'
)


def _progress_message(examined: int, total: int) -> str:
    return f'Image metrics: {examined:,} of {total:,} samples examined'


def _waiting_message(checkpoint: dict, total: int) -> str:
    """While a sample waits for memory (10.1, U2; 10.17 B): the sample by its id, never its path, what it needs and
    what was free when it began to wait (not written at each look), in whole MiB (what it needs rounded up and what
    was free rounded down, so the two never read alike). Only this message has the words "waiting for memory"."""
    waiting = checkpoint['waiting']
    needed = -(-waiting['needed'] // 2**20)
    free = waiting['free'] // 2**20
    return (
        f"{_progress_message(checkpoint['examined'], total)}; waiting for memory for sample {waiting['id']}: it needs "
        f'{needed} MiB; {free} MiB were free when it began to wait'
    )


def _clock(waiting: dict, fit: bool) -> None:
    """A waiting sample's clock at a look (10.1): held while a map fit runs here, and started again, its whole wait,
    at the first look that sees none after one that saw one."""
    if fit:
        waiting['fit'] = True
    elif waiting['fit']:
        waiting['fit'], waiting['since'] = False, time.time()


async def _begin_wait(pool: Any, checkpoint: dict, sample_id: int, wait: dict) -> None:
    """The sample a unit ended before, waiting for memory, put in the checkpoint (10.1): what it needs, what was free
    when it began to wait, and its clock, kept there and not in the runner (`since`: when its wait began, a time of
    day; `fit`: a map fit seen running here at the last look). A sample that was waiting already keeps its clock and
    what was free when it began."""
    fit = await fit_running(pool)
    previous = checkpoint.get('waiting')
    waiting = {'id': sample_id, **{key: wait[key] for key in ('needed', 'free', 'pixels', 'bytes') if key in wait}}
    if previous is not None and previous['id'] == sample_id:
        waiting.update(since=previous['since'], fit=previous['fit'], free=previous['free'])
        _clock(waiting, fit)
    else:
        waiting.update(since=time.time(), fit=fit)
    checkpoint['waiting'] = waiting


async def _memory_look(
    pool: Any,
    job: dict,
    checkpoint: dict,
) -> tuple[Optional[StepResult], dict[int, dict], Optional[int]]:
    """A look, before the unit, at the memory the waiting sample needs (10.1), with free now read again. It fits: the
    unit takes it first, judged against this reading (the third value). Its wait ran out with no map fit running
    here: the unit counts it short of memory (the second value) and goes on. Otherwise it still waits and the run
    gives its slot up (QueueContended), the queue's waiting deciding when it looks again; where a map fit started or
    ended since the last look, the clock is saved first (the first value, a step that writes only the checkpoint)."""
    waiting = checkpoint['waiting']
    free = max(0, memory_free())
    if waiting['needed'] <= free:
        return None, {}, free
    clock = (waiting['since'], waiting['fit'])
    _clock(waiting, await fit_running(pool))
    if not waiting['fit'] and time.time() - waiting['since'] >= MEMORY_WAIT_SECONDS:
        size = {key: waiting[key] for key in ('pixels', 'bytes') if key in waiting}
        return (
            None,
            {waiting['id']: {'kind': 'short_of_memory', 'needed': waiting['needed'], 'free': free, **size}},
            None,
        )
    total = max(job['args']['total'], checkpoint['examined'])
    if (waiting['since'], waiting['fit']) != clock:
        saved = StepResult(
            checkpoint=checkpoint,
            done=checkpoint['examined'],
            total=total,
            message=_waiting_message(checkpoint, total),
        )
        return saved, {}, None
    raise job_queue.QueueContended(_waiting_message(checkpoint, total))


def _empty_checkpoint() -> dict:
    return {
        'cursor': 0,
        'examined': 0,
        'vanished': 0,
        'wrote': False,
        'counts': dict.fromkeys(KINDS[1:], 0),
        'causes': dict.fromkeys(CAUSES, 0),
        'named': {kind: [] for kind in _NAMED_KINDS},
    }


def _checkpoint(job: dict) -> dict:
    """The run's checkpoint, a copy to go on from. One that an earlier version of this code made has no count and no
    list of a kind added since (`short_of_time`): it gets them, empty."""
    empty = _empty_checkpoint()
    checkpoint = copy.deepcopy(job['checkpoint']) or empty
    for part in ('counts', 'named'):
        checkpoint[part] = {**empty[part], **checkpoint[part]}
    return checkpoint


def _count(checkpoint: dict, sample: asyncpg.Record, outcome: dict, other: list[str]) -> None:
    """One sample's kind in the checkpoint, and its entry in `named` while that kind has fewer than NAMED (the units
    go in id order, so these are the lowest ids)."""
    kind = outcome['kind']
    checkpoint['counts'][kind] += 1
    if kind == 'could_not_be_read':
        checkpoint['causes'][outcome['cause']] += 1
    named = checkpoint['named'].get(kind)
    if named is not None and len(named) < NAMED:
        entry: dict[str, Any] = {'id': sample['id'], 'filepath': sample['filepath']}
        if other:
            entry['keys'] = other
        if kind == 'too_large':
            # The picture's pixels, or the file's length where its header was what failed (10.7), null where storage
            # never gave it (10.13); and why (10.6).
            entry.update({key: outcome[key] for key in ('pixels', 'bytes') if key in outcome})
            entry['reason'] = outcome['reason']
        if kind == 'short_of_memory':
            # What it needed by itself and what was free at the look its wait ran out, with its pixels, or the
            # object's length where it waited for its bytes (10.6).
            entry.update({key: outcome[key] for key in ('needed', 'free', 'pixels', 'bytes') if key in outcome})
        if kind == 'short_of_time':
            # The picture's pixels, or the file's length where its header or its read was what ran out, null where
            # storage never gave it.
            entry.update({key: outcome[key] for key in ('pixels', 'bytes') if key in outcome})
        if kind == 'could_not_be_read':
            entry['cause'] = outcome['cause']
        named.append(entry)


def _result(job: dict, checkpoint: dict, ranges: str) -> dict:
    counts = checkpoint['counts']
    total = max(job['args']['total'], checkpoint['examined'])
    found = checkpoint['examined'] - checkpoint['vanished']
    # How many answers of compute workers were refused, and the last reason (rule 7.3): only when one was.
    refused = {'answers_refused': dict(checkpoint['answers_refused'])} if 'answers_refused' in checkpoint else {}
    return {
        'computed': counts['computed'],
        'had_numbers': counts['had_numbers'],
        'holds_something_else': counts['holds_something_else'],
        'not_an_image': counts['not_an_image'],
        'too_large': counts['too_large'],
        'short_of_memory': counts['short_of_memory'],
        'short_of_time': counts['short_of_time'],
        'could_not_be_read': dict(checkpoint['causes']),
        'gone': max(0, total - found),
        'video_or_audio': job['args']['video_or_audio'],
        'named': checkpoint['named'],
        'ranges': ranges,
        **refused,
    }


def _ended(job: dict, checkpoint: dict, ranges: str) -> StepResult:
    result = _result(job, checkpoint, ranges)
    kinds = ('holds_something_else', 'not_an_image', 'too_large', 'short_of_memory', 'short_of_time')
    left = sum(result[kind] for kind in kinds) + sum(result['could_not_be_read'].values())
    total = max(job['args']['total'], checkpoint['examined'])
    return StepResult(
        checkpoint=checkpoint,
        finished=True,
        done=total,
        total=total,
        result=result,
        message=f"Image metrics: {result['computed']:,} computed, {left:,} left alone",
    )


async def _statistics_step(pool: Any, job: dict, checkpoint: dict) -> StepResult:
    """The last step: wait for the statistics pass that covers the run's last write, at most until the deadline
    stored with the request for it (rule 2.11); then end all the same, the ranges coming with the next pass. It gives
    its slot up between looks (QueueContended), so a statistics job of the same runner gets one."""
    waiting = checkpoint['statistics']
    started = time.monotonic()
    while True:
        state = await pool.fetchval('SELECT state FROM jobs WHERE id = $1', uuid.UUID(waiting['job']))
        if state == 'succeeded':
            return _ended(job, checkpoint, 'ready')
        left = waiting['until'] - time.time()
        if state not in ('queued', 'running') or left <= 0:  # failed, cancelled, pruned, or too long
            return _ended(job, checkpoint, 'next_pass')
        if time.monotonic() - started >= _STATISTICS_POLL_SECONDS:
            raise job_queue.QueueContended('Waiting for a statistics pass over the new numbers')
        await asyncio.sleep(min(0.25, left))


def _suspects(job: dict, checkpoint: dict) -> list[int]:
    """The samples a unit computes first, each alone (10.7): those the last try named when its computing was lost or
    it reached its deadline (the queue keeps a failed try's error until the next publication), and those a unit of
    suspects left for the next one; not one examined already."""
    error = job.get('error') if isinstance(job.get('error'), dict) else {}
    named = {*checkpoint.get('suspects', []), *(error or {}).get('suspects', [])}
    ahead = set(checkpoint.get('ahead', []))
    return sorted(i for i in named if isinstance(i, int) and i > checkpoint['cursor'] and i not in ahead)


def _carrying(error: BaseException, suspects: list[int]) -> None:
    """Name the suspects with an error that fails a unit of suspects, so the queue keeps them with it (10.7)."""
    try:
        error.job_error = {**getattr(error, 'job_error', {}), 'suspects': suspects}  # type: ignore[attr-defined]
    except AttributeError:
        pass


def _step_result(
    job: dict,
    checkpoint: dict,
    examined: list,
    outcomes: dict,
    recompute: bool,
    suspects: Optional[list[int]] = None,
    waits: bool = False,
) -> StepResult:
    """A unit's step: its write published with its checkpoint. Where the unit ended before a sample that waits for
    memory (`waits`), the message says so, and with nothing examined there is nothing to write."""
    total = max(job['args']['total'], checkpoint['examined'])
    message = _waiting_message(checkpoint, total) if waits else None

    async def publish(connection: asyncpg.Connection) -> None:
        try:
            await _publish(connection, job, checkpoint, examined, outcomes, recompute)
        except Exception as error:
            if suspects:
                _carrying(error, suspects)
            raise

    return StepResult(
        checkpoint=checkpoint,
        done=checkpoint['examined'],
        total=total,
        message=message or _progress_message(checkpoint['examined'], total),
        publish=publish if examined or message is None else None,
    )


async def _settle(unit: _Unit, reads: dict[int, asyncio.Task], deadline: float) -> None:
    """Wait for a unit's reads within its deadline (else _Deadline). Once a sample waits for memory (10.1), the reads
    after it are given up, and only those before it are waited for."""
    given_up: set[int] = set()
    while True:
        before = unit.wait_from
        for sample_id, task in reads.items():
            if before is not None and sample_id > before and sample_id not in given_up:
                given_up.add(sample_id)
                task.cancel()
        live = [task for i, task in reads.items() if not task.done() and (before is None or i < before)]
        if not live:
            return
        done, _ = await asyncio.wait(
            live,
            timeout=max(0.0, deadline - time.monotonic()),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            raise _Deadline()


def _refused_alike(unit: _Unit) -> None:
    refusals = [code for code in unit.storage_reads if code is not None]
    if len(unit.storage_reads) > 1 and len(refusals) == len(unit.storage_reads) and len(set(refusals)) == 1:
        raise StorageUnavailable(
            f'Storage refused every read of this unit the same way ({refusals[0]}): its credentials or policy, '
            'not one object',
        )


async def _suspects_unit(
    pool: Any,
    job: dict,
    checkpoint: dict,
    suspects: list[int],
    recompute: bool,
    started: float,
    deadline: float,
    decided: dict[int, dict],
    free: Optional[int],
) -> StepResult:
    """A unit of suspects (10.7): each computed alone, in id order, its steps each in a process of its own, until
    UNIT_SECONDS have gone; then their numbers written and each counted, the cursor where it was. The ones it counted
    are kept as examined ahead of the cursor (`ahead`), and the units after it pass over them; the ones it did not
    reach stay named for the next unit (`suspects`). Only a suspect computed first in its unit, which had the whole
    unit's time, is judged out of time; a later one that runs out is named again for the next unit. A suspect that
    waits for memory (10.1) ends the unit there, and it and the ones after it stay named; one whose wait ran out
    (`decided`) is counted short of memory."""
    dataset_id = job['dataset_id']
    rows = await pool.fetch(
        f"""SELECT id, filepath, media_type, {_KINDS_SQL} FROM samples
            WHERE dataset_id = $1 AND id = ANY($3::int[]) AND id <= $4 AND media_type = ANY($5::text[])
            ORDER BY id""",
        dataset_id,
        list(EIGHT),
        suspects,
        job['barrier']['max_id'],
        list(RUN_KINDS),
        timeout=POLICY.max_unit_seconds,
    )
    unit = _Unit(pool, dataset_id, free)
    examined: list[asyncpg.Record] = []
    outcomes: dict[int, dict] = {}
    left: list[int] = []
    computed_alone = False
    wait: Optional[dict] = None
    try:
        for sample in rows:
            if left or (examined and time.monotonic() - started >= UNIT_SECONDS):
                left.append(sample['id'])
                continue
            missing, other = _held(sample['kinds'])
            if not recompute and not missing:  # filled in meanwhile: nothing to write, not read
                outcome = {'kind': 'holds_something_else' if other else 'had_numbers'}
            elif sample['id'] in decided:
                outcome = decided[sample['id']]
            else:
                outcome = await unit.outcome(sample, alone_until=deadline)
                if outcome['kind'] == 'wait':
                    wait = outcome
                    left.append(sample['id'])
                    continue
                if (outcome['kind'] == 'short_of_time' or outcome.get('reason') == 'time') and computed_alone:
                    left.append(sample['id'])  # it had less than the whole unit: named again
                    continue
                computed_alone = True
            examined.append(sample)
            outcomes[sample['id']] = outcome
        _refused_alike(unit)
    except Exception as error:
        _carrying(error, suspects)  # tried again as the queue retries: the suspects stay named
        raise
    if left:
        checkpoint['suspects'] = left
    else:
        checkpoint.pop('suspects', None)
    checkpoint['ahead'] = sorted({*checkpoint.get('ahead', []), *(sample['id'] for sample in examined)})
    checkpoint['examined'] += len(examined)
    if checkpoint.get('waiting', {}).get('id') in outcomes:  # the sample that waited is counted
        del checkpoint['waiting']
    if wait is not None:
        await _begin_wait(pool, checkpoint, left[0], wait)
    return _step_result(job, checkpoint, examined, outcomes, recompute, suspects, waits=wait is not None)


# --- A compute worker's units (contract g14b) -----------------------------------------------------------------------
#
# Where the run would start a unit of its own (no statistics wait, no suspects owed), a free compute worker that may
# take the run (compute_launcher.free_workers, for this kind), and no offer ended without an accepted answer in the
# last OFFER_PAUSE_SECONDS: the step scans up to UNIT_SAMPLES candidates from the cursor, decides those it decides
# without reading, writes the unit's file (UNIT_FILE in the job's work folder) and is published placed for compute,
# released, the offer named in the checkpoint (`offer`: its number, the job's attempt, how many samples to read). The
# claim of a worker is the offer's only while no other claim came since (runs_remotely). A worker's answer (ANSWER_FILE)
# is checked when it completes (finish_answer): accepted, the job goes back to the server, whose step writes it through
# the one write (_publish), the cursor moved to the answer's `through`; refused, the job goes back to the server
# (AnswerRefused, rule 4.2). Any other way the offer ends leaves the offer unanswered in the checkpoint; the server's
# next step records when it ended (`offer_ended_at`, the database's clock: _offer_ended, the one writer of it) and the
# step after computes a unit of its own. The files go after the publication that moved the cursor committed: at the
# start of the next step without an offer.

UNIT_FILE = 'unit.json'
ANSWER_FILE = 'answer.json'
REMOTE_INPUTS = (UNIT_FILE,)
REMOTE_OUTPUTS = (ANSWER_FILE,)
OFFERED_MESSAGE = 'Offered to a compute worker'
WORKER_MESSAGE = 'A compute worker is computing'
# The answer's bound (rule 6.3): a sample's entry is at most about 360 bytes as JSON (measured: eight numbers of up to
# 24 characters each with their names, and a ten-digit id); with room for its layout.
ANSWER_BYTES_PER_SAMPLE = 512
ANSWER_BYTES = 4096
_ENTRIES = ('computed', 'too_large', 'short_of_memory', 'not_read')
_NOT_READ = ('missing', 'refused', 'size_guard', 'undecodable', 'unidentified')


class AnswerRefused(ValueError):
    """A compute worker's answer that is not written (rules 7.1, 7.3): `reason` says why, and `checkpoint` is the job's
    with the refusal counted, to publish as the job goes back to the server."""

    def __init__(self, reason: str, checkpoint: dict):
        super().__init__(reason)
        self.reason, self.checkpoint = reason, checkpoint


class _Refusal(Exception):
    """Why an answer, or the unit it answers, can't be written."""


def _work(job_id: Any) -> Path:
    return LocalArtifactStore().work_dir(job_id)


def runs_remotely(job: dict) -> bool:
    """Whether a compute worker's claim of the job takes its offer (rule 3.1): the checkpoint names an offered,
    unanswered unit and no claim took the job between the offer and this one (the offer records the job's attempt,
    and each claim raises it by one). Otherwise the claim gives the job straight back to the server."""
    offer = (job.get('checkpoint') or {}).get('offer')
    return isinstance(offer, dict) and 'answer' not in offer and job['attempt'] == offer['attempt'] + 1


def answer_limit(job: dict, name: str) -> int:
    """The most bytes the offered unit's answer may have (rule 6.3)."""
    offer = (job.get('checkpoint') or {}).get('offer') or {}
    return ANSWER_BYTES + ANSWER_BYTES_PER_SAMPLE * int(offer.get('samples', 0))


def _unit(folder: Path, offer: Any) -> dict:
    """The offered unit's file, when it is the offer's (its number) and readable."""
    try:
        unit = json.loads((folder / UNIT_FILE).read_bytes())
    except (OSError, ValueError):
        raise _Refusal("the unit's file is gone") from None
    if not isinstance(offer, dict) or not isinstance(unit, dict) or unit.get('unit') != offer.get('unit'):
        raise _Refusal("the unit's file is not the offered unit's")
    return unit


# The ids a unit asks to read, by (job, unit, the file's change time): the links and reads routes ask at every call.
_READS: dict[tuple, frozenset[int]] = {}


def unit_reads(job: dict) -> frozenset[int]:
    """The samples the offered unit asks to read (rules 8.2, 9.1), from its file; none when it is gone."""
    offer = (job.get('checkpoint') or {}).get('offer')
    folder = _work(job['id'])
    try:
        key = (str(job['id']), (offer or {}).get('unit'), (folder / UNIT_FILE).stat().st_mtime_ns)
    except OSError:
        return frozenset()
    if key not in _READS:
        try:
            ids = frozenset(_unit(folder, offer)['ids'])
        except _Refusal:
            return frozenset()
        while len(_READS) >= 32:
            _READS.pop(next(iter(_READS)))
        _READS[key] = ids
    return _READS[key]


def _whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _size(sample_id: int, body: dict) -> dict:
    """An entry's pixels, or its bytes where it gives no pixels, as the server's own outcome carries them."""
    if not all(body[key] is None or _whole(body[key]) for key in ('pixels', 'bytes')):
        raise _Refusal(f'sample {sample_id}: pixels and bytes are whole numbers or null')
    return {'pixels': body['pixels']} if body['pixels'] is not None else {'bytes': body['bytes']}


def _entry(sample_id: int, entry: Any) -> tuple[dict, Optional[str]]:
    """One answer entry (16.2) as the server's own outcome, with storage's code where it was refused; an entry not
    identified as an image stays {'kind': 'unidentified'} until the sample's media type decides it (rule 6.2)."""
    if not isinstance(entry, dict) or len(entry) != 1 or next(iter(entry)) not in _ENTRIES:
        raise _Refusal(f'sample {sample_id}: an entry is one of {", ".join(_ENTRIES)}')
    ((kind, body),) = entry.items()
    keys = {
        'computed': set(EIGHT),
        'too_large': {'reason', 'pixels', 'bytes'},
        'short_of_memory': {'needed', 'free', 'pixels', 'bytes'},
        'not_read': {'cause', 'code'},
    }[kind]
    if not isinstance(body, dict) or set(body) != keys:
        raise _Refusal(f"sample {sample_id}: {kind} has exactly the keys {', '.join(sorted(keys))}")
    if kind == 'computed':
        values = {}
        for name in EIGHT:
            value = body[name]
            try:
                number = float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else math.nan
            except OverflowError:
                number = math.nan
            if not math.isfinite(number):
                raise _Refusal(f'sample {sample_id}: {name} is not a finite number')
            values[name] = number
        return {'kind': 'computed', 'values': values}, None
    if kind == 'too_large':
        if body['reason'] not in ('memory', 'time'):
            raise _Refusal(f'sample {sample_id}: too_large has the reason memory or time')
        return {'kind': 'too_large', **_size(sample_id, body), 'reason': body['reason']}, None
    if kind == 'short_of_memory':
        if not (_whole(body['needed']) and _whole(body['free'])):
            raise _Refusal(f'sample {sample_id}: short_of_memory has whole numbers needed and free')
        return {
            'kind': 'short_of_memory',
            'needed': body['needed'],
            'free': body['free'],
            **_size(sample_id, body),
        }, None
    cause, code = body['cause'], body['code']
    if cause not in _NOT_READ or not (code is None or (cause == 'refused' and isinstance(code, str))):
        raise _Refusal(f"sample {sample_id}: not_read has a cause of {', '.join(_NOT_READ)}, a code only when refused")
    if cause == 'unidentified':
        return {'kind': 'unidentified'}, None
    return _unread(cause), code if cause == 'refused' else None


def _named(ids: list) -> str:
    return ', '.join(str(i) for i in ids[:5]) + (', ...' if len(ids) > 5 else '')


def _checked(unit: dict, data: bytes) -> tuple[int, dict[int, dict]]:
    """(through, each sample's outcome) of an answer to `unit` (rule 7.1), or _Refusal: `through` one of the unit's
    ids, an entry for exactly each of the unit's ids up to it, each of 16.2's shapes; and not every read refused the
    same way (rule 7.3: more than one read, each refused, one code)."""
    try:
        answer = json.loads(data)
    except (ValueError, RecursionError):
        raise _Refusal('the answer is not JSON') from None
    if not isinstance(answer, dict) or set(answer) != {'through', 'samples'} or not isinstance(answer['samples'], dict):
        raise _Refusal('the answer is {"through": <id>, "samples": {"<id>": <entry>, ...}}')
    through, samples = answer['through'], answer['samples']
    if not isinstance(through, int) or isinstance(through, bool) or through not in set(unit['ids']):
        raise _Refusal(f"through ({str(through)[:30]}) is not one of the unit's ids")
    expected = [i for i in unit['ids'] if i <= through]
    named = {str(i) for i in expected}
    extra, missing = sorted(set(samples) - named), [i for i in expected if str(i) not in samples]
    if extra:
        raise _Refusal(f"the answer has samples that are not the unit's up to through: {_named(extra)[:200]}")
    if missing:
        raise _Refusal(f'the answer lacks samples of the unit up to through: {_named(missing)}')
    outcomes, codes = {}, []
    for sample_id in expected:
        outcomes[sample_id], code = _entry(sample_id, samples[str(sample_id)])
        codes.append(code)
    if len(codes) > 1 and None not in codes and len(set(codes)) == 1:
        raise _Refusal(
            f'every read of the answer was refused the same way ({str(codes[0])[:100]}): links or keys refused, which '
            "says nothing of the server's own reads",
        )
    return through, outcomes


def _answer(path: Path, limit: int) -> bytes:
    try:
        size = path.stat().st_size
    except OSError:
        raise _Refusal('no answer was uploaded') from None
    if size > limit:
        raise _Refusal(f'the answer has {size} bytes, over its bound of {limit}')
    return path.read_bytes()


def finish_answer(job: dict, staged: Path, result: Any) -> dict:
    """A compute worker's `complete` (routers/workers.py, RemoteKind.finish), in a thread: the answer staged in
    `staged` checked against the unit's file before anything is written (rule 7.1). Accepted: the checkpoint that names
    it, for the server's step to write. Otherwise AnswerRefused, with the refusal counted in the checkpoint (rule 4.2):
    the offer stays unanswered, so the server computes the unit itself."""
    checkpoint = copy.deepcopy(job['checkpoint'] or {})
    offer = checkpoint.get('offer')
    try:
        if not isinstance(offer, dict) or 'answer' in offer:
            raise _Refusal('this job has no unit waiting for an answer')
        _checked(_unit(staged.parent, offer), _answer(staged / ANSWER_FILE, answer_limit(job, ANSWER_FILE)))
    except _Refusal as refusal:
        reason = str(refusal)
        count = int((checkpoint.get('answers_refused') or {}).get('count', 0)) + 1
        raise AnswerRefused(reason, {**checkpoint, 'answers_refused': {'count': count, 'last_reason': reason}})
    offer['answer'] = staged.name
    return checkpoint


def _write_unit(job_id: Any, unit: dict) -> None:
    folder = _work(job_id)
    folder.mkdir(parents=True, exist_ok=True)
    written = folder / f'.{UNIT_FILE}.{uuid.uuid4().hex}'
    written.write_text(json.dumps(unit))
    os.replace(written, folder / UNIT_FILE)


async def _now(pool: Any) -> float:
    return float(await pool.fetchval('SELECT extract(epoch FROM clock_timestamp())::float8'))


async def _offer(pool: Any, job: dict, checkpoint: dict, recompute: bool) -> Optional[StepResult]:
    """The unit offered to a compute worker (rules 1.1 to 2.3), or None where the server computes it as today: no free
    worker that may take the run, an offer that ended without an accepted answer in the last OFFER_PAUSE_SECONDS, or
    nothing to read. A sample waiting for memory (10.1) is where it starts: the offer drops the server's wait."""
    from . import compute_launcher

    ended = checkpoint.get('offer_ended_at')
    if ended is not None and await _now(pool) - ended < OFFER_PAUSE_SECONDS:
        return None
    if not await compute_launcher.free_workers(pool, [job], (KIND,)):
        return None
    dataset_id = job['dataset_id']
    rules = media_read.once_a_bucket()  # one read of the storage configurations a bucket in an offer
    ahead = set(checkpoint.get('ahead', []))
    scanned = checkpoint['cursor']
    candidates: list[int] = []
    decided: dict[str, dict] = {}
    reads: list[int] = []
    while len(candidates) < UNIT_SAMPLES:
        limit = min(_WINDOW, UNIT_SAMPLES - len(candidates))
        rows = await pool.fetch(
            f"""SELECT id, filepath, media_type, {_KINDS_SQL} FROM samples
                WHERE dataset_id = $1 AND id > $3 AND id <= $4 AND media_type = ANY($5::text[])
                ORDER BY id LIMIT $6""",
            dataset_id,
            list(EIGHT),
            scanned,
            job['barrier']['max_id'],
            list(RUN_KINDS),
            limit,
            timeout=POLICY.max_unit_seconds,
        )
        for sample in rows:
            scanned = sample['id']
            if sample['id'] in ahead:
                continue
            candidates.append(sample['id'])
            missing, other = _held(sample['kinds'])
            if not recompute and not missing:  # nothing to write: not read
                decided[str(sample['id'])] = {'kind': 'holds_something_else' if other else 'had_numbers'}
                continue
            try:
                await media_read.locate(dataset_id, sample['filepath'], source=pool, rules=rules)
            except media_read.RemotePath:
                decided[str(sample['id'])] = _unread('remote_path')
            except (media_read.NotAllowed, media_read.UnsafePath):
                decided[str(sample['id'])] = _unread('not_allowed')
            except media_read.MalformedPath:  # no bucket or no key: no object
                decided[str(sample['id'])] = _unread('missing')
            else:
                reads.append(sample['id'])
        if len(rows) < limit:
            break
    if not reads:  # every candidate decided without reading: the server's unit publishes them as today
        return None
    number = checkpoint.get('offers', 0) + 1
    unit = {
        'unit': number,
        'ids': reads,
        'seconds': WORKER_UNIT_SECONDS,
        'image_seconds': unit_deadline(),
        'memory_wait_seconds': MEMORY_WAIT_SECONDS,
        'server_reads': SERVER_READS,
        # The server's own, which a worker ignores: the candidates in order, and what the offer decided without reading.
        'candidates': candidates,
        'decided': decided,
    }
    await asyncio.to_thread(_write_unit, job['id'], unit)
    checkpoint.pop('waiting', None)
    checkpoint['offers'] = number
    checkpoint['offer'] = {'unit': number, 'attempt': job['attempt'], 'samples': len(reads)}
    total = max(job['args']['total'], checkpoint['examined'])
    return StepResult(
        checkpoint=checkpoint,
        done=checkpoint['examined'],
        total=total,
        message=OFFERED_MESSAGE,
        placement='compute',
    )


async def _answered(pool: Any, job: dict, checkpoint: dict, recompute: bool) -> Optional[StepResult]:
    """An accepted answer written (rule 7.4): the unit's samples up to `through` read again and written through the one
    write, with the outcomes the offer decided before `through`; the cursor moves to `through`. None where the files are
    gone (7.8): the unit is then the server's."""
    offer = checkpoint['offer']
    folder = _work(job['id'])
    try:
        unit = await asyncio.to_thread(_unit, folder, offer)
        data = await asyncio.to_thread(_answer, folder / offer['answer'] / ANSWER_FILE, answer_limit(job, ANSWER_FILE))
        through, answered = _checked(unit, data)
    except _Refusal:
        return None
    candidates = [i for i in unit['candidates'] if i <= through]
    rows = await pool.fetch(
        f'SELECT id, filepath, media_type, {_KINDS_SQL} FROM samples WHERE dataset_id = $1 AND id = ANY($3::int[])',
        job['dataset_id'],
        list(EIGHT),
        candidates,
        timeout=POLICY.max_unit_seconds,
    )
    found = {row['id']: row for row in rows}
    examined: list[Any] = []
    outcomes: dict[int, dict] = {}
    for sample_id in candidates:
        # One deleted since the offer is examined and found gone at writing, as a server unit's is.
        sample = found.get(sample_id) or {'id': sample_id, 'filepath': None, 'media_type': None, 'kinds': []}
        outcome = answered.get(sample_id) or unit['decided'][str(sample_id)]
        if outcome['kind'] == 'unidentified':  # rule 6.2, as the server's own unit decides it
            outcome = {'kind': 'not_an_image'} if sample['media_type'] == 'unknown' else _unread('undecodable')
        examined.append(sample)
        outcomes[sample_id] = outcome
    del checkpoint['offer']
    checkpoint['cursor'] = through
    if 'ahead' in checkpoint:
        checkpoint['ahead'] = [i for i in checkpoint['ahead'] if i > through]
        if not checkpoint['ahead']:
            del checkpoint['ahead']
    checkpoint['examined'] += len(examined)
    return _step_result(job, checkpoint, examined, outcomes, recompute)


async def _offer_ended(pool: Any, job: dict, checkpoint: dict) -> StepResult:
    """An offer that ended without an accepted answer (rules 4.2 to 4.6), or whose files are gone (7.8), found by the
    server's step: its end recorded first, from the database's clock, in a step that writes only the checkpoint
    (17.13: the one writer of the pause's start). The next step computes the server's own unit from the cursor, and no
    unit is offered for OFFER_PAUSE_SECONDS from that end (4.9); whatever that unit does cannot undo the record."""
    del checkpoint['offer']
    checkpoint['offer_ended_at'] = await _now(pool)
    total = max(job['args']['total'], checkpoint['examined'])
    return StepResult(
        checkpoint=checkpoint,
        done=checkpoint['examined'],
        total=total,
        message=_progress_message(checkpoint['examined'], total),
    )


def _remove_unit_files(job_id: Any) -> None:
    """A unit's files, once the publication that wrote it (or the server's unit in its place) committed (rule 7.8)."""
    LocalArtifactStore().remove_work(job_id)


def handler(pool: Any):
    async def step(job: dict) -> StepResult:
        dataset_id, args = job['dataset_id'], job['args']
        checkpoint = _checkpoint(job)
        if 'statistics' in checkpoint:
            return await _statistics_step(pool, job, checkpoint)
        recompute = bool(args.get('recompute'))
        offer = checkpoint.get('offer')
        if offer is not None:
            if 'answer' in offer:
                written = await _answered(pool, job, checkpoint, recompute)
                if written is not None:
                    return written
            return await _offer_ended(pool, job, checkpoint)
        if _work(job['id']).is_dir():
            await asyncio.to_thread(_remove_unit_files, job['id'])
        suspects = _suspects(job, checkpoint)
        if not suspects:
            offered = await _offer(pool, job, checkpoint, recompute)
            if offered is not None:
                return offered
        decided: dict[int, dict] = {}  # by sample id: one whose wait for memory ran out (10.1)
        free: Optional[int] = None
        if 'waiting' in checkpoint:
            try:
                saved, decided, free = await _memory_look(pool, job, checkpoint)
            except job_queue.QueueContended as error:
                if suspects:  # the queue records the deferral's error over the failed try's: they go with it
                    _carrying(error, suspects)
                raise
            if saved is not None:
                if suspects:  # a publication clears the failed try's error: they go in the checkpoint
                    checkpoint['suspects'] = suspects
                return saved
        started = time.monotonic()
        deadline = started + unit_deadline()
        if suspects:
            return await _suspects_unit(pool, job, checkpoint, suspects, recompute, started, deadline, decided, free)
        unit = _Unit(pool, dataset_id, free)
        examined: list[asyncpg.Record] = []
        outcomes: dict[int, dict] = {}  # by sample id: the samples not read, decided from their keys
        reads: dict[int, asyncio.Task] = {}  # and the samples whose file is read
        ahead = set(checkpoint.get('ahead', []))  # examined and counted by a unit of suspects
        scanned = checkpoint['cursor']
        # Files read ahead of the computing, one or two a process: an S3 object's bytes are held until it is computed.
        reading = asyncio.Semaphore(_cpus() + 2)

        def more() -> bool:
            return (
                unit.lost is None
                and unit.wait_from is None
                and len(examined) < UNIT_SAMPLES
                and (not examined or time.monotonic() - started < UNIT_SECONDS)
            )

        try:
            try:
                while more():
                    limit = min(_WINDOW, UNIT_SAMPLES - len(examined))
                    rows = await pool.fetch(
                        f"""SELECT id, filepath, media_type, {_KINDS_SQL} FROM samples
                            WHERE dataset_id = $1 AND id > $3 AND id <= $4 AND media_type = ANY($5::text[])
                            ORDER BY id LIMIT $6""",
                        dataset_id,
                        list(EIGHT),
                        scanned,
                        job['barrier']['max_id'],
                        list(RUN_KINDS),
                        limit,
                        timeout=POLICY.max_unit_seconds,
                    )
                    for sample in rows:
                        if not more():
                            break
                        scanned = sample['id']
                        if sample['id'] in ahead:
                            continue
                        examined.append(sample)
                        missing, other = _held(sample['kinds'])
                        if not recompute and not missing:  # nothing to write: not read
                            outcomes[sample['id']] = {'kind': 'holds_something_else' if other else 'had_numbers'}
                            continue
                        if sample['id'] in decided:  # its wait for memory ran out: not read
                            outcomes[sample['id']] = decided[sample['id']]
                            continue
                        await _by(reading.acquire(), deadline)
                        reads[sample['id']] = task = asyncio.create_task(unit.outcome(sample))
                        task.add_done_callback(lambda _: reading.release())
                    if len(rows) < limit:
                        break
                await _settle(unit, reads, deadline)
            except _Deadline:
                # The samples in a computing process now are the suspects; their processes are ended, so nothing goes
                # on computing them beside the next unit's copy.
                named = unit.at_risk()
                end_processes()
                raise ComputeLost(
                    f'The unit reached its {unit_deadline():g} s deadline computing samples {named}; they are computed '
                    'alone next',
                    named,
                    'unit_deadline',
                ) from None
        finally:
            for task in reads.values():
                task.cancel()
            # Their ends run now (the memory they took given back, the bodies they held closed); a computing given up
            # mid-way would go on in its process, so the processes are ended: nothing goes on for a unit that is over.
            await asyncio.gather(*reads.values(), return_exceptions=True)
            if unit.abandoned:
                end_processes()
        # A sample that waits for memory (10.1): the unit ends just before it. The samples after it that were read or
        # decided are neither written nor counted; the next unit takes them again.
        before = unit.wait_from
        kept = {i: task for i, task in reads.items() if before is None or i < before}
        failures = [task.exception() for task in kept.values() if not task.cancelled() and task.exception()]
        if unit.lost is not None:
            raise ComputeLost(
                f'A computing process was lost computing samples {unit.lost}; they are computed alone next',
                unit.lost,
                'computing_lost',
            )
        if failures:
            raise failures[0]  # type: ignore[misc]
        for sample_id, task in kept.items():
            outcomes[sample_id] = task.result()
        _refused_alike(unit)
        if before is not None:
            examined = [sample for sample in examined if sample['id'] < before]
            scanned = before - 1
        checkpoint['cursor'] = scanned
        if ahead:
            checkpoint['ahead'] = sorted(i for i in ahead if i > scanned)
            if not checkpoint['ahead']:
                del checkpoint['ahead']
        waiting = checkpoint.get('waiting')
        if waiting is not None and waiting['id'] <= scanned:  # the sample that waited is examined (or gone)
            del checkpoint['waiting']
        checkpoint['examined'] += len(examined)
        if before is not None:
            await _begin_wait(pool, checkpoint, before, reads[before].result())
        elif not examined:
            return await _last_steps(pool, job, checkpoint)
        return _step_result(job, checkpoint, examined, outcomes, recompute, waits=before is not None)

    return step


async def _last_steps(pool: Any, job: dict, checkpoint: dict) -> StepResult:
    """Every sample examined: a run that wrote a number asks the ordinary statistics refresh and waits for its pass
    (_statistics_step); one that wrote none ends now."""
    if not checkpoint['wrote']:
        return _ended(job, checkpoint, 'ready')
    from . import statistics

    refresh = await statistics.request_refresh(pool, job['dataset_id'])
    checkpoint['statistics'] = {'job': str(refresh['id']), 'until': time.time() + STATISTICS_WAIT_SECONDS}
    total = max(job['args']['total'], checkpoint['examined'])
    return StepResult(
        checkpoint=checkpoint,
        done=total,
        total=total,
        message='Image metrics: every sample examined; waiting for the statistics of the new numbers',
    )


async def _publish(
    connection: asyncpg.Connection,
    job: dict,
    checkpoint: dict,
    examined: list[asyncpg.Record],
    outcomes: dict[int, dict],
    recompute: bool,
) -> None:
    """A unit's write, in the queue's publication transaction: under the field gate held shared (given way to when
    busy), the eight fields' types checked, the computed samples' rows locked and the keys missing in each written
    (all eight with `recompute`), then registered, described where newly registered, and every examined sample
    counted."""
    dataset_id = job['dataset_id']
    if not await connection.fetchval('SELECT pg_try_advisory_xact_lock_shared(20261016, $1)', dataset_id):
        raise job_queue.QueueContended('Waiting for the field definitions')
    changing = await field_types.pending(connection, dataset_id, EIGHT)
    if changing is not None:  # its record says the old type until it ends: judged by the new one then
        raise job_queue.QueueContended(f"Waiting for '{changing['args']['field_name']}' to finish changing type")
    fields = await not_numbers(connection, dataset_id)
    if fields:
        raise _unit_refusal(fields)
    computed = [sample['id'] for sample in examined if outcomes[sample['id']]['kind'] == 'computed']
    locked = {
        row['id']: row['kinds']
        for row in await connection.fetch(
            f'SELECT id, {_KINDS_SQL} FROM samples WHERE dataset_id = $1 AND id = ANY($3::int[]) '
            'ORDER BY id FOR NO KEY UPDATE',
            dataset_id,
            list(EIGHT),
            computed,
        )
    }
    others = [sample['id'] for sample in examined if outcomes[sample['id']]['kind'] != 'computed']
    present = {
        row['id']
        for row in await connection.fetch(
            'SELECT id FROM samples WHERE dataset_id = $1 AND id = ANY($2::int[])',
            dataset_id,
            others,
        )
    } | set(locked)
    patches: dict[int, dict] = {}
    for sample_id, kinds in locked.items():
        missing, _ = _held(kinds)
        values = outcomes[sample_id]['values']
        written = EIGHT if recompute else missing
        if written:
            patches[sample_id] = {name: values[name] for name in written}
    if patches:
        # Which keys are written is decided here, on the row as it is updated (rule 2.4): the rows are locked above,
        # and the statement writes a key only where it is missing (all eight with recompute).
        await connection.execute(
            """UPDATE samples s SET metadata = COALESCE(s.metadata, '{}'::jsonb) || (
                   SELECT COALESCE(jsonb_object_agg(sent.key, sent.value), '{}'::jsonb) FROM jsonb_each(t.patch) sent
                   WHERE $4 OR jsonb_typeof(s.metadata -> sent.key) IS NULL
                      OR jsonb_typeof(s.metadata -> sent.key) = 'null')
               FROM unnest($2::int[], $3::jsonb[]) AS t(id, patch)
               WHERE s.dataset_id = $1 AND s.id = t.id""",
            dataset_id,
            list(patches),
            list(patches.values()),
            recompute,
        )
        names = sorted({name for patch in patches.values() for name in patch})
        inserted: set[str] = set()
        declared = await register_fields(connection, dataset_id, [dict.fromkeys(names, 0.0)], inserted_fields=inserted)
        retyped = [{'field': name, 'type': declared[name]} for name in names if declared.get(name) != 'number']
        if retyped:  # another write gave one of the names another type since the check above
            raise _unit_refusal(retyped)
        await _describe(connection, dataset_id, inserted)
        await invalidate_values(connection, dataset_id, names)
        checkpoint['wrote'] = True
    for sample in examined:
        sample_id = sample['id']
        if sample_id not in present:
            checkpoint['vanished'] += 1  # gone: the total less those found, at the end
            continue
        outcome = outcomes[sample_id]
        _, other = _held(locked.get(sample_id, sample['kinds']))
        if outcome['kind'] == 'computed':
            if other and not recompute:
                outcome = {'kind': 'holds_something_else'}
            elif sample_id not in patches:  # every key it lacked was written while the unit computed
                outcome = {'kind': 'had_numbers'}
        _count(checkpoint, sample, outcome, [] if recompute and outcome['kind'] == 'computed' else other)


async def _describe(connection: asyncpg.Connection, dataset_id: int, inserted: set[str]) -> None:
    """The SDK's description and unit (fridge.COMPUTED_FIELD_DESCRIPTIONS, the one table the SDK and the server
    share) for the fields this unit's registration made (rule 2.12): not a placeholder it took over, nor a record
    that had no type, which keep what they have."""
    if not inserted:
        return
    from fridge.core.dataset import COMPUTED_FIELD_DESCRIPTIONS

    names = sorted(inserted)
    await connection.execute(
        """UPDATE dataset_fields f SET description = d.description, unit = d.unit
           FROM unnest($2::text[], $3::text[], $4::text[]) AS d(name, description, unit)
           WHERE f.dataset_id = $1 AND f.field_name = d.name""",
        dataset_id,
        names,
        [COMPUTED_FIELD_DESCRIPTIONS[name][0] for name in names],
        [COMPUTED_FIELD_DESCRIPTIONS[name][1] for name in names],
    )
