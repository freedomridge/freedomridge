"""Atomic media writes; approximate byte accounting and eviction stay off the serving path.

When enabled, each process counts bytes written (including replacements). Maintenance
merges those counts every 15 minutes and walks the cache only above the estimated
budget. Workers coordinate only maintenance, with a non-blocking flock; readers and
writers never acquire that lock. The existing hourly worker prune reconciles idle or
unaccounted files. This is a soft disk budget, not a limit on media that can be served.

A file in the cache is whole, or it is not there: a copy is renamed into place only once the open temporary's own size
on disk is the length it should have, and never empty; a reader takes an empty file for a miss. Every reader opens a
cache file through open_cached, and every writer goes through write_cache or CacheFill.
"""

import fcntl
import json
import logging
import os
import queue
import re
import threading
import time
import uuid
from pathlib import Path
from typing import BinaryIO, Optional

from .cache_pruning import prune

log = logging.getLogger(__name__)
_MAINTENANCE_SECONDS = 15 * 60.0


def _maintenance_enabled() -> bool:
    return (
        os.getenv('FRIDGE_ENV', 'development').strip().lower() in ('production', 'prod')
        or os.getenv('DEMO_MODE', 'false').lower() == 'true'
        or 'FRIDGE_CACHE_MAX_BYTES' in os.environ
    )


class _Budget:
    def __init__(self, roots: tuple[str, ...], budget: int):
        self.roots = roots
        self.budget = budget
        self.writes: queue.SimpleQueue[int] = queue.SimpleQueue()
        self.interval = max(0.01, float(os.getenv('FRIDGE_CACHE_MAINTENANCE_SECONDS', str(_MAINTENANCE_SECONDS))))

    def run(self) -> None:
        pending = 0
        next_check = time.monotonic() + self.interval
        while True:
            try:
                pending += self.writes.get(timeout=max(0, next_check - time.monotonic()))
            except queue.Empty:
                pass
            if time.monotonic() < next_check:
                continue
            try:
                if self.reconcile(pending) is not None:
                    pending = 0
            except OSError:
                log.exception('Media cache maintenance failed')
            next_check = time.monotonic() + self.interval

    def reconcile(self, written: int) -> int | None:
        """Merge incremental counts; scan only over budget, rate-limited across workers."""
        Path(self.roots[0]).mkdir(parents=True, exist_ok=True)
        with open(Path(self.roots[0]) / '.cache-budget.lock', 'a+') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return None
            lock.seek(0)
            try:
                state = json.load(lock)
                previous = float(state['monotonic'])
                total = max(0, int(state['bytes']))
            except (ValueError, TypeError, KeyError):
                # Legacy wall-clock timestamp, empty file or interrupted metadata write.
                # The hourly worker prune still accounts for pre-existing/idle files.
                previous, total = -self.interval, 0
            now = time.monotonic()
            total += written
            if total > self.budget and (now - previous >= self.interval or now < previous):
                # Writes racing this scan remain queued and may be counted twice;
                # that conservative estimate is corrected by the next real scan.
                total = prune(self.roots, self.budget)
                previous = time.monotonic()
            lock.seek(0)
            lock.truncate()
            json.dump({'monotonic': previous, 'bytes': total}, lock)
            return total


_budgets: dict[tuple, _Budget] = {}


def _track_write(roots: tuple[str, ...], budget: int, size: int) -> None:
    if not _maintenance_enabled():
        return
    # pid keeps a forked worker from reusing its parent's thread/queue. setdefault
    # publishes one owner under the GIL; there is no request-side global lock.
    key = (os.getpid(), roots, budget)
    tracker = _budgets.get(key)
    if tracker is None:
        candidate = _Budget(roots, budget)
        tracker = _budgets.setdefault(key, candidate)
        if tracker is candidate:
            threading.Thread(target=tracker.run, name='media-cache-maintenance', daemon=True).start()
    tracker.writes.put(size)


# A temporary's name: the target's, a dot, 32 hex digits, ".tmp" (write_cache, CacheFill). No cache file is written or
# served under such a name, so a temporary left behind (a process killed in mid-write) is never served; the hourly
# pruning removes it once it is an hour old (cache_pruning.prune).
_TEMPORARY_NAME = re.compile(r'\.[0-9a-f]{32}\.tmp$')


def is_temporary_name(path: str) -> bool:
    """Whether `path` is named as a cache file's temporary is."""
    return bool(_TEMPORARY_NAME.search(os.path.basename(path)))


def _whole_on_disk(output: BinaryIO, length: int) -> bool:
    """Write out what `output` still buffers and tell whether the open file's own size on disk is `length`, more than
    none. What was handed to the file is not the test: bytes can be lost from a buffer that never reaches the disk (a
    file closed under its writer). Raises ValueError for a file closed already, OSError for a write that fails."""
    output.flush()
    return length > 0 and os.fstat(output.fileno()).st_size == length


