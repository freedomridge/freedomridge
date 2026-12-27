"""The SDK's compute_visualization(dims=3) on a patch scale: the contract's spec tests. Run against a client that
records what it is asked, as test_sdk_layout_3d.py's, so no server is needed."""

import json
import re

import numpy as np
import pytest
import requests
from fridge.core import client as sdk_client
from fridge.core import dataset as sdk_dataset

from backend.tests.test_sdk_layout_3d import RecordingClient, dataset, holds  # noqa: F401

SCALE = 'clip_patch_2x2'
TILES = [f'{SCALE}_r{r}c{c}' for r in range(2) for c in range(2)]
SAMPLES = range(1, 13)


def http_error(status, detail):
    """What the SDK's client raises for this answer of a server."""
    response = requests.Response()
    response.status_code, response.reason = status, 'Refused'
    response.url = 'http://server.invalid/api/datasets/1/embeddings/coordinates3'
    response._content = json.dumps({'detail': detail}).encode()
    with pytest.raises(requests.HTTPError) as raised:
        sdk_client._raise_for_status(response)
    return raised.value


class PatchClient(RecordingClient):
    """RecordingClient for a patch scale: vectors and a 2D map per tile."""

    def __init__(self, on_map=None):
        generator = np.random.default_rng(5)
        self.tiles = {tile: {i: generator.normal(size=8).astype(np.float32) for i in SAMPLES} for tile in TILES}
        on_map = on_map if on_map is not None else {tile: set(SAMPLES) for tile in TILES}
        super().__init__({}, on_map)
        self.tried = []  # the field of every 3D upload, also a refused one
        self.refuse_field = None  # a tile whose places the upload fails on

    def query_embeddings(
        self,
        dataset_id,
        field='clip',
        filters=None,
        sample_pct=100,
        include_fields=None,
        include_3d=False,
    ):
        return {'points': [], 'total': sum(len(ids) for tile, ids in self.on_map.items() if tile.startswith(field))}

    def get_vectors(self, dataset_id, field_name='clip', limit=10000, offset=0, after_id=None, pending_only=False):
        self.asked.append('get_vectors')
        vectors = self.tiles[field_name]
        ids = sorted(i for i in vectors if i > (after_id or 0))[:limit]
        return {'items': [{'sample_id': i, 'vector': vectors[i]} for i in ids], 'total': len(vectors)}

    def upload_coordinates3(self, dataset_id, field_name, coordinates, batch_size=5000):
        self.tried.append(field_name)
        if self.refuse_3d:
            raise self.refuse_3d
        if field_name == self.refuse_field and coordinates:
            raise http_error(503, 'the server went away')
        assert field_name in TILES, f'3D places uploaded under {field_name}'
        self.asked.append('upload_coordinates3')
        self.uploads.append(('upload_coordinates3', field_name, coordinates))
        placed = [c for c in coordinates if c['sample_id'] in self.on_map[field_name]]
        return {'updated': len(placed), 'not_on_map': len(coordinates) - len(placed)}


@pytest.fixture
def patches(dataset):  # noqa: F811
    """A Dataset over a PatchClient, with the hold on placement recorded as test_sdk_layout_3d.py records it."""

    def make(**settings):
        made = dataset()
        made.client = PatchClient(**settings)
        return made

    return make


@pytest.fixture
def fits(monkeypatch):
    """A made-up fit that places a point at its own vector's first columns; records each fit's shape."""
    made = []

    def fit_reducer(vectors, fit_sample_size, method='umap', n_components=2, **_):
        made.append((len(vectors), n_components))
        return None, np.array(vectors[:, :n_components], dtype=float)

    monkeypatch.setattr(sdk_dataset, 'fit_reducer', fit_reducer)
    return made


def compute(made, **more):
    return made.compute_visualization(SCALE, fit_sample_size=-1, method='pca', **more)


def test_dims_3_fits_all_tiles_together_and_uploads_each_under_its_tile(patches, fits):
    """Rule 22. One fit in three dimensions; `not_on_map` is summed over the tiles."""
    on_map = {tile: set(SAMPLES) for tile in TILES}
    on_map[TILES[1]] -= {1, 2}
    on_map[TILES[3]] -= {3}
    made = patches(on_map=on_map)
    result = compute(made, dims=3)
    assert fits == [(48, 3)]
    sent: dict = {}
    for name, tile, batch in made.client.uploads:
        assert name == 'upload_coordinates3'
        for p in batch:
            assert set(p) == {'sample_id', 'x3', 'y3', 'z3'} and (tile, p['sample_id']) not in sent
            sent[tile, p['sample_id']] = (p['x3'], p['y3'], p['z3'])
    assert sent == {
        (tile, i): tuple(float(v) for v in made.client.tiles[tile][i][:3]) for tile in TILES for i in SAMPLES
    }
    assert result == {'dims': 3, 'total_embeddings': 48, 'reduced': 45, 'not_on_map': 3, 'fit_sample_size': 48}


