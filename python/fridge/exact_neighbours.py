"""Each left-out point's nearest fitted points, found by an exact search on the graphics card.

A sampled fit projects the points it left out through the fitted UMAP, whose first step asks pynndescent's index for
each point's nearest fitted points. On a large index that search can cost more than comparing the point with every
fitted vector: measured 2026-12-23 on 2.2 million fitted points of 512 numbers, the index took 29 to 258 ms a point
(147 ms on all 32 threads, the SDK's way) and the comparison on a graphics card 0.57 ms. So where a card is there,
the comparison is made on it, and UMAP's projection is handed its answer in place of the index's. Without a card,
or when the card has no memory to give, the index answers as before.

Cosine only, which is the only metric the SDK fits UMAP with.
"""

import contextlib
import contextvars
import importlib
import sys
import warnings
from typing import Any, Iterator, Optional, Tuple

import numpy as np

# The share of the card's free memory the search takes, and the most it takes however much is free: a training may
# be running on the same card.
FREE_SHARE = 0.5
MOST_BYTES = 6 << 30
# Below this the search would crawl through the fitted vectors a few thousand rows at a time: the index is asked.
LEAST_BYTES = 256 << 20


def card() -> Optional[str]:
    """The device to search on, or None: no torch, or no graphics card it can use. A torch that is installed and
    breaks while loading (a library missing on the machine is often an OSError, not an ImportError) is no card
    either, and said: the run it is asked in has fitted for a long time already and must not fail here."""
    if sys.platform == 'darwin':
        # No CUDA there, and torch beside UMAP's own libraries loads a second OpenMP, a known way to crash on it.
        return None
    try:
        torch = importlib.import_module('torch')
        return 'cuda' if torch.cuda.is_available() else None
    except ImportError:
        return None
    except Exception as error:  # noqa: BLE001 (whatever a broken install raises: it is said, and the index answers)
        message = f'PyTorch could not be loaded ({type(error).__name__}: {error}): the projection searches by the index'
        print(f'  Warning: {message}', flush=True)
        warnings.warn(message, stacklevel=2)
        return None


def _budget(device: str) -> int:
    """How many bytes the search may hold on `device` now."""
    import torch

    if not device.startswith('cuda'):
        return 1 << 30
    free, _ = torch.cuda.mem_get_info(device)
    # What torch keeps from the batch before is not counted as free by the card, and is just what the next batch
    # uses: without it a search that had worked would find too little free the second time and give up.
    free += torch.cuda.memory_reserved(device) - torch.cuda.memory_allocated(device)
    budget = min(int(free * FREE_SHARE), MOST_BYTES)
    if budget < LEAST_BYTES:
        raise RuntimeError(f'the graphics card has {free / (1 << 20):.0f} MB of memory free')
    return budget


