"""What the computing processes run in test_image_metrics_short_of_time_build.py, in place of the SDK's two steps. The
picture that misbehaves is the LONG one; every other is computed by the SDK's own step.

They are module-level functions of this small module, so a computing process unpickles them by importing only this
module, the SDK and Pillow, and not the test's own module, which imports the whole app. A test gives them their first
arguments with functools.partial."""

import io
import os
import signal
import time

from fridge import image_metrics_compute
from PIL import Image

LONG = (27, 11)
# How long a step here waits when nothing ends it: only so that nothing is left waiting for ever.
CEILING = 120.0


def size(source: str | bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(source) if isinstance(source, bytes) else source) as image:
        return image.size


def _wait(how: str) -> None:
    """Uses no processor time: stopped (until it is killed), or asleep."""
    if how == 'stops':
        os.kill(os.getpid(), signal.SIGSTOP)
    else:
        time.sleep(CEILING)


def compute_waits(how: str, source: bytes):
    """compute_step: the LONG picture's computing waits."""
    if size(source) == LONG:
        _wait(how)
    return image_metrics_compute.compute(source)


def alone_waits(how: str, answer, step: str, source: bytes) -> None:
    """alone_step: the same, in a process of its own."""
    if step == 'compute' and size(source) == LONG:
        image_metrics_compute.start()
        _wait(how)
    image_metrics_compute.alone(answer, step, source)


def alone_ends_at_the_gate(
    gate: str,
    ending: str,
    answer,
    step: str,
    source: str | bytes,
    fault: str | None = None,
) -> None:
    """alone_step, or the server's `alone` (whose `fault` it passes over): the LONG picture's computing waits until the
    file `gate` is there, then ends by itself: it 'answers', is 'killed' (as the out-of-memory killer kills) or
    'crashes'."""
    if step == 'compute' and size(source) == LONG:
        ends = time.monotonic() + CEILING
        while not os.path.exists(gate) and time.monotonic() < ends:
            time.sleep(0.01)
        if ending == 'killed':
            os.kill(os.getpid(), signal.SIGKILL)
        elif ending == 'crashes':
            os._exit(70)
    image_metrics_compute.alone(answer, step, source)
