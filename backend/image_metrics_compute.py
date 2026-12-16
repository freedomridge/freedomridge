"""The image metrics job's computing processes (backend/image_metrics.py). What each computes, and how each starts, is
the SDK's (fridge.image_metrics_compute), so that a compute worker computes as the server does (contract g14b, 5.6).
Each function here imports it when called: importing fridge loads the whole SDK, which the API and the job runner do
not load otherwise.

A test may put a fault into one file's computing (tests/image_metrics_seams.py): the runner passes it to `compute`,
which acts it out before it decodes. In the app none is ever passed."""

import os
import signal
import time

# Why a file was not read: the SDK's four names (fridge.image_metrics_compute), the same here, so that the runner
# reads them without loading the SDK.
UNIDENTIFIED, UNDECODABLE, MISSING, REFUSED = 'unidentified', 'undecodable', 'missing', 'refused'


def start() -> None:
    """Each process's start: the lowest CPU priority first, so that the SDK is loaded at it too, then the SDK's own
    start (the lowest CPU priority, Pillow's size guard off, the SDK loaded)."""
    try:
        os.nice(19)
    except OSError:  # a platform without it: the priority stays as it is
        pass
    import fridge.image_metrics_compute

    fridge.image_metrics_compute.start()


def header(source: str | bytes) -> tuple[str, object]:
    """The SDK's header (fridge.image_metrics_compute): ('ok', (width, height)) from the image's header, nothing
    decoded."""
    import fridge.image_metrics_compute

    return fridge.image_metrics_compute.header(source)


def _act_out(fault: str) -> None:
    """A test's fault (tests/image_metrics_seams.py): this process killed as the out-of-memory killer kills, a
    MemoryError, a crash (a non-zero exit, no signal from outside), or a computing that never ends."""
    if fault == 'kill':
        os.kill(os.getpid(), signal.SIGKILL)
    elif fault == 'crash':
        os._exit(70)
    elif fault == 'memory':
        raise MemoryError('a fault put in by a test')
    elif fault == 'hang':
        while True:
            time.sleep(3600)


def compute(source: str | bytes, fault: str | None = None) -> tuple[str, object]:
    """The SDK's compute (fridge.image_metrics_compute), a test's fault acted out before it: ('ok', the eight numbers)
    of the decoded image, as compute_image_metrics gives them."""
    import fridge.image_metrics_compute

    if fault is not None:
        _act_out(fault)
    return fridge.image_metrics_compute.compute(source)


def alone(answer, step: str, source: str | bytes, fault: str | None = None) -> None:
    """One step ('header' or 'compute') of one suspect, in this process alone: its answer is sent on the connection
    `answer`, a MemoryError as ('memory', None). A kill or a crash ends the process before it answers. It is the SDK's
    `alone` with a test's fault passed on to `compute`, where a MemoryError it raises is answered as the SDK answers
    one."""
    start()
    try:
        result = header(source) if step == 'header' else compute(source, fault)
    except MemoryError:
        result = ('memory', None)
    answer.send(result)
    answer.close()