def test_dims_3_needs_the_scales_2d_map_before_any_vector_is_read(patches, fits):
    """Rule 23."""
    made = patches(on_map={tile: set() for tile in TILES})
    with pytest.raises(ValueError, match=r'no (2D )?map'):
        compute(made, dims=3)
    assert 'get_vectors' not in made.client.asked and made.client.uploads == [] and fits == []


def test_dims_3_asks_with_an_upload_of_no_places_to_a_tile_before_reading(patches, fits):
    """Rule 23."""
    made = patches()
    compute(made, dims=3)
    assert made.client.tried[0] in TILES and made.client.uploads[0][2] == []
    assert made.client.asked[0] == 'upload_coordinates3'

    refused = patches()
    refused.client.refuse_3d = PermissionError('403: needs the edit level')
    with pytest.raises(PermissionError):
        compute(refused, dims=3)
    assert refused.client.tried[0] in TILES and 'get_vectors' not in refused.client.asked


def test_a_server_older_than_patch_3d_layouts_is_said_to_be_one(patches, fits):
    """Rule 23. A 3.4.0 server's 400 becomes an error that names the version with patch 3D layouts."""
    made = patches()
    made.client.refuse_3d = http_error(400, 'A 3D layout is for a whole-image map, not a patch scale')
    with pytest.raises(Exception) as raised:
        compute(made, dims=3)
    said = str(raised.value)
    assert 'older' in said and '3D layout' in said and 'patch' in said, said
    assert re.search(r'\b\d+\.\d+(\.\d+)?\b', said), f'no version named: {said}'
    assert made.client.tried[0] in TILES and 'get_vectors' not in made.client.asked


def test_a_server_without_3d_layouts_is_said_as_before(patches, fits):
    """Rule 23. Its 404 comes through."""
    made = patches()
    made.client.refuse_3d = http_error(404, 'Not Found')
    with pytest.raises(requests.HTTPError) as raised:
        compute(made, dims=3)
    answered = raised.value.response
    assert answered is not None and answered.status_code == 404 and 'get_vectors' not in made.client.asked


def test_dims_3_takes_no_hold_and_ranks_nothing_for_a_scale(patches, fits, holds):  # noqa: F811
    """Rule 24."""
    made = patches()
    compute(made, dims=3)
    assert not any(holds) and made.client.ranked == 0


def test_an_upload_that_fails_part_way_says_the_3d_layout_is_incomplete(patches, fits):
    """Rule 25."""
    made = patches()
    made.client.refuse_field = TILES[2]
    with pytest.raises(Exception) as raised:
        compute(made, dims=3)
    said = str(raised.value).lower()
    assert 'incomplete' in said and 'again' in said, said
    assert re.search(r"\b2 (of (the |its )?(scale's )?4 )?(of the scale's )?tiles", said), said


def test_the_2d_map_of_a_scale_is_what_it_was(patches, fits, holds):  # noqa: F811
    """Rules 24 and 26."""
    made = patches()
    result = compute(made)
    assert fits == [(48, 2)]
    assert {name for name, _, _ in made.client.uploads} == {'upload_coordinates'}
    assert sorted((tile, p['sample_id']) for _, tile, batch in made.client.uploads for p in batch) == [
        (tile, i) for tile in TILES for i in SAMPLES
    ]
    assert all(set(p) == {'sample_id', 'x', 'y'} for _, _, batch in made.client.uploads for p in batch)
    assert not any(holds) and made.client.ranked == 0 and made.client.tried == []
    assert result == {'total_embeddings': 48, 'reduced': 48, 'fit_sample_size': 48, 'ranked': True}


def test_dims_3_of_a_whole_image_field_is_what_it_was(dataset, holds):  # noqa: F811
    """Rule 26."""
    made = dataset(count=40)
    result = made.compute_visualization('clip', fit_sample_size=-1, method='pca', dims=3)
    assert made.client.uploads[0] == ('upload_coordinates3', 'clip', [])
    assert {field for _, field, _ in made.client.uploads} == {'clip'} and holds == [True]
    assert result == {'dims': 3, 'total_embeddings': 40, 'reduced': 40, 'not_on_map': 0, 'fit_sample_size': 40}
