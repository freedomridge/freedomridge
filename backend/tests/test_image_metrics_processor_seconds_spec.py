"""Image metrics, contract g42, rule 10: the one reading everything else rests on, `processor_seconds(pid)`, the
seconds of processor time a process's main thread has used, or None where there is no reading; and
`can_read_processor_seconds()`, whether this platform gives it. Each side has both, of the same meaning: the compute
worker in `fridge.image_metrics_compute`, the server in `backend.image_metrics_compute`; every test here holds for
each. Written from the contract, not from the code.

A process of the test's own uses a known AMOUNT of its own time, by its own clock, says how much, and stops itself: no
share of a processor is judged, so the machine's load changes nothing. It needs no database."""

import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any, Callable, Iterator

import fridge.image_metrics_compute
import pytest

import backend.image_metrics_compute

pytestmark = pytest.mark.skipif(
    not Path(f'/proc/{os.getpid()}/task/{os.getpid()}/stat').exists(),
    reason='This platform has no /proc: it gives no reading of a process (rule 9)',
)

SIDES = (fridge.image_metrics_compute, backend.image_metrics_compute)
CEILING_SECONDS = 60.0
# What each child runs: it uses the time, says what its main thread used by its own clock, and stops.
SPIN = """
import os, signal, threading, time

def spin(clock, seconds):
    while clock() < seconds:
        pass

{work}
print(repr(time.thread_time()), repr(time.process_time()), flush=True)
os.kill(os.getpid(), signal.SIGSTOP)
"""
MAIN_THREAD = 'spin(time.process_time, 1.05)'
ANOTHER_THREAD = """
other = threading.Thread(target=spin, args=(time.thread_time, 1.05))
other.start()
other.join()
"""


def named(module: Any, name: str) -> Any:
    """What the contract names on one side's module; it does not exist before the change."""
    found = getattr(module, name, None)
    assert found is not None, f'{module.__name__}.{name} is not there: there is no reading'
    return found


@pytest.fixture(params=SIDES, ids=['the_workers', 'the_servers'])
def reading(request: Any) -> Callable[[str], Any]:
    """The contract's functions of one side, by name."""
    return partial(named, request.param)


@contextmanager
def stopped_child(work: str) -> Iterator[tuple[int, float, float]]:
    """A process that has done `work` and stopped itself: (its id, the seconds its main thread used, those all its
    threads used, both by its own clocks). Ended with SIGKILL, which ends a stopped one, however the block ends, and
    at the ceiling at the latest."""
    child = subprocess.Popen([sys.executable, '-c', SPIN.format(work=work)], stdout=subprocess.PIPE, text=True)
    last = threading.Timer(CEILING_SECONDS, child.kill)
    last.daemon = True
    last.start()
    try:
        assert child.stdout is not None
        main, every = (float(text) for text in child.stdout.readline().split())
        _, status = os.waitpid(child.pid, os.WUNTRACED)  # until it has stopped, or ended
        assert os.WIFSTOPPED(status) and os.WSTOPSIG(status) == signal.SIGSTOP, status
        yield child.pid, main, every
    finally:
        last.cancel()
        child.kill()
        child.wait(CEILING_SECONDS)
        if child.stdout is not None:
            child.stdout.close()


def test_rule_10_the_reading_is_what_the_process_used_and_does_not_grow_while_it_is_stopped(reading):
    """A process spins until its own process_time passes 1 second, says so, and is stopped: the reading is at least
    that second, and what its main thread's own clock said. It is the same after this test has used a fifth of a second
    of its own processor time meanwhile."""
    with stopped_child(MAIN_THREAD) as (pid, main, _):
        first = reading('processor_seconds')(pid)
        assert first is not None and first >= 1.0, first
        assert abs(first - main) <= 0.1, (first, main)
        until = time.process_time() + 0.2
        while time.process_time() < until:
            pass
        assert reading('processor_seconds')(pid) == first


def test_rule_10_the_reading_is_the_main_threads_alone(reading):
    """Another thread of the process uses the second while the main one waits for it: the reading is the little the
    main thread used, not the process's whole time (a computing process's libraries start threads that spin)."""
    with stopped_child(ANOTHER_THREAD) as (pid, main, every):
        assert every >= 1.0 and main < 0.5, (main, every)
        found = reading('processor_seconds')(pid)
        assert found is not None and abs(found - main) <= 0.1, (found, main, every)


def test_rule_10_there_is_no_reading_of_a_process_that_does_not_exist(reading):
    child = subprocess.Popen([sys.executable, '-c', ''])
    child.wait(CEILING_SECONDS)
    assert reading('processor_seconds')(child.pid) is None


def test_rule_10_this_platform_gives_the_reading_asked_of_the_callers_own_process(reading):
    """With /proc there, `can_read_processor_seconds()` is true, and there is a reading of this very process."""
    assert reading('can_read_processor_seconds')() is True
    own = reading('processor_seconds')(os.getpid())
    assert own is not None and own > 0, own


def test_rule_10_the_two_sides_give_the_same_reading_and_judge_by_the_same_share():
    """The worker's and the server's are two functions of one meaning, held together here. The server's reading of this
    very process lies between two of the worker's, taken just before and just after it: whatever the process uses
    meanwhile is between them, so nothing else is allowed but the kernel's grain, one clock tick each of user and
    system time. `USED_SHARE`, the share of its limit from which an image used its time (rule 1), is three quarters on
    both."""
    workers, servers = (named(module, 'processor_seconds') for module in SIDES)
    before, between, after = workers(os.getpid()), servers(os.getpid()), workers(os.getpid())
    grain = 2 / os.sysconf('SC_CLK_TCK')
    assert before - grain <= between <= after + grain, (before, between, after)
    assert [named(module, 'USED_SHARE') for module in SIDES] == [0.75, 0.75]