def nearest(queries: Any, fitted: Any, k: int, device: str, budget: int) -> Tuple[np.ndarray, np.ndarray]:
    """Each query's `k` nearest rows of `fitted` by cosine distance, nearest first: (indices, distances), as
    pynndescent's `query` gives them. Exact: every query is compared with every fitted row.

    The fitted rows pass over `device` in parts, and each part is compared with a block of queries at a time, so that
    the queries, one part and one block of likenesses each take about a quarter of `budget` bytes."""
    import torch

    rows, width = fitted.shape
    assert rows >= k, f'{rows} fitted points for {k} neighbours'
    held = max(1, budget // 4 // (4 * width))  # queries on the device at once
    part = max(k, min(rows, budget // 4 // (4 * width)))  # fitted rows on the device at once
    block = max(1, budget // 4 // (4 * part))  # queries compared with a part at once

    def unit(array):
        moved = torch.as_tensor(np.ascontiguousarray(array), dtype=torch.float32).to(device)
        return moved / moved.norm(dim=1, keepdim=True).clamp_min(1e-12)

    indices = np.empty((len(queries), k), dtype=np.int64)
    distances = np.empty((len(queries), k), dtype=np.float32)
    for first in range(0, len(queries), held):
        asked = unit(queries[first : first + held])
        alike = torch.full((len(asked), k), -2.0, device=device)  # below any cosine
        found = torch.zeros((len(asked), k), dtype=torch.int64, device=device)
        for start in range(0, rows, part):
            these = unit(fitted[start : start + part])
            for row in range(0, len(asked), block):
                top = (asked[row : row + block] @ these.T).topk(min(k, len(these)), dim=1)
                both = torch.cat([alike[row : row + block], top.values], dim=1)
                where = torch.cat([found[row : row + block], top.indices + start], dim=1)
                best = both.topk(k, dim=1)
                alike[row : row + block] = best.values
                found[row : row + block] = where.gather(1, best.indices)
            del these
        indices[first : first + held] = found.cpu().numpy()
        distances[first : first + held] = (1 - alike).clamp_min(0).cpu().numpy()
    return indices, distances


class ExactNeighbours:
    """Stands in for a fitted UMAP's neighbour index (`_knn_search_index`) while left-out points are projected.
    UMAP's `transform` asks it `query(X, k, epsilon=...)` and reads `_angular_trees`; anything else is the index's.

    When the device fails (a card out of memory: a training may share it), it says why, once, in what the run prints
    and as a warning, and the index answers from there on: a fit that ran for half an hour is not failed by the card,
    and is not slowed without a word."""

    def __init__(self, fitted: Any, index: Any, device: str):
        self._fitted, self._index, self._device = fitted, index, device
        self._angular_trees = index._angular_trees
        self.gave_up: Optional[str] = None

    def query(self, X: Any, k: int, epsilon: float = 0.0) -> Tuple[Any, Any]:
        if self.gave_up is None:
            try:
                return nearest(X, self._fitted, k, self._device, _budget(self._device))
            except RuntimeError as error:  # torch's errors of a device, out of memory among them
                self.gave_up = ' '.join(str(error).split())[:300]
            # After the handler, not in it: there the error still holds the search's frame, and with it the very
            # tensors the card is to get back, so nothing would be given back until the projection had ended.
            message = (
                f'The exact neighbour search on {self._device} stopped ({self.gave_up}): the projection goes on '
                'with the index, which is much slower on a large fit'
            )
            print(f'  Warning: {message}', flush=True)
            warnings.warn(message, stacklevel=2)
            _let_go(self._device)
        return self._index.query(X, k, epsilon=epsilon)

    def __getattr__(self, name: str) -> Any:
        if name in ('_index', '_fitted', '_device'):  # not set yet (a copy being made): nothing to pass on to
            raise AttributeError(name)
        return getattr(self._index, name)


def _let_go(device: str) -> None:
    """Give the card back what a failed search still holds of it."""
    if device.startswith('cuda'):
        import torch

        torch.cuda.empty_cache()


# Set inside `by_the_index()`: a projection there asks for no card.
_by_the_index: contextvars.ContextVar[bool] = contextvars.ContextVar('fridge_projection_by_the_index', default=False)


@contextlib.contextmanager
def by_the_index() -> Iterator[None]:
    """Inside this block a projection searches by the index, card or no card: for a process whose memory allowance
    is reckoned for the fit alone, not for PyTorch and the card's libraries beside it (the scheduled re-fit's child,
    fridge/map_fit.py). Said around the call and not as an argument of it, so the call is what it always was."""
    token = _by_the_index.set(True)
    try:
        yield
    finally:
        _by_the_index.reset(token)


@contextlib.contextmanager
def searching_exactly(reducer: Any) -> Iterator[Optional[ExactNeighbours]]:
    """While inside, `reducer.transform` finds neighbours among the rows the reducer was fitted on by the exact
    search, when there is a card and the reducer has an index to stand in for (a small fit has none: UMAP compares
    exactly itself). The reducer has its own index back afterwards. Yields the stand-in, or None when the index is
    left to answer, which it is inside `by_the_index()` too."""
    index = getattr(reducer, '_knn_search_index', None)
    fitted = getattr(reducer, '_raw_data', None)  # the rows it was fitted on, in the order its index numbers them
    # The card is asked for last: a fit with no index to stand in for (PCA, a small UMAP) does not load torch at all.
    wanted = index is not None and fitted is not None and getattr(reducer, 'metric', None) == 'cosine'
    wanted = wanted and not _by_the_index.get()
    device = card() if wanted else None
    if device is None:
        yield None
        return
    stand_in = ExactNeighbours(fitted, index, device)
    reducer._knn_search_index = stand_in
    try:
        yield stand_in
    finally:
        reducer._knn_search_index = index
        _let_go(device)
