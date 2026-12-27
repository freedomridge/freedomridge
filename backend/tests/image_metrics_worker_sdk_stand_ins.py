"""The computing steps that test_image_metrics_worker_sdk_build.py's image past its time stands in, and the start of
the computing processes it runs in, made before the unit whose time counts (contract g14b, 5.3: an image that outlasts
the unit's `image_seconds`, in the pool and then alone, its computing having used the time, is too large for time).

They are module-level functions of this small module, so a computing process unpickles them by importing only this
module, the SDK and Pillow. The test's own module imports the whole app, which a computing process would otherwise
import on its first call of the stand-in, inside an image's time."""

import io
import os
import time
from pathlib import Path

from fridge import image_metrics_compute
from PIL import Image

# How long a 27x11 picture's computing lasts when nothing ends it: far past the unit's 2 seconds, and short enough that
# a worker that never ends it lets the test fail on its own assertion instead of hanging.
HANG_SECONDS = 60.0


def _size(source: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(source)) as image:
        return image.size


def hangs_27x11(source: bytes):
    """compute_step: a 27x11 picture's computing lasts HANG_SECONDS; any other picture's is the SDK's own."""
    if _size(source) == (27, 11):
        time.sleep(HANG_SECONDS)
    return image_metrics_compute.compute(source)


def alone_hangs_27x11(answer, step: str, source: bytes) -> None:
    """alone_step: the same, in a process of its own."""
    if step == 'compute' and _size(source) == (27, 11):
        time.sleep(HANG_SECONDS)
    image_metrics_compute.alone(answer, step, source)


def started(folder: str, count: int, source: bytes, seconds: float) -> int:
    """Run in `count` computing processes at once: this one says it is here (a file named by its process id in
    `folder`) and waits until all `count` are, at most `seconds`, so each runs in a process of its own; then it computes
    `source` by the stand-in, so its process has this module loaded and its first computing made. Its process id."""
    Path(folder, str(os.getpid())).touch()
    ends = time.monotonic() + seconds
    while len(os.listdir(folder)) < count:
        if time.monotonic() >= ends:
            raise AssertionError(f'{len(os.listdir(folder))} of {count} processes started in {seconds:g} s')
        time.sleep(0.01)
    status, _ = hangs_27x11(source)
    assert status == 'ok', status
    return os.getpid()
