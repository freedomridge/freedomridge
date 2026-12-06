"""The browser job's backend with lines that let a slow moment explain itself (CI only).

The CI's browser job starts the API through this module instead of naming backend.main:app:

    python -m uvicorn scripts.ci_backend_watch:create_app --factory --no-access-log ...

It serves the same app and changes nothing the app does. It writes lines to the backend's log, each with the time
in UTC to the millisecond, the clock of the CI database's log and of Playwright's traces:

- one line for each request once its response is sent: client, request line, status and how long it took. uvicorn's
  own request lines, which carry neither the time nor the duration, are turned off (--no-access-log);
- a line when the event loop runs more than 250 ms late. The loop stamps a heartbeat every 50 ms. A thread watches
  it and, while the loop is still held, writes how late it is and the innermost frames of every thread, with the app's
  own frame that called into them, once a stall (a thread holding the interpreter starves the loop while the loop's
  own stack looks idle); when the late heartbeat fires, a second line says how late it was in the end. A thread sees
  the stall while it happens, and it works under uvloop, which uvicorn uses when it is installed and where asyncio's
  slow-callback report does not;
- a line for each garbage collection over 100 ms, with its generation and what it collected: it holds the whole
  interpreter, so a stall in which the watching thread woke late too is either a collection, named, or the process
  off the CPU;
- a line when a database pool connection was waited for more than 250 ms, with the request, the pool's size and how
  many of its connections were idle when it was asked for (asyncpg's Pool._acquire, timed in this process only, while
  the app runs).

uvicorn's own lines and the app's warnings get the same UTC time. The product never imports this module: scripts/ is
not in the backend image, and the deployments and by-hand starts name backend.main:app.
"""

import asyncio
import collections
import contextvars
import gc
import io
import logging
import os
import sys
import sysconfig
import threading
import time
import traceback
from types import FrameType

import asyncpg.pool
from uvicorn.protocols.utils import get_client_addr, get_path_with_query_string

LATE_SECONDS = 0.25
HEARTBEAT_SECONDS = 0.05
COLLECTION_SECONDS = 0.1
FRAMES = 5

log = logging.getLogger('ci')
# The request a coroutine serves, named in a pool wait's line.
current_request = contextvars.ContextVar('current_request', default='no request')


class UtcFormatter(logging.Formatter):
    """2026-12-05 15:09:41.894 UTC: the shape of the CI database's log_line_prefix %m."""

    default_msec_format = '%s.%03d'

    def converter(self, seconds: float | None) -> time.struct_time:
        return time.gmtime(seconds)


def configure_logging() -> None:
    # The app's print() lines go to stdout, which uvicorn's request lines used to keep flushing. Without them a line
    # waits in the buffer, out of order, and is lost when the process is stopped.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(line_buffering=True)
    formatter = UtcFormatter('%(asctime)s UTC %(levelname)s %(name)s: %(message)s')
    for handler in logging.getLogger('uvicorn').handlers:
        handler.setFormatter(formatter)
    ours = logging.StreamHandler(sys.stderr)
    ours.setFormatter(formatter)
    log.addHandler(ours)
    log.setLevel(logging.INFO)
    log.propagate = False
    # The app's own warnings, which Python's last-resort handler printed without a time: the same records, timed.
    warnings = logging.StreamHandler(sys.stderr)
    warnings.setLevel(logging.WARNING)
    warnings.setFormatter(formatter)
    logging.getLogger().addHandler(warnings)


_PREFIXES = sorted(
    {os.getcwd(), sysconfig.get_paths()['purelib'], sysconfig.get_paths()['stdlib']},
    key=len,
    reverse=True,
)


def _short(path: str) -> str:
    for prefix in _PREFIXES:
        if path.startswith(prefix + os.sep):
            return path[len(prefix) + 1 :]
    return path


def _own(frame: FrameType) -> bool:
    """The checkout's own code, not a library installed in an environment inside it."""
    path = frame.f_code.co_filename
    return path.startswith(os.getcwd() + os.sep) and not path.startswith(sysconfig.get_paths()['purelib'] + os.sep)


