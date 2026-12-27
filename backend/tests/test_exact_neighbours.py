"""A sampled fit projects the points it left out through the fitted UMAP. With a graphics card, each of those points'
nearest fitted points are found by an exact search on the card (python/fridge/exact_neighbours.py) and UMAP's
projection is handed that answer in place of its index's. These run the same search on the processor's torch, so
they need no card; they run with the encoder tests (the `cpu` or `cuda` extra)."""

import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pytest

torch = pytest.importorskip('torch')

from fridge import exact_neighbours, map_fit  # noqa: E402
from fridge.core import dataset as sdk  # noqa: E402

K = 15


def truly_nearest(asked, fitted, k):
    """By plain numpy: each asked point's k nearest fitted points by cosine distance, nearest first."""
    unit = lambda rows: rows / np.linalg.norm(rows, axis=1, keepdims=True)  # noqa: E731
    apart = 1 - unit(asked.astype(np.float64)) @ unit(fitted.astype(np.float64)).T
    order = np.argsort(apart, axis=1)[:, :k]
    return order, np.take_along_axis(apart, order, axis=1)


@pytest.mark.parametrize('budget', [40_000, 400_000, 1 << 30])
def test_the_search_finds_the_true_nearest_whatever_memory_it_is_given(budget):
    """The fitted vectors pass over the device in parts sized to the memory it has free: a few rows at a time, or all
    at once, the answer is the one a plain comparison with every fitted vector gives."""
    rng = np.random.default_rng(0)
    fitted = rng.normal(size=(700, 24)).astype(np.float32)
    asked = rng.normal(size=(90, 24)).astype(np.float32)
    found, apart = exact_neighbours.nearest(asked, fitted, K, 'cpu', budget)
    truth, true_apart = truly_nearest(asked, fitted, K)
    assert found.shape == apart.shape == (90, K) and found.dtype == np.int64 and apart.dtype == np.float32
    assert (found == truth).all()
    assert np.allclose(apart, true_apart, atol=1e-5)
    assert (np.diff(apart, axis=1) >= -1e-6).all()  # nearest first, as UMAP's projection reads them


def test_fewer_fitted_points_than_a_part_holds_and_a_point_asked_for_itself():
    rng = np.random.default_rng(1)
    fitted = rng.normal(size=(K + 2, 8)).astype(np.float32)
    found, apart = exact_neighbours.nearest(fitted[:3], fitted, K, 'cpu', 1 << 20)
    assert (found[:, 0] == [0, 1, 2]).all() and np.allclose(apart[:, 0], 0, atol=1e-6)
    assert (apart >= 0).all()  # rounding never makes a distance negative


class Index:
    """What UMAP holds as its neighbour index, as far as its projection uses it."""

    _angular_trees = True

    def __init__(self):
        self.asked = []

    def query(self, X, k, epsilon=0.0):
        self.asked.append((len(X), k, epsilon))
        return 'the index', 'answered'


def test_a_card_that_fails_says_so_once_and_the_index_answers_from_there(monkeypatch, capsys):
    """A card busy with a training may have no memory left, at the start or part way. The projection is not failed
    by it and not slowed without a word: it says why, once, and goes on by the index."""
    rng = np.random.default_rng(2)
    fitted, asked = rng.normal(size=(50, 4)).astype(np.float32), rng.normal(size=(5, 4)).astype(np.float32)
    index, calls = Index(), []

    def no_memory(*given):
        calls.append(given)
        raise RuntimeError('CUDA out of memory. Tried to allocate 2.00 GiB')

    stand_in = exact_neighbours.ExactNeighbours(fitted, index, 'cpu')
    assert stand_in._angular_trees is True  # UMAP reads it to choose the margin it passes
    first, _ = stand_in.query(asked, K, epsilon=0.24)
    assert first.shape == (5, K) and index.asked == []  # the device answered: the index was not asked

    monkeypatch.setattr(exact_neighbours, 'nearest', no_memory)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        assert stand_in.query(asked, K, epsilon=0.24) == ('the index', 'answered')
        assert stand_in.query(asked, K, epsilon=0.24) == ('the index', 'answered')
    assert index.asked == [(5, K, 0.24), (5, K, 0.24)]
    assert len(calls) == 1  # given up for the rest of the projection, not tried again for every batch
    assert len(caught) == 1 and 'CUDA out of memory' in str(caught[0].message)
    assert 'goes on with the index' in str(caught[0].message)
    assert 'CUDA out of memory' in capsys.readouterr().out  # and in what the run prints


