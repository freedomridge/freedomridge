"""scripts/ci_backend_watch.py: the lines the CI's browser-job backend writes, and that it changes nothing else."""

import asyncio
import gc
import logging
import re
import sys
import threading
import time

import asyncpg.pool

from scripts import ci_backend_watch

ORIGINAL_ACQUIRE = asyncpg.pool.Pool._acquire


def lines(caplog):
    return [record.getMessage() for record in caplog.records if record.name == 'ci']


def collectors():
    return [callback for callback in gc.callbacks if getattr(callback, '__qualname__', '') == 'LoopWatchdog.collector']


def test_importing_it_changes_nothing():
    assert asyncpg.pool.Pool._acquire is ORIGINAL_ACQUIRE
    assert asyncpg.pool.Pool._acquire.__qualname__ == 'Pool._acquire'
    assert not any(thread.name == 'ci-loop-watchdog' for thread in threading.enumerate())
    assert collectors() == []


async def test_a_long_garbage_collection_is_written_with_what_it_collected(caplog):
    watchdog = ci_backend_watch.LoopWatchdog(asyncio.get_running_loop())
    watchdog.start()
    try:
        assert collectors() == [watchdog.collector]
        # No real collection may run between a stood-in start and its stop: its own start and stop would reset what
        # the watchdog holds, and the stood-in stop would then write nothing (any allocation here can start one).
        collecting = gc.isenabled()
        gc.disable()
        try:
            watchdog.collector('start', {'generation': 0, 'collected': 0, 'uncollectable': 0})
            watchdog.collector('stop', {'generation': 0, 'collected': 3, 'uncollectable': 0})  # short: not written
            watchdog.collector('start', {'generation': 2, 'collected': 0, 'uncollectable': 0})
            time.sleep(0.15)  # stands in for a collection's pause
            watchdog.collector('stop', {'generation': 2, 'collected': 1234, 'uncollectable': 5})
        finally:
            if collecting:
                gc.enable()
        await asyncio.sleep(0.2)
    finally:
        watchdog.stop()
    assert collectors() == []
    [line] = [line for line in lines(caplog) if line.startswith('garbage collection')]
    assert re.fullmatch(
        r'garbage collection of 1\d\d ms, ended \d\d:\d\d:\d\d\.\d{3}: generation 2, 1234 collected, 5 uncollectable',
        line,
    )


async def test_a_held_loop_is_reported_while_held_with_its_frames_and_when_free(caplog):
    watchdog = ci_backend_watch.LoopWatchdog(asyncio.get_running_loop())
    watchdog.start()
    try:
        await asyncio.sleep(0.2)
        time.sleep(0.6)  # holds the loop
        await asyncio.sleep(0.2)
    finally:
        watchdog.stop()
    held = [line for line in lines(caplog) if 'still held' in line]
    assert any(
        'test_a_held_loop_is_reported_while_held_with_its_frames_and_when_free' in line and 'time.sleep(0.6)' in line
        for line in held
    )
    free = [float(line.split()[-3]) for line in lines(caplog) if line.startswith('event loop free again')]
    assert any(500 <= late for late in free)


def test_the_frames_name_the_app_code_that_called_the_library_running():
    library: dict = {'sys': sys}
    exec(
        compile('def grab(n):\n    return grab(n - 1) if n else sys._getframe()\n', '/elsewhere/lib.py', 'exec'),
        library,
    )
    shown = ci_backend_watch.frames(library['grab'](10))
    assert shown[0].startswith('backend/tests/test_ci_backend_watch.py:')
    assert 'test_the_frames_name_the_app_code_that_called_the_library_running' in shown[0]
    assert shown[1] == '...'
    assert shown[2:] == ['/elsewhere/lib.py:2 grab: '] * 5


async def test_a_stall_the_thread_did_not_see_is_reported_when_its_heartbeat_fires(caplog):
    watchdog = ci_backend_watch.LoopWatchdog(asyncio.get_running_loop())  # not started: no thread
    watchdog.due = time.monotonic() - 0.4
    watchdog._beat()
    assert watchdog.timer is not None
    watchdog.timer.cancel()
    [line] = lines(caplog)
    assert line.startswith('event loop was ')
    assert line.endswith(' ms late (over before the watchdog thread looked)')
    assert float(line.split()[3]) >= 400


class Pool:
    def get_size(self):
        return 50

    def get_max_size(self):
        return 50

    def get_idle_size(self):
        return 0


async def test_a_slow_pool_connection_names_the_request_and_the_pool(caplog):
    async def slow(pool, timeout):
        await asyncio.sleep(0.3)
        return 'connection'

    async def fast(pool, timeout):
        return 'connection'

    token = ci_backend_watch.current_request.set('GET /api/auth/me')
    try:
        assert await ci_backend_watch.timed_acquire(fast)(Pool(), None) == 'connection'
        assert lines(caplog) == []
        assert await ci_backend_watch.timed_acquire(slow)(Pool(), None) == 'connection'
    finally:
        ci_backend_watch.current_request.reset(token)
    [line] = lines(caplog)
    assert line.startswith('pool connection waited ')
    assert line.endswith(' ms, for GET /api/auth/me: pool size 50 of 50, 0 idle when asked')


async def test_each_request_has_one_line_with_its_duration(caplog):
    caplog.set_level(logging.INFO, logger='ci')

    async def app(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 204, 'headers': []})
        await asyncio.sleep(0.05)
        await send({'type': 'http.response.body', 'body': b''})

    async def send(message):
        pass

    scope = {
        'type': 'http',
        'method': 'GET',
        'path': '/api/auth/me',
        'query_string': b'x=1',
        'http_version': '1.1',
        'client': ('127.0.0.1', 5000),
    }
    await ci_backend_watch.Watched(app)(scope, None, send)
    [line] = lines(caplog)
    assert line.startswith('127.0.0.1:5000 "GET /api/auth/me?x=1 HTTP/1.1" 204 ')
    assert float(line.split()[-2]) >= 50


async def test_the_lifespan_runs_the_watch_and_leaves_nothing_behind():
    seen = {}

    async def app(scope, receive, send):
        seen['acquire'] = asyncpg.pool.Pool._acquire
        seen['watchdog'] = any(thread.name == 'ci-loop-watchdog' for thread in threading.enumerate())
        seen['collectors'] = len(collectors())

    await ci_backend_watch.Watched(app)({'type': 'lifespan'}, None, None)
    assert seen['acquire'] is not ORIGINAL_ACQUIRE
    assert seen['watchdog']
    assert seen['collectors'] == 1
    assert asyncpg.pool.Pool._acquire is ORIGINAL_ACQUIRE
    assert not any(thread.name == 'ci-loop-watchdog' for thread in threading.enumerate())
    assert collectors() == []