def frames(frame: FrameType) -> list[str]:
    """The innermost FRAMES frames, outermost first, and before them the innermost frame of the checkout's own code
    when they include none (the app code that called the library that is running)."""
    walked = list(traceback.walk_stack(frame))
    shown = walked[:FRAMES]
    gap = False
    if not any(_own(f) for f, _ in shown):
        for index in range(FRAMES, len(walked)):
            if _own(walked[index][0]):
                shown.append(walked[index])
                gap = index > FRAMES
                break
    lines = [
        f'{_short(entry.filename)}:{entry.lineno} {entry.name}: {(entry.line or "").strip()}'
        for entry in traceback.StackSummary.extract(reversed(shown))
    ]
    if gap:
        lines.insert(1, '...')
    return lines


def thread_stacks() -> str:
    """The innermost frames of every other thread; threads with the same frames are listed once."""
    names = {thread.ident: thread.name for thread in threading.enumerate()}
    groups: dict[tuple[str, ...], list[str]] = {}
    for ident, frame in sys._current_frames().items():
        if ident == threading.get_ident():
            continue
        groups.setdefault(tuple(frames(frame)), []).append(names.get(ident, str(ident)))
    lines = []
    for shown, threads in groups.items():
        more = f' and {len(threads) - 1} more with the same frames' if len(threads) > 1 else ''
        lines.append(f'  {threads[0]}{more}:')
        lines.extend(f'    {line}' for line in shown)
    return '\n'.join(lines)


class LoopWatchdog:
    """A line when the loop runs more than LATE_SECONDS late: from a thread while it is held, with every thread's
    frames, and from the late heartbeat when it fires. And a line for each garbage collection over COLLECTION_SECONDS,
    which holds the whole interpreter: a stall in which this thread woke late too is then either a collection, named,
    or the process off the CPU."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.due = 0.0
        self.reported = False
        self.timer: asyncio.TimerHandle | None = None
        self.thread = threading.Thread(target=self._watch, name='ci-loop-watchdog', daemon=True)
        self.collecting = 0.0
        self.collections: collections.deque[tuple[float, float, dict]] = collections.deque()

    def start(self) -> None:
        self.due = time.monotonic() + HEARTBEAT_SECONDS
        self.timer = self.loop.call_later(HEARTBEAT_SECONDS, self._beat)
        gc.callbacks.append(self.collector)
        self.thread.start()

    def stop(self) -> None:
        self.stopping.set()
        if self.timer is not None:
            self.timer.cancel()
        gc.callbacks.remove(self.collector)
        self.thread.join()

    def collector(self, phase: str, info: dict) -> None:
        """A gc.callbacks entry. It only notes a long collection, for the thread to write: a callback that wrote
        itself could re-enter a stream whose write the collection interrupted."""
        if phase == 'start':
            self.collecting = time.perf_counter()
        elif self.collecting:
            took, self.collecting = time.perf_counter() - self.collecting, 0.0
            if took > COLLECTION_SECONDS:
                self.collections.append((time.time(), took, info))

    def _write_collections(self) -> None:
        while self.collections:
            ended, took, info = self.collections.popleft()
            log.warning(
                'garbage collection of %.0f ms, ended %s.%03d: generation %s, %s collected, %s uncollectable',
                took * 1000,
                time.strftime('%H:%M:%S', time.gmtime(ended)),
                int(ended % 1 * 1000),
                info.get('generation'),
                info.get('collected'),
                info.get('uncollectable'),
            )

    def _beat(self) -> None:
        now = time.monotonic()
        with self.lock:
            late, reported = now - self.due, self.reported
            self.due, self.reported = now + HEARTBEAT_SECONDS, False
        if late > LATE_SECONDS:
            if reported:
                log.warning('event loop free again: its heartbeat fired %.0f ms late', late * 1000)
            else:
                log.warning('event loop was %.0f ms late (over before the watchdog thread looked)', late * 1000)
        self.timer = self.loop.call_later(HEARTBEAT_SECONDS, self._beat)

    def _watch(self) -> None:
        woke = time.monotonic()
        while not self.stopping.wait(HEARTBEAT_SECONDS):
            now = time.monotonic()
            own, woke = now - woke - HEARTBEAT_SECONDS, now
            self._write_collections()
            with self.lock:
                late = now - self.due
                held = not self.reported and late > LATE_SECONDS
                self.reported = self.reported or held
            if not held:
                continue
            # Read and written outside the lock, so that a loop just come free does not wait for them at its heartbeat
            # (whose "free again" line can then come first).
            note = ''
            if own > LATE_SECONDS:
                note = f'; this thread woke {own * 1000:.0f} ms late too (process not running, or interpreter held)'
            try:
                stacks = thread_stacks()
            except Exception as error:  # a fault in reading them must not end the watch
                stacks = f'  (not read: {error!r})'
            log.warning(
                'event loop %.0f ms late and still held%s; innermost frames of every thread:\n%s',
                late * 1000,
                note,
                stacks,
            )
        self._write_collections()


def timed_acquire(acquire):
    """asyncpg's Pool._acquire, with a line when the connection took more than LATE_SECONDS to come."""

    async def timed(pool, timeout):
        size, idle, asked = pool.get_size(), pool.get_idle_size(), time.monotonic()
        outcome = 'waited'
        try:
            return await acquire(pool, timeout)
        except BaseException:
            outcome = 'given up after'
            raise
        finally:
            waited = time.monotonic() - asked
            if waited > LATE_SECONDS:
                log.warning(
                    'pool connection %s %.0f ms, for %s: pool size %d of %d, %d idle when asked',
                    outcome,
                    waited * 1000,
                    current_request.get(),
                    size,
                    pool.get_max_size(),
                    idle,
                )

    return timed


