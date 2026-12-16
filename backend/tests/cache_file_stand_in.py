"""The build's side of the spec tests' seams for "a cache file is whole or absent" (cache_file_seams): the stand-in
object store, and what the seams read from the app. cache_file_seams declares what each seam promises; its bodies call
here, so that file keeps its declarations as they were written.

How the build asks rule 5's question of an object's length: a ranged read of exactly its first byte
(`Range: bytes=0-0`, main._s3_object_length). The stand-in takes that read, and only that one, for the question;
every other ranged read (the bit-depth look reads its header by ranges of 64 KiB) is a ranged read.
"""

import asyncio
import concurrent.futures
import glob
import mimetypes
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, IncompleteReadError

from backend import cache_pruning, main, media_cache, media_read
from backend.storage import StorageRoute
from backend.tests import cache_file_seams as seams

# A storage configuration id no row has: the route the stand-in answers for its bucket.
_STAND_IN_CONFIG = -20261205
# How rule 5's question reaches the stand-in (main._s3_object_length).
_QUESTION_RANGE = 'bytes=0-0'
# The stand-in's own clients put in place this test, for `settled` (a list monkeypatch puts back at the test's end).
clients: list['_StandInClient'] = []


def _error(code: str, status: int, operation: str = 'GetObject') -> ClientError:
    return ClientError(
        {'Error': {'Code': code, 'Message': code}, 'ResponseMetadata': {'HTTPStatusCode': status}},
        operation,
    )


def _content_type(key: str) -> str:
    return mimetypes.guess_type(key)[0] or 'application/octet-stream'


class _AtEnd:
    """Runs `callbacks` when monkeypatch puts `live` back at the test's end: what a test put in place for itself is let
    go then (a read or a question still waiting at the stand-in), and the threads it ran on are ended, so none is left
    to a later test (a test that forks a process would run with threads)."""

    callbacks: tuple
    live: bool

    def __init__(self, *callbacks):
        object.__setattr__(self, 'callbacks', callbacks)
        object.__setattr__(self, 'live', False)

    def __setattr__(self, name: str, value: Any) -> None:
        object.__setattr__(self, name, value)
        if name == 'live' and not value:
            for callback in self.callbacks:
                callback()


def at_end(monkeypatch: pytest.MonkeyPatch, *callbacks) -> None:
    """Run `callbacks` when the test ends (as monkeypatch undoes what it set)."""
    monkeypatch.setattr(_AtEnd(*callbacks), 'live', True)


class _StandInClient:
    """An S3 client for the stand-in: get_object as storage answers it, read from the record at each ask."""

    def __init__(self, record: seams.Store):
        self.record = record
        self.ended = threading.Event()
        # The test's event loop, when the store is put in place from inside it: once it shuts its threads down the
        # test has ended, even when its monkeypatch is undone only after that (the order pytest-asyncio may keep).
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.lock = threading.Lock()
        self.asking = 0  # reads of an object's bytes begun and not yet answered (a held one too)

    def over(self) -> bool:
        """Whether the test has ended: its monkeypatch undone, or its event loop shutting down."""
        loop = self.loop
        return self.ended.is_set() or (
            loop is not None and (loop.is_closed() or getattr(loop, '_executor_shutdown_called', False))
        )

    def wait_until_over(self, done: Optional[threading.Event] = None) -> None:
        """Wait until `done` is set (if given) or the test has ended."""
        while not (done is not None and done.is_set()) and not self.over():
            (done or self.ended).wait(0.05)

    def get_object(self, Bucket: str, Key: str, Range: Optional[str] = None, **_: Any) -> dict:
        if Range == _QUESTION_RANGE:
            return self._length(Key)
        if Range is not None:
            return self._ranged(Key, Range)
        with self.lock:
            self.asking += 1
        try:
            return self._read(Key)
        finally:
            with self.lock:
                self.asking -= 1

    def _length(self, key: str) -> dict:
        record = self.record
        record.asked_length(key)
        fault = record.length_fault.get(key)
        if fault == seams.LENGTH_SLOW:
            self.wait_until_over()
            raise EndpointConnectionError(endpoint_url='http://stand-in.invalid')
        if fault == seams.LENGTH_5XX:
            raise _error('InternalError', 500)
        if fault == seams.LENGTH_UNREACHABLE:
            raise EndpointConnectionError(endpoint_url='http://stand-in.invalid')
        if key not in record.objects:
            raise _error('NoSuchKey', 404)
        data = record.objects[key]
        if not data:
            raise _error('InvalidRange', 416)  # as S3 answers a range of an empty object
        body = _RangeBody(data[:1])
        return {
            'ContentType': _content_type(key),
            'ContentRange': f'bytes 0-0/{len(data)}',
            'ContentLength': 1,
            'Body': body,
        }

    def _ranged(self, key: str, wanted: str) -> dict:
        if key not in self.record.objects:
            raise _error('NoSuchKey', 404)
        data = self.record.objects[key]
        first, last = (int(part) for part in wanted.removeprefix('bytes=').split('-'))
        if first >= len(data):
            raise _error('InvalidRange', 416)
        last = min(last, len(data) - 1)
        part = data[first : last + 1]
        return {
            'ContentType': _content_type(key),
            'ContentRange': f'bytes {first}-{last}/{len(data)}',
            'ContentLength': len(part),
            'Body': _RangeBody(part),
        }

    def _read(self, key: str) -> dict:
        record = self.record
        hold = record.take_hold(key)
        if hold is not None:
            hold.reached.set()
            self.wait_until_over(hold.go)
        if key not in record.objects:
            raise _error('NoSuchKey', 404)
        data = record.objects[key]
        answer: dict[str, Any] = {'ContentType': _content_type(key)}
        if key not in record.no_length:
            answer['ContentLength'] = len(data)
        read = record.began(key)
        answer['Body'] = _ReadBody(record, read, data, record.ends_after.get(key), record.fails_after.get(key))
        return answer