def test_a_mistake_in_the_search_is_not_taken_for_a_card_that_failed(monkeypatch):
    def broken(*given):
        raise TypeError('a bug')

    monkeypatch.setattr(exact_neighbours, 'nearest', broken)
    with pytest.raises(TypeError):
        exact_neighbours.ExactNeighbours(np.zeros((20, 4), np.float32), Index(), 'cpu').query(np.zeros((2, 4)), K)


def test_the_card_is_given_back_only_once_the_failed_search_has_let_go_of_it(monkeypatch):
    """While the error is being handled it still holds the search's frame, and through it the tensors on the card:
    asked to give them back then, the card has nothing to give, and keeps them beside the training that needed the
    memory until the projection ends. So it is asked after the handler."""
    import weakref

    class Held:  # stands for a tensor the search holds on the card
        pass

    seen: dict[str, Any] = {}

    def failing(*given):
        held = Held()
        seen['held'] = weakref.ref(held)
        raise RuntimeError('CUDA out of memory')

    monkeypatch.setattr(exact_neighbours, 'nearest', failing)
    monkeypatch.setattr(exact_neighbours, '_let_go', lambda device: seen.update(still_held=seen['held']() is not None))
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        exact_neighbours.ExactNeighbours(np.zeros((20, 4), np.float32), Index(), 'cpu').query(np.zeros((2, 4)), K)
    assert seen['still_held'] is False


class Fitted:
    """A fitted reducer as far as searching_exactly looks at it."""

    def __init__(self, index, rows=None, metric='cosine'):
        self._knn_search_index, self._raw_data, self.metric = index, rows, metric


def test_the_card_is_asked_for_last_and_a_torch_that_will_not_load_is_no_card(monkeypatch, capsys):
    """A fit with no index to stand in for (PCA, a small UMAP) never asks for the card, so it does not load torch.
    And a torch that breaks while loading in its own way (an OSError for a library the machine lacks) is said and
    the index answers: the run has fitted for a long time and is not failed here."""

    def never():
        raise AssertionError('the card was asked for')

    monkeypatch.setattr(exact_neighbours, 'card', never)
    rows = np.zeros((20, 4), np.float32)
    for reducer in (Fitted(None, rows), Fitted(Index(), None), Fitted(Index(), rows, metric='euclidean'), object()):
        with exact_neighbours.searching_exactly(reducer) as search:
            assert search is None
    monkeypatch.undo()

    def broken(name):
        raise OSError('libcudnn.so.9: cannot open shared object file')

    monkeypatch.setattr(exact_neighbours.importlib, 'import_module', broken)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        assert exact_neighbours.card() is None
    assert len(caught) == 1 and 'libcudnn' in str(caught[0].message)
    assert 'libcudnn' in capsys.readouterr().out
    index = Index()
    reducer = Fitted(index, rows)
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        with exact_neighbours.searching_exactly(reducer) as search:
            assert search is None and reducer._knn_search_index is index


def test_on_a_mac_torch_is_not_loaded_to_learn_there_is_no_card(monkeypatch):
    def loaded(name):
        raise AssertionError('torch was loaded')

    monkeypatch.setattr(exact_neighbours.sys, 'platform', 'darwin')
    monkeypatch.setattr(exact_neighbours.importlib, 'import_module', loaded)
    assert exact_neighbours.card() is None


def test_what_torch_keeps_from_the_batch_before_counts_as_free(monkeypatch):
    """The card counts as free only what no process holds; torch holds on to the memory of the batch before, which
    the next batch uses. With 600 MB free at first, the second batch must not find itself under the least."""
    mb = 1 << 20
    monkeypatch.setattr(torch.cuda, 'mem_get_info', lambda device: (375 * mb, 24_000 * mb))
    monkeypatch.setattr(torch.cuda, 'memory_reserved', lambda device: 225 * mb)
    monkeypatch.setattr(torch.cuda, 'memory_allocated', lambda device: 0)
    assert exact_neighbours._budget('cuda') == 300 * mb
    monkeypatch.setattr(torch.cuda, 'memory_reserved', lambda device: 0)
    with pytest.raises(RuntimeError, match='375 MB'):
        exact_neighbours._budget('cuda')  # truly too little: said, and the index answers


