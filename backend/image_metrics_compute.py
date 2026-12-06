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

A test may put a fault into one file's computing (tests/image_metrics_seams.py): the runner passes it to `compute`,
which acts it out before it decodes. In the app none is ever passed."""

import io
import math
import os
import signal
import time

# Why a file was not read here: Pillow does not know it as an image; it could not be decoded; it is not there (any
# more); the system refused to open it.
UNIDENTIFIED, UNDECODABLE, MISSING, REFUSED = 'unidentified', 'undecodable', 'missing', 'refused'


def start() -> None:
    """Each process's start: the lowest CPU priority, Pillow's size guard off, the SDK loaded."""
    try:
        os.nice(19)
    except OSError:  # a platform without it: the priority stays as it is
        pass
    from PIL import Image

    Image.MAX_IMAGE_PIXELS = None
    import fridge.core.dataset  # noqa: F401  (loaded once, not on the first image)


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
    """('ok', the eight numbers) of the decoded image, as compute_image_metrics gives them."""
    from fridge.core.dataset import compute_image_metrics
    from PIL import Image

    if fault is not None:
        _act_out(fault)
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


def alone(answer, step: str, source: str | bytes, fault: str | None = None) -> None:
    """One step ('header' or 'compute') of one suspect, in this process alone: its answer is sent on the connection
    `answer`, a MemoryError as ('memory', None). A kill or a crash ends the process before it answers."""
    start()
    try:
        result = header(source) if step == 'header' else compute(source, fault)
    except MemoryError:
        result = ('memory', None)
    answer.send(result)
    answer.close()