class Watched:
    """The app, with a timed line for each request and, while its lifespan runs, the loop watchdog and pool timing."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope['type'] == 'lifespan':
            await self._lifespan(scope, receive, send)
        elif scope['type'] == 'http':
            await self._request(scope, receive, send)
        else:
            await self.app(scope, receive, send)

    async def _lifespan(self, scope, receive, send) -> None:
        loop = asyncio.get_running_loop()
        acquire = asyncpg.pool.Pool._acquire
        asyncpg.pool.Pool._acquire = timed_acquire(acquire)  # type: ignore[method-assign]
        watchdog = LoopWatchdog(loop)
        watchdog.start()
        log.info(
            'pid %d, event loop %s.%s: request lines; loop and pool waits over %.0f ms',
            os.getpid(),
            type(loop).__module__,
            type(loop).__qualname__,
            LATE_SECONDS * 1000,
        )
        try:
            await self.app(scope, receive, send)
        finally:
            watchdog.stop()
            asyncpg.pool.Pool._acquire = acquire  # type: ignore[method-assign]

    async def _request(self, scope, receive, send) -> None:
        started = time.perf_counter()
        status: int | str = '-'
        logged = False

        def line(note: str = '') -> None:
            nonlocal logged
            logged = True
            log.info(
                '%s "%s %s HTTP/%s" %s %.1f ms%s',
                get_client_addr(scope),
                scope['method'],
                get_path_with_query_string(scope),
                scope['http_version'],
                status,
                (time.perf_counter() - started) * 1000,
                note,
            )

        async def timed_send(message) -> None:
            nonlocal status
            if message['type'] == 'http.response.start':
                status = message['status']
            await send(message)
            if message['type'] == 'http.response.body' and not message.get('more_body', False):
                line()

        token = current_request.set(f'{scope["method"]} {scope["path"]}')
        try:
            await self.app(scope, receive, timed_send)
        finally:
            current_request.reset(token)
            if not logged:
                line(' (response not finished)')


def create_app() -> Watched:
    """uvicorn's factory (--factory). uvicorn has configured its logging by now; the app is imported here."""
    configure_logging()
    from backend.main import app

    return Watched(app)