def kept_near(vectors, coords, fit, left):
    """Of each left-out point's 15 nearest fitted points by vector, the share among its 150 nearest fitted points on
    the map."""
    by_vector, _ = truly_nearest(vectors[left], vectors[fit], K)
    apart = np.linalg.norm(coords[left][:, None, :] - coords[fit][None, :, :], axis=2)
    on_map = np.argsort(apart, axis=1)[:, :150]
    return float(np.mean([len(set(a) & set(b)) / K for a, b in zip(by_vector, on_map)]))


def test_a_sampled_fit_projects_by_the_exact_search_and_places_the_points_as_well_as_the_index_does(monkeypatch):
    """The whole path, at a size where the index is fast: the left-out points are projected through the exact search
    (here on the processor, standing for the card), the fitted model gets its own index back, and the points land as
    near their like as they do by the index."""
    rng = np.random.default_rng(3)
    centres = rng.normal(size=(12, 32)) * 4
    vectors = (centres[rng.integers(0, 12, size=5200)] + rng.normal(size=(5200, 32))).astype(np.float32)
    fit = np.sort(np.random.default_rng(42).choice(5200, size=4700, replace=False))  # fit_reducer's own sample
    left = np.setdiff1d(np.arange(5200), fit)

    asked = []
    searched = exact_neighbours.nearest

    def counted(queries, *rest):
        asked.append(len(queries))
        return searched(queries, *rest)

    monkeypatch.setattr(exact_neighbours, 'nearest', counted)
    monkeypatch.setattr(exact_neighbours, 'card', lambda: 'cpu')
    reducer, by_search = sdk.fit_reducer(vectors, 4700)
    assert sum(asked) == len(left)
    assert not isinstance(reducer._knn_search_index, exact_neighbours.ExactNeighbours)

    # Inside by_the_index() the index is asked, card or no card: the scheduled re-fit's memory-capped child.
    with exact_neighbours.by_the_index():
        sdk.fit_reducer(vectors, 4700)
    assert sum(asked) == len(left)

    monkeypatch.setattr(exact_neighbours, 'card', lambda: None)  # no card: the index, as before
    _, by_index = sdk.fit_reducer(vectors, 4700)
    assert sum(asked) == len(left)  # the search was not asked again
    new, old = kept_near(vectors, by_search, fit, left), kept_near(vectors, by_index, fit, left)
    assert new > 0.5 and new >= old - 0.05, (new, old)


def test_the_refits_child_fits_by_the_index_through_a_call_that_takes_nothing_new(monkeypatch, tmp_path):
    """fridge.map_fit's memory allowance has no room for PyTorch and the card's libraries: it asks for the index. It
    says so around its call of fit_reducer, not with an argument: the re-fit's tests replace fit_reducer by stand-ins
    that take the arguments it always had, and a new one failed every one of them."""
    seen = {}

    def fit(vectors, fit_sample_size, timings=None):
        seen['by the index'] = exact_neighbours._by_the_index.get()
        return None, np.zeros((len(vectors), 2), np.float32)

    monkeypatch.setattr(sdk, 'fit_reducer', fit)
    monkeypatch.setattr(
        map_fit,
        'read_export',
        lambda path: (np.arange(8, dtype=np.int32), np.zeros(8, np.int64), np.ones((8, 4), np.float32)),
    )
    monkeypatch.setitem(sys.modules, 'tensorflow', sys.modules.get('tensorflow'))  # main() puts None there: undone
    adjust = Path('/proc/self/oom_score_adj')
    before = adjust.read_text() if adjust.exists() else None
    try:
        map_fit.main(['--input', 'not read', '--output', str(tmp_path)])
    finally:
        if before is not None:
            adjust.write_text(before)  # main() makes itself the first to be killed: this is the test's own process
    assert seen == {'by the index': True}
    assert exact_neighbours._by_the_index.get() is False
    assert np.load(tmp_path / 'coords.npy').shape == (8, 2)
