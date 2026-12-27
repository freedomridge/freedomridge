"""The reading that tells an image that is too large for time from one that ran out of time on a busy machine
(`processor_seconds`: the processor time a process's main thread has used), in the SDK's module, which the compute
worker uses, and in the backend's, which the job runner uses. It is tested by known amounts of processor time, never by
a share of a processor, so the machine's load decides nothing."""

import inspect
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fridge import image_metrics_compute as sdk

import backend.image_metrics_compute as server

ROOT = Path(__file__).resolve().parents[2]
CEILING = 60.0  # for one thing awaited here, only to fail clearly
NO_PROCESS = 2**22 + 1  # over the highest process id Linux gives
TICKS = 0.03  # the reading counts in hundredths of a second, user mode and kernel each rounded down

# A process that uses its processor time in its main thread (`main`) or in another one (`other`), says what the main
# thread and what the whole process used, and waits.
USES_ITS_TIME = """
import sys, threading, time

def spin(seconds):
    while time.thread_time() < seconds:
        pass

if sys.argv[1] == 'main':
    spin(1.0)
else:
    thread = threading.Thread(target=spin, args=(1.0,))
    thread.start()
    thread.join()
print(time.thread_time(), time.process_time(), flush=True)
time.sleep(600)
"""


@pytest.fixture
def started():
    """`started(*arguments)`: a Python process; each is ended (SIGKILL ends a stopped one too) whatever the test did."""
    processes: list[subprocess.Popen] = []

    def start(*arguments: str) -> subprocess.Popen:
        process = subprocess.Popen([sys.executable, *arguments], stdout=subprocess.PIPE, text=True)
        processes.append(process)
        return process

    yield start
    for process in processes:
        process.kill()
        process.communicate(timeout=CEILING)


def said(process: subprocess.Popen) -> tuple[float, float]:
    assert process.stdout is not None
    ready, _, _ = select.select([process.stdout], [], [], CEILING)
    assert ready, 'the process said nothing'
    main, whole = process.stdout.readline().split()
    return float(main), float(whole)


def stopped(process: subprocess.Popen) -> None:
    os.kill(process.pid, signal.SIGSTOP)
    ends = time.monotonic() + CEILING
    while time.monotonic() < ends:
        with open(f'/proc/{process.pid}/stat') as stat:
            if stat.read().rpartition(')')[2].split()[0] == 'T':
                return
        time.sleep(0.01)
    raise AssertionError('the process did not stop')


def test_the_reading_is_the_processor_time_used_and_does_not_grow_while_the_process_is_stopped(started):
    process = started('-c', USES_ITS_TIME, 'main')
    main, _ = said(process)
    stopped(process)
    used = sdk.processor_seconds(process.pid)
    assert used is not None and main >= 1.0
    assert used >= main - TICKS
    ends = time.thread_time() + 0.2  # this process goes on, that one does not
    while time.thread_time() < ends:
        pass
    assert sdk.processor_seconds(process.pid) == used
    assert server.processor_seconds(process.pid) == used  # the two modules read alike


def test_the_reading_is_the_main_threads_alone(started):
    """The numeric library's threads use seconds as a computing process starts, before it computes anything."""
    process = started('-c', USES_ITS_TIME, 'other')
    main, whole = said(process)
    used = sdk.processor_seconds(process.pid)
    assert used is not None and whole >= 1.0
    assert main - TICKS <= used < 1.0


def test_there_is_no_reading_of_a_process_that_has_ended_or_never_was(started):
    process = started('-c', '')
    os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)  # it has ended, and its entry is still there
    assert os.path.exists(f'/proc/{process.pid}/task/{process.pid}/stat')
    assert sdk.processor_seconds(process.pid) is None
    process.wait(CEILING)
    assert sdk.processor_seconds(process.pid) is None
    assert sdk.processor_seconds(NO_PROCESS) is None and sdk.processor_seconds(None) is None


@pytest.mark.parametrize('module', [sdk, server], ids=['sdk', 'server'])
def test_whether_the_platform_gives_the_reading_is_asked_of_the_callers_own_process(monkeypatch, module):
    assert module.can_read_processor_seconds()
    asked = []

    def no_proc(path, *_):
        asked.append(path)
        raise FileNotFoundError(path)

    monkeypatch.setattr(module, 'open', no_proc, raising=False)  # as on a platform without /proc
    assert not module.can_read_processor_seconds()
    assert asked == [f'/proc/{os.getpid()}/task/{os.getpid()}/stat']
    assert module.processor_seconds(os.getpid()) is None


@pytest.mark.parametrize(
    'used, its_time',
    [(110.0, True), (82.5, True), (82.49, False), (1.4, False), (0.0, False), (None, True)],
)
def test_three_quarters_of_the_limit_is_the_time_used_and_so_is_a_time_nobody_can_read(used, its_time):
    assert sdk.used_its_time(used, 110.0) is its_time
    assert server.used_its_time(used, 110.0) is its_time


def test_the_servers_reading_is_the_sdks_and_does_not_load_the_sdk():
    """The job runner judges by it and does not load the SDK, so its module holds a copy: the two are kept alike."""
    assert server.USED_SHARE == sdk.USED_SHARE == 0.75
    for name in ('_main_thread_seconds', 'processor_seconds', 'can_read_processor_seconds', 'used_its_time'):
        assert inspect.getsource(getattr(server, name)) == inspect.getsource(getattr(sdk, name)), name
    script = (
        'import os, sys\n'
        'from backend import image_metrics_compute as compute\n'
        'assert compute.can_read_processor_seconds()\n'
        'assert not compute.used_its_time(compute.processor_seconds(os.getpid()), 1000.0)\n'
        "print(sorted(name for name in sys.modules if name.split('.')[0] == 'fridge'))\n"
    )
    ran = subprocess.run([sys.executable, '-c', script], cwd=ROOT, capture_output=True, text=True, timeout=CEILING)
    assert (ran.returncode, ran.stdout.strip()) == (0, '[]'), ran.stderr
