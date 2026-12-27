"""The image metrics job's computing processes (backend/image_metrics.py): each reads an image's header or decodes it
and computes its eight numbers with the SDK's own function (fridge.compute_image_metrics), at the lowest CPU priority,
so the page and the job runner's own work come first.

Pillow's guard against oversized images (Image.MAX_IMAGE_PIXELS) is switched off here, and only here: these processes
serve nothing else, and the job judges an image's size itself before it is decoded, against its memory budget and
then against what the guard would refuse (contract g14, 9.3). A file is given as a local path or as the bytes read
from storage. Each call answers with a pair: ('ok', value) or ('error', why), why being one of the names below.

A suspect (contract 10.7: a sample computed when a computing process was lost, or when a unit reached its deadline) is
computed by `alone`, in a process of its own that serves that one step, so the runner reads how the process ended: a
MemoryError is answered as ('memory', None), and a kill or a crash ends the process without an answer.

An image has a limit on the clock, and these processes run at the lowest priority, so on a busy machine a small image
can reach it having computed almost nothing. Whoever ends a process at its limit reads the processor time it used
(`processor_seconds`) just before: the image is too large for time only where its computing used the time
(`used_its_time`)."""

import io
import math
import os

# Why a file was not read here: Pillow does not know it as an image; it could not be decoded; it is not there (any
# more); the system refused to open it.
UNIDENTIFIED, UNDECODABLE, MISSING, REFUSED = 'unidentified', 'undecodable', 'missing', 'refused'
# The part of an image's limit its computing must have had on a processor for the image to be too large for time. A
# computing with a processor of its own has nearly all of it; beside one other process of its own priority, half.
USED_SHARE = 0.75


def start() -> None:
    """Each process's start: the lowest CPU priority, Pillow's size guard off, the SDK loaded."""
    try:
        os.nice(19)
    except (OSError, AttributeError):  # a platform without it (Windows has no os.nice): the priority stays as it is
        pass
    from PIL import Image

    Image.MAX_IMAGE_PIXELS = None
    import fridge.core.dataset  # noqa: F401  (loaded once, not on the first image)


def _main_thread_seconds(pid: int | None) -> float | None:
    """The reading itself, which both functions below use, so that a stand-in for one leaves the other as it is."""
    try:
        with open(f'/proc/{pid}/task/{pid}/stat', 'rb') as stat:
            fields = stat.read().rpartition(b')')[2].split()  # after the process's name, which may hold spaces
        if fields[0] in (b'Z', b'X'):  # ended, and not yet waited for
            return None
        return (int(fields[11]) + int(fields[12])) / os.sysconf('SC_CLK_TCK')  # in user mode and in the kernel
    except (OSError, ValueError, IndexError):
        return None


def processor_seconds(pid: int | None) -> float | None:
    """The seconds of processor time the main thread of the process `pid` has used (Linux), or None where there is no
    reading: the process has ended, or the platform gives none (`can_read_processor_seconds`). The main thread's,
    which does the computing, and not the whole process's: the numeric library's own threads, one a CPU, use seconds
    as a process starts."""
    return _main_thread_seconds(pid)


def can_read_processor_seconds() -> bool:
    """Whether this platform gives `processor_seconds`, asked of the caller's own process."""
    return _main_thread_seconds(os.getpid()) is not None


def used_its_time(used: float | None, limit: float) -> bool:
    """Whether an image ended at its `limit` (seconds of clock) is too large for time, its computing having `used` that
    much processor time; without a reading (None: a platform that gives none) it is."""
    return used is None or used >= USED_SHARE * limit


def _file(source: str | bytes):
    return io.BytesIO(source) if isinstance(source, bytes) else source


def _why(error: BaseException) -> str:
    from PIL import UnidentifiedImageError

    if isinstance(error, UnidentifiedImageError):
        return UNIDENTIFIED
    if isinstance(error, FileNotFoundError):
        return MISSING
    if isinstance(error, PermissionError):
        return REFUSED
    return UNDECODABLE


def header(source: str | bytes) -> tuple[str, object]:
    """('ok', (width, height)) from the image's header, nothing decoded."""
    from PIL import Image

    try:
        with Image.open(_file(source)) as image:
            return 'ok', image.size
    except MemoryError:  # the job's to deal with, not the file's
        raise
    except Exception as error:  # Pillow raises many kinds for a file that is no image it reads
        return 'error', _why(error)


def compute(source: str | bytes) -> tuple[str, object]:
    """('ok', the eight numbers) of the decoded image, as compute_image_metrics gives them."""
    from PIL import Image

    from fridge.core.dataset import compute_image_metrics

    try:
        with Image.open(_file(source)) as image:
            image.load()
            values = compute_image_metrics(image)
    except MemoryError:  # the job's to deal with, not the file's
        raise
    except Exception as error:  # a truncated or corrupt file, which Pillow opened by its header
        return 'error', _why(error)
    if not all(math.isfinite(value) for value in values.values()):
        return 'error', UNDECODABLE
    return 'ok', values


def alone(answer, step: str, source: str | bytes) -> None:
    """One step ('header' or 'compute') of one suspect, in this process alone: its answer is sent on the connection
    `answer`, a MemoryError as ('memory', None). A kill or a crash ends the process before it answers."""
    start()
    try:
        result = header(source) if step == 'header' else compute(source)
    except MemoryError:
        result = ('memory', None)
    answer.send(result)
    answer.close()
