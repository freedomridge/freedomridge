"""The SDK fits a map's 3D layout on the caller's machine as it fits the 2D one: Dataset.compute_visualization(dims=3).
Run against a client that records what it is asked, so no server is needed."""

import contextlib

import numpy as np
import pytest
from fridge.core import dataset as sdk_dataset


class RecordingClient:
    """What compute_visualization asks of the SDK's client, answered from memory."""

    def __init__(self, vectors, on_map, managed=False):
        self.vectors = vectors  # {sample id: vector}
        self.on_map = on_map  # the sample ids that have a 2D place
        self.managed = managed
        self.uploads = []  # (the method's name, the field, the batch)
        self.ranked = 0
        self.asked = []  # the calls that matter for their order
        self.refuse_3d = None  # what the server answers a 3D upload with, when it refuses

    def get_map_state(self, dataset_id, field_name):
        return {'managed': True} if self.managed else {}

    def query_embeddings(self, dataset_id, field='clip', filters=None, sample_pct=100, include_fields=None):
        return {'points': [], 'total': len(self.on_map)}

    def get_vectors(self, dataset_id, field_name='clip', limit=10000, offset=0, after_id=None, pending_only=False):
        self.asked.append('get_vectors')
        ids = sorted(i for i in self.vectors if i > (after_id or 0))[:limit]
        return {'items': [{'sample_id': i, 'vector': self.vectors[i]} for i in ids], 'total': len(self.vectors)}

    def upload_coordinates(self, dataset_id, field_name, coordinates, batch_size=5000, model_id=None):
        self.uploads.append(('upload_coordinates', field_name, coordinates))
        return {'total': len(coordinates)}

    def upload_coordinates3(self, dataset_id, field_name, coordinates, batch_size=5000):
        if self.refuse_3d:
            raise self.refuse_3d
        self.asked.append('upload_coordinates3')
        self.uploads.append(('upload_coordinates3', field_name, coordinates))
        placed = [c for c in coordinates if c['sample_id'] in self.on_map]
        return {'updated': len(placed), 'not_on_map': len(coordinates) - len(placed)}

    def recompute_viz_rank(self, dataset_id, field_name, full=True):
        self.ranked += 1
        return {'ranked': len(self.on_map)}


@pytest.fixture
def holds():
    """Whether each run of compute_visualization asked for a hold on placement."""
    return []


@pytest.fixture
def dataset(monkeypatch, holds):
    """A Dataset over a RecordingClient, with the hold on placement left out (it needs a server's clock): whether
    each run asked for one is kept in `holds`."""

    class Held(contextlib.AbstractContextManager):
        def __init__(self, client, dataset_id, field_name, enabled=True):
            holds.append(enabled)

        def __exit__(self, *_):
            return None

        def ensure_held(self, renew=True):
            return None

    monkeypatch.setattr(sdk_dataset, '_PlacementHold', Held)

    def make(count=40, on_map=None, managed=False):
        generator = np.random.default_rng(5)
        vectors = {i: generator.normal(size=8).astype(np.float32) for i in range(1, count + 1)}
        made = object.__new__(sdk_dataset.Dataset)
        made.client = RecordingClient(vectors, set(vectors) if on_map is None else set(on_map), managed)
        made._id = 1
        return made

    return make


def test_fit_reducer_gives_as_many_columns_as_asked():
    vectors = np.random.default_rng(1).normal(size=(60, 8)).astype(np.float32)
    for components in (2, 3):
        _, places = sdk_dataset.fit_reducer(vectors, -1, method='pca', n_components=components)
        assert places.shape == (60, components)
        # Fitted on some and the rest projected: the same shape.
        _, places = sdk_dataset.fit_reducer(vectors, 20, method='pca', n_components=components)
        assert places.shape == (60, components) and np.isfinite(places).all()
    # Two is what it gives when not asked: the 2D map's callers are unchanged.
    assert sdk_dataset.fit_reducer(vectors, -1, method='pca')[1].shape == (60, 2)