class _RangeBody:
    """The body of a ranged read: its bytes, nothing recorded."""

    def __init__(self, data: bytes):
        self.data, self.position = data, 0

    def read(self, amt: Optional[int] = None) -> bytes:
        end = len(self.data) if amt is None else min(len(self.data), self.position + amt)
        chunk, self.position = self.data[self.position : end], max(self.position, end)
        return chunk

    def close(self) -> None:
        pass


class _ReadBody:
    """The body of a read of an object's bytes, recorded on its `Read`: storage ending it short with no error
    (`ends_after`), or failing as botocore does when the stream ends before its length (`fails_after`)."""

    def __init__(self, record, read, data: bytes, ends_after: Optional[int], fails_after: Optional[int]):
        self.record, self.read_record, self.data = record, read, data
        self.ends_after, self.fails_after = ends_after, fails_after
        self.position = 0
        self.lock = threading.Lock()

    def read(self, amt: Optional[int] = None) -> bytes:
        with self.lock:
            if self.fails_after is not None and self.position >= self.fails_after:
                raise IncompleteReadError(actual_bytes=self.position, expected_bytes=len(self.data))
            limit = len(self.data)
            for cut in (self.ends_after, self.fails_after):
                if cut is not None:
                    limit = min(limit, cut)
            end = limit if amt is None else min(limit, self.position + amt)
            chunk = self.data[self.position : end]
            self.position = max(self.position, end)
        if chunk:
            self.record.gave(self.read_record, len(chunk))
        return chunk

    def close(self) -> None:
        self.record.closed_body(self.read_record)


def install_store(monkeypatch: pytest.MonkeyPatch, bucket: str) -> seams.Store:
    record = seams.Store(bucket)
    client = _StandInClient(record)
    try:
        client.loop = asyncio.get_running_loop()
    except RuntimeError:  # put in place outside the test's loop: the monkeypatch's undo alone ends its waits
        pass
    route = StorageRoute(_STAND_IN_CONFIG, None)

    def routed(original):
        async def route_s3_bucket(dataset_id, wanted, source=None):
            if wanted == bucket and (record.datasets is None or dataset_id in record.datasets):
                return route
            return await original(dataset_id, wanted, source)

        return route_s3_bucket

    async def get_s3_client():
        return client

    def served(original):
        async def backend_for_route(wanted, source=None):
            return SimpleNamespace(get_s3_client=get_s3_client) if wanted == route else await original(wanted, source)

        return backend_for_route

    # The media route's own names for storage's routing (main), and media_read's (the renderers' and jobs' reader).
    for module in (main, media_read):
        monkeypatch.setattr(module, 'route_s3_bucket', routed(module.route_s3_bucket))
        monkeypatch.setattr(module, 'backend_for_route', served(module.backend_for_route))
    # The questions of a length run on threads of this test's own (main._LENGTH_QUESTIONS's, for the test).
    questions = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix='stand-in-length-question')
    monkeypatch.setattr(main, '_LENGTH_QUESTIONS', questions)
    # Let go of a read or a question still waiting at the test's end; a thread still in the stand-in ends then.
    at_end(monkeypatch, client.ended.set, lambda: questions.shutdown(wait=False))
    monkeypatch.setattr(sys.modules[__name__], 'clients', [*clients, client])
    return record


def set_cache_roots(monkeypatch: pytest.MonkeyPatch, folder: Path) -> None:
    for name, sub in (('S3_LOCAL_PATH', 's3'), ('CROP_CACHE_PATH', 'crop'), ('COMPOSITE_CACHE_PATH', 'composite')):
        path = folder / sub
        path.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(main, name, str(path))
    # The cache writers, as the app's (two threads), the test's own: ended with it.
    writers = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix='test-media-cache-write')
    monkeypatch.setattr(main, '_CACHE_WRITERS', writers)
    at_end(monkeypatch, lambda: writers.shutdown(wait=False))