def write_cache(path: str, body: bytes, roots: tuple[str, ...], budget: int) -> None:
    """Constant work per write, independent of cache size; no scan or eviction lock. An empty body is never written:
    an object that really is empty is answered from storage each time."""
    if not body or len(body) > budget or budget <= 0 or is_temporary_name(path):
        return
    roots = tuple(dict.fromkeys(os.path.realpath(root) for root in roots))
    target = Path(path)
    if not any(target.resolve().is_relative_to(root) for root in roots):
        raise ValueError("Cache target must be inside a cache root")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f'{target.name}.{uuid.uuid4().hex}.tmp')
    try:
        with temporary.open('wb') as output:
            output.write(body)
            if not _whole_on_disk(output, len(body)):
                raise OSError(f'The cache copy of {target.name} did not reach the disk whole')
        os.replace(temporary, target)
        _track_write(roots, budget, len(body))
    finally:
        temporary.unlink(missing_ok=True)


# The streaming copies whose temporary exists: the app's stop removes those still open after its wait
# (drop_unfinished), so a stop leaves no temporary.
_unfinished: set['CacheFill'] = set()
_unfinished_lock = threading.Lock()


class CacheFill:
    """A cache file written as a body streams past, for one too big to hold in memory. The chunks go to a temporary
    file beside the target, which replaces it on commit only once the temporary's own size on disk is `length`, the
    length storage gave for the object, and more than none. The caller checks the body's size against the budget
    first, as write_cache does."""

    def __init__(self, path: str, roots: tuple[str, ...], budget: int, length: int):
        self.roots = tuple(dict.fromkeys(os.path.realpath(root) for root in roots))
        self.budget = budget
        self.length = length
        self.target = Path(path)
        if not any(self.target.resolve().is_relative_to(root) for root in self.roots):
            raise ValueError("Cache target must be inside a cache root")
        self.target.parent.mkdir(parents=True, exist_ok=True)
        self.temporary = self.target.with_name(f'{self.target.name}.{uuid.uuid4().hex}.tmp')
        self.output = self.temporary.open('wb')
        self.size = 0  # the bytes handed to the copy; not what reached the disk
        with _unfinished_lock:
            _unfinished.add(self)

    def write(self, chunk: bytes) -> None:
        self.output.write(chunk)
        self.size += len(chunk)

    def commit(self) -> bool:
        """Rename the copy into place when it is whole on disk, and say so; else drop it (its temporary removed) and
        answer False. A copy whose file was closed under it, or whose size on disk is not the length, is dropped."""
        try:
            whole = _whole_on_disk(self.output, self.length)
        except (OSError, ValueError):  # closed under it, or the write out failed
            whole = False
        if not whole:
            log.warning(
                'Media cache: the copy of %s was dropped: it did not reach the disk whole (%d bytes long)',
                self.target,
                self.length,
            )
            self.discard()
            return False
        self.output.close()
        try:
            os.replace(self.temporary, self.target)
        except FileNotFoundError:  # the app's stop removed the temporary meanwhile (drop_unfinished)
            log.warning('Media cache: the copy of %s was dropped: its temporary was removed at the stop', self.target)
            self._forget()
            return False
        self._forget()
        _track_write(self.roots, self.budget, self.size)
        return True

    def discard(self) -> None:
        try:
            self.output.close()
        except (OSError, ValueError):  # writing out what it buffered failed; the copy goes all the same
            pass
        self.temporary.unlink(missing_ok=True)
        self._forget()

    def _forget(self) -> None:
        with _unfinished_lock:
            _unfinished.discard(self)


def drop_unfinished() -> int:
    """Remove the temporary of every streaming copy still open, and answer how many: for the app's stop, once it has
    waited for the copies in hand. A copy whose temporary is removed is never committed (its rename finds nothing)."""
    with _unfinished_lock:
        copies = list(_unfinished)
        _unfinished.clear()
    for copy in copies:
        copy.temporary.unlink(missing_ok=True)
    return len(copies)


def open_cached(path: str) -> Optional[BinaryIO]:
    """The cache file at `path`, open for reading, when there is one to serve; else None: no file, an empty file (a
    miss: it is read again from its source), or a name a temporary has. Every reader of a cache opens its files
    here. The size judged is the open file's own, so a commit replacing the file meanwhile cannot mislead it, and an
    open file holds its contents across eviction. The caller closes it."""
    if is_temporary_name(path):
        return None
    try:
        cached = open(path, 'rb')
    except FileNotFoundError:
        return None
    try:
        if os.fstat(cached.fileno()).st_size == 0:
            cached.close()
            return None
    except BaseException:
        cached.close()
        raise
    return cached


def read_cache(path: str) -> bytes | None:
    """The bytes of the cache file at `path`, or None for a miss (open_cached). Opened before the bytes are read, so
    eviction cannot race them."""
    cached = open_cached(path)
    if cached is None:
        return None
    with cached:
        return cached.read()