def test_dims_3_fits_three_columns_and_uploads_them_as_the_3d_layout(dataset, holds):
    made = dataset(count=40)
    result = made.compute_visualization('clip', fit_sample_size=-1, method='pca', dims=3)
    calls = made.client.uploads
    assert {name for name, _, _ in calls} == {'upload_coordinates3'}
    places = [place for _, field, batch in calls for place in batch if field == 'clip']
    assert sorted(p['sample_id'] for p in places) == list(range(1, 41))
    assert all(set(p) == {'sample_id', 'x3', 'y3', 'z3'} for p in places)
    assert all(isinstance(p[k], float) and np.isfinite(p[k]) for p in places for k in ('x3', 'y3', 'z3'))
    # A 3D layout leaves the 2D map and its ranks alone. It holds the server's placement of new samples while it
    # fits, as a 2D layout does: a sample placed meanwhile would get its 3D place from the layout being replaced,
    # and keep it in the new one.
    assert made.client.ranked == 0
    assert holds == [True]
    assert result == {'dims': 3, 'total_embeddings': 40, 'reduced': 40, 'not_on_map': 0, 'fit_sample_size': 40}


def test_dims_3_says_how_many_samples_are_not_on_the_map(dataset):
    made = dataset(count=40, on_map=range(1, 31))
    result = made.compute_visualization('clip', fit_sample_size=-1, method='pca', dims=3)
    assert (result['reduced'], result['not_on_map']) == (30, 10)


def test_dims_3_is_refused_before_any_work_where_it_cannot_be_stored(dataset):
    # No 2D map yet: a 3D layout is a second layout of a map's points.
    empty = dataset(count=40, on_map=[])
    with pytest.raises(ValueError, match='has no map yet'):
        empty.compute_visualization('clip', method='pca', dims=3)
    assert empty.client.uploads == []
    # A patch scale has many points a sample.
    with pytest.raises(ValueError, match='whole-image'):
        dataset().compute_visualization('clip_patch_2x2', method='pca', dims=3)
    # Only two and three are layouts.
    with pytest.raises(ValueError, match='dims'):
        dataset().compute_visualization('clip', method='pca', dims=4)
    # A map with scheduled re-fits is skipped, as for 2D.
    managed = dataset(managed=True)
    assert managed.compute_visualization('clip', method='pca', dims=3)['reason'] == 'map_managed'
    assert managed.client.uploads == []


def test_dims_2_is_what_it_was(dataset, holds):
    made = dataset(count=40)
    result = made.compute_visualization('clip', fit_sample_size=-1, method='pca')
    assert {name for name, _, _ in made.client.uploads} == {'upload_coordinates'}
    assert all(set(p) == {'sample_id', 'x', 'y'} for _, _, batch in made.client.uploads for p in batch)
    assert made.client.ranked == 1 and holds == [True]
    assert result == {'total_embeddings': 40, 'reduced': 40, 'fit_sample_size': 40, 'ranked': True}


def test_dims_3_asks_the_server_whether_it_may_before_it_reads_and_fits(dataset):
    """A fit of a large map takes hours. A caller with no edit level, or a server older than 3D layouts, is told before
    it, by an upload of no places: the route answers 403 or 404 where it would refuse the real one."""
    made = dataset(count=40)
    made.compute_visualization('clip', fit_sample_size=-1, method='pca', dims=3)
    assert made.client.asked[0] == 'upload_coordinates3' and made.client.uploads[0][2] == []
    assert made.client.asked.index('get_vectors') > 0

    refused = dataset(count=40)
    refused.client.refuse_3d = PermissionError('403: needs the edit level')
    with pytest.raises(PermissionError):
        refused.compute_visualization('clip', fit_sample_size=-1, method='pca', dims=3)
    assert 'get_vectors' not in refused.client.asked