def _roots() -> list[str]:
    return [main.S3_LOCAL_PATH, main.CROP_CACHE_PATH, main.COMPOSITE_CACHE_PATH]


# The query as the media route's parameters take it (FastAPI converts each from the query's text).
_NUMBERS = {'w': int, 'version_id': int, 'alpha': float, 'range_start': float, 'range_end': float}


def _query(params: dict[str, Any]) -> dict[str, Any]:
    return {name: _NUMBERS.get(name, str)(value) for name, value in params.items()}


async def cache_path(kind: str, sample_id: int, params: dict[str, Any], media_type: str) -> Path:
    query = _query(params)
    field, element, version_id = query.get('field', 'filepath'), query.get('element'), query.get('version_id')
    row = await main._media_path_row(sample_id, field, version_id, element)
    if not row or not row['path']:
        raise LookupError(f'Sample {sample_id} has no value for field {field!r}')
    dataset_id, path = row['dataset_id'], row['path']
    if kind == seams.RAW:
        bucket, key = media_read.parse_s3_path(path)
        return Path(main.S3_LOCAL_PATH, str(dataset_id), bucket, key)
    if kind == seams.CROP:
        cached, _digest, _bbox, _width = await main._crop_target(
            sample_id,
            dataset_id,
            path,
            field,
            query.get('crop'),
            query.get('w'),
            version_id,
        )
        return Path(cached)
    if kind == seams.COMPOSITE:
        target = await main._overlay_target(
            sample_id,
            dataset_id,
            path,
            query['overlay'],
            query.get('colormap'),
            query.get('alpha', 0.6),
            query.get('range_start'),
            query.get('range_end'),
            query.get('w'),
            version_id,
        )
        return Path(target.cache_path)
    if kind == seams.MIRROR:
        source = await main._primary_media_source(dataset_id, sample_id)
        if source is None:
            raise LookupError(f'Sample {sample_id} is not a mirror\'s whose primary serves its images')
        asked = main._primary_params(
            field,
            query.get('overlay'),
            query.get('colormap'),
            query.get('alpha', 0.6),
            query.get('range_start'),
            query.get('range_end'),
            query.get('crop'),
            query.get('w'),
            element,
        )
        base = main._mirror_copy_base(source, path, asked)
        held = sorted(name for name in glob.glob(glob.escape(base) + '.*') if not media_cache.is_temporary_name(name))
        if held:
            return Path(held[0])
        written_as = main._inline_media_type(media_type, b'') or 'application/octet-stream'
        return Path(base + (mimetypes.guess_extension(written_as) or '.bin'))
    raise ValueError(f'No media cache {kind!r}')


async def plant(kind: str, sample_id: int, params: dict[str, Any], body: bytes, media_type: str) -> Path:
    cached = await cache_path(kind, sample_id, params, media_type)
    cached.parent.mkdir(parents=True, exist_ok=True)
    planting = cached.with_name(f'.{cached.name}.{uuid.uuid4().hex}.planting')
    planting.write_bytes(body)
    os.replace(planting, cached)  # a new file in its place, as a commit renames one
    return cached


def plant_temporary(cached: Path, body: bytes) -> Path:
    cached.parent.mkdir(parents=True, exist_ok=True)
    temporary = cached.with_name(f'{cached.name}.{uuid.uuid4().hex}.tmp')  # as write_cache and CacheFill name one
    temporary.write_bytes(body)
    return temporary


def temporaries() -> list[Path]:
    found = []
    for root in _roots():
        for folder, _subfolders, names in os.walk(root):
            found += [Path(folder, name) for name in names if media_cache.is_temporary_name(name)]
    return sorted(found)


def _in_hand() -> list[str]:
    """What the requests handed to the caches that has not ended yet, named."""
    waiting = []
    with main._cache_writer_jobs_lock:
        if main._cache_writer_jobs:
            waiting.append(f'{len(main._cache_writer_jobs)} cache writes or copies handed to the writers')
    tasks = [task for task in main._pending_cache_writes if not task.done()]
    if tasks:
        waiting.append(f'{len(tasks)} cache writes queued')
    with media_cache._unfinished_lock:
        if media_cache._unfinished:
            waiting.append(f'{len(media_cache._unfinished)} copies into the cache not ended')
    for client in clients:
        with client.lock:
            if client.asking:
                waiting.append(f'{client.asking} reads of storage not yet answered')
        with client.record.changed:
            open_reads = [read.key for read in client.record.reads if not read.closed]
        if open_reads:
            waiting.append(f'reads of storage whose body is not closed: {open_reads}')
    return waiting


async def settled(seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while True:
        waiting = _in_hand()
        if not waiting:
            return
        if time.monotonic() >= deadline:
            raise AssertionError(f'Still in hand after {seconds} s: {"; ".join(waiting)}')
        await asyncio.sleep(0.01)  # the loop runs its tasks, the writers their jobs


def prune(now: float) -> None:
    cache_pruning.prune(_roots(), main._CACHE_MAX_BYTES, now=now)
