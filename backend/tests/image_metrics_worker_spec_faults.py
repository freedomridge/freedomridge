"""Stand-ins for the SDK worker's two computing steps (contract g14b, 17.4: `fridge.image_metrics_worker.compute_step`
and `alone_step`, the SDK's `fridge.image_metrics_compute.compute` and `alone` by default, looked up in the worker's
parent process each time a computing is handed to a process). Each acts out one fault on the image that carries
DOOMED in its bytes (or in its file), and hands every other image to the SDK's own step.

They are module-level functions of this small module, so a computing process unpickles them by importing only this
module and the SDK (the spec helpers, image_metrics_worker_spec_helpers.py, re-export them; that module imports the
whole app, which every computing process would otherwise import too).

- `*_killed`: the process ends by SIGKILL, which the worker did not send (as the out-of-memory killer ends one);
- `*_exiting`: the process exits by itself, non-zero, no signal (as a decoder's crash or abort ends one);
- `*_memory_error`: a MemoryError is raised while computing, the process left alive;
- `*_hanging`: the computing never ends (an image past the longest one image may take).

An `alone` stand-in runs the SDK's own `alone` with the SDK's `compute` replaced in that process alone, so the step's
own protocol (how it answers, and a MemoryError answered as one) stays the SDK's.
"""

import importlib
import os
import signal
import time
from typing import Any

# The bytes that mark the doomed image (a PNG text chunk carries them; Pillow passes over it).
DOOMED = b'g14b-spec-doomed'


def _doomed(values: tuple[Any, ...]) -> bool:
    for value in values:
        if isinstance(value, (bytes, bytearray, memoryview)) and DOOMED in bytes(value):
            return True
        if isinstance(value, str) and os.path.isfile(value):
            with open(value, 'rb') as file:
                if DOOMED in file.read():
                    return True
    return False


def _act(fault: str) -> None:
    if fault == 'kill':
        os.kill(os.getpid(), signal.SIGKILL)
    elif fault == 'exit':
        os._exit(70)
    elif fault == 'memory':
        raise MemoryError('a memory error put in by the g14b spec tests')
    while True:  # 'hang'
        time.sleep(3600)


def _sdk() -> Any:
    """The SDK's own computing steps (contract g14b, 5.6: moved there from the backend)."""
    return importlib.import_module('fridge.image_metrics_compute')


def _compute(fault: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    image_metrics_compute = _sdk()
    if _doomed(args) or _doomed(tuple(kwargs.values())):
        _act(fault)
    return image_metrics_compute.compute(*args, **kwargs)


def _alone(fault: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    image_metrics_compute = _sdk()
    original = image_metrics_compute.compute

    def compute(*inner: Any, **named: Any) -> Any:
        if _doomed(inner) or _doomed(tuple(named.values())):
            _act(fault)
        return original(*inner, **named)

    setattr(image_metrics_compute, 'compute', compute)  # this process serves this one step alone
    return image_metrics_compute.alone(*args, **kwargs)


def compute_killed(*args: Any, **kwargs: Any) -> Any:
    return _compute('kill', args, kwargs)


def alone_killed(*args: Any, **kwargs: Any) -> Any:
    return _alone('kill', args, kwargs)


def compute_exiting(*args: Any, **kwargs: Any) -> Any:
    return _compute('exit', args, kwargs)


def alone_exiting(*args: Any, **kwargs: Any) -> Any:
    return _alone('exit', args, kwargs)


def compute_memory_error(*args: Any, **kwargs: Any) -> Any:
    return _compute('memory', args, kwargs)


def alone_memory_error(*args: Any, **kwargs: Any) -> Any:
    return _alone('memory', args, kwargs)


def compute_hanging(*args: Any, **kwargs: Any) -> Any:
    return _compute('hang', args, kwargs)


def alone_hanging(*args: Any, **kwargs: Any) -> Any:
    return _alone('hang', args, kwargs)
