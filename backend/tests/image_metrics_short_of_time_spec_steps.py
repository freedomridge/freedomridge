"""Stand-ins for the computing steps of the image metrics job, for the spec tests of "too large for time only when the
computing used the time" (contract g42): the server's three (`backend.image_metrics_compute.header`, `compute` and
`alone`) and the compute worker's two (`fridge.image_metrics_worker.compute_step` and `alone_step`).

A picture may carry a plan in a text chunk (`Held.picture` in image_metrics_short_of_time_spec_helpers.py writes it;
Pillow passes over it): what its header step and its computing do in each place. A picture without a plan, and a
computing its plan says nothing of, take the product's own step. A planned header answers at once from the plan's size,
without loading the SDK, so that a limit of a few seconds holds the computing the test is about and not a process's
start.

What a step may do instead of computing:
- `stopped`: the process stops itself (SIGSTOP), as a debugger or a frozen container stops one: it uses nothing;
- `asleep`: it sleeps without end, as one that waits for a dead disk;
- `killed`: it ends by SIGKILL, as the out-of-memory killer ends one (in a pool: the quick way to a step alone);
- `answers`: it answers the picture's numbers (the plan's) at once;
- `answers_when_let_go`, `exits_when_let_go`: it waits until the test lets it go (`Held.let_go`), then answers the
  picture's numbers, or ends by itself with a non-zero exit, as a decoder's crash ends one.

Each step of a planned picture first writes down that it began, with its process id (`Held.began`), so that the test
counts the tries and ends every process it stopped.

They are module-level functions of this small module, so a computing process unpickles them by importing only this
module: neither the test's own module nor the SDK, whose import takes longer than the steps."""

import json
import os
import signal
import time
from pathlib import Path
from typing import Any, Callable, Optional

MARK, END = b'g42-spec-plan:', b':g42-spec-end'
# How long a step waits to be let go before it gives up: past every test's own ceiling.
LET_GO_SECONDS = 600.0


def marked(plan: dict[str, Any]) -> str:
    """The text that carries `plan` in a picture."""
    return f'{MARK.decode()}{json.dumps(plan)}{END.decode()}'


def plan_of(source: Any) -> Optional[dict[str, Any]]:
    """The plan a picture carries, from its bytes or its file; None without one."""
    if isinstance(source, str):
        try:
            source = Path(source).read_bytes()
        except OSError:  # the product's own step says what a missing file is
            return None
    begins = source.find(MARK)
    if begins < 0:
        return None
    return json.loads(source[begins + len(MARK) : source.index(END, begins)])


def started_at(pid: int) -> Optional[int]:
    """When the process started, in the kernel's ticks: with its id, it names one process and never a later one of the
    same id. None where /proc does not say (no such process, or a platform without it)."""
    try:
        return int(Path(f'/proc/{pid}/stat').read_text().rpartition(')')[2].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def let_go_path(folder: str, name: str) -> Path:
    return Path(folder, f'let-go-{name}')


def _wait_to_be_let_go(plan: dict[str, Any]) -> None:
    ends = time.monotonic() + LET_GO_SECONDS
    while not let_go_path(plan['folder'], plan['name']).exists():
        if time.monotonic() >= ends:
            os._exit(71)
        time.sleep(0.005)


def _step(plan: dict[str, Any], place: str, step: str, own: Callable[[], Any]) -> Any:
    """What the plan says of this step in this place, written down first; `own()` where it says nothing."""
    action = plan['steps'].get(f'{place}_{step}')
    pid = os.getpid()
    began = {
        'name': plan['name'],
        'place': place,
        'step': step,
        'action': action,
        'pid': pid,
        'started': started_at(pid),
        'at': time.monotonic(),
    }
    folder, written = Path(plan['folder']), f'{time.monotonic_ns()}-{pid}'
    (folder / f'.{written}').write_text(json.dumps(began))
    (folder / f'.{written}').rename(folder / f'{written}.json')
    if action is None:
        return own()
    if action == 'killed':
        os.kill(pid, signal.SIGKILL)
    if action.endswith('_when_let_go'):
        _wait_to_be_let_go(plan)
    if action.startswith('exits'):
        os._exit(70)
    if action.startswith('answers'):
        return 'ok', plan['values']
    while True:
        if action == 'stopped':
            os.kill(pid, signal.SIGSTOP)  # sent on by someone, it stops again
        else:
            assert action in ('asleep', 'killed'), action
            time.sleep(3600)


def _header(plan: dict[str, Any]) -> Any:
    return 'ok', tuple(plan['size'])


def _alone(plan: dict[str, Any], place: str, answer: Any, step: str, own: Callable[[], None]) -> None:
    """A step in a process of its own: its answer sent on `answer`, or the product's own step in its place."""
    computed = _step(plan, place, step, lambda: _header(plan) if step == 'header' else None)
    if computed is None:
        own()
        return
    answer.send(computed)
    answer.close()


# --- The server's -------------------------------------------------------------------------------------------------


def server_header(source: Any) -> Any:
    from backend import image_metrics_compute

    plan = plan_of(source)
    if plan is None:
        return image_metrics_compute.header(source)
    return _step(plan, 'server_pool', 'header', lambda: _header(plan))


def server_compute(source: Any, *rest: Any) -> Any:
    from backend import image_metrics_compute

    plan = plan_of(source)
    if plan is None:
        return image_metrics_compute.compute(source, *rest)
    return _step(plan, 'server_pool', 'compute', lambda: image_metrics_compute.compute(source, *rest))


def server_alone(answer: Any, step: str, source: Any, *rest: Any) -> None:
    from backend import image_metrics_compute

    plan = plan_of(source)
    if plan is None:
        image_metrics_compute.alone(answer, step, source, *rest)
        return
    _alone(
        plan,
        'server_alone',
        answer,
        step,
        lambda: image_metrics_compute.alone(answer, step, source, *rest),
    )


# --- The compute worker's -----------------------------------------------------------------------------------------


def worker_compute(source: Any) -> Any:
    def own() -> Any:
        from fridge import image_metrics_compute

        return image_metrics_compute.compute(source)

    plan = plan_of(source)
    return own() if plan is None else _step(plan, 'worker_pool', 'compute', own)


def worker_alone(answer: Any, step: str, source: Any) -> None:
    def own() -> None:
        from fridge import image_metrics_compute

        image_metrics_compute.alone(answer, step, source)

    plan = plan_of(source)
    if plan is None:
        own()
    else:
        _alone(plan, 'worker_alone', answer, step, own)


def here(folder: str, count: int, seconds: float) -> int:
    """Run in `count` of the compute worker's computing processes at once: this one says it is here (a file named by
    its process id in `folder`) and waits until all `count` are, at most `seconds`, so each runs in a process of its
    own, started and with this module loaded before a picture's time counts. Its process id."""
    Path(folder, str(os.getpid())).touch()
    ends = time.monotonic() + seconds
    while len(os.listdir(folder)) < count:
        if time.monotonic() >= ends:
            raise AssertionError(f'{len(os.listdir(folder))} of {count} processes started in {seconds:g} s')
        time.sleep(0.01)
    return os.getpid()
