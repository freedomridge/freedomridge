"""A dataset's layouts setting (`map_dims`), the SDK's rules: the contract's spec tests. Run against a client that
records what it is asked, as test_sdk_layout_3d.py's, and against the real client over a stand-in session, so no
server is needed."""

import re
from types import SimpleNamespace

import numpy as np
import pytest
import requests
from fridge.core import client as sdk_client
from fridge.core import dataset as sdk_dataset

from backend.tests.test_sdk_layout_3d import RecordingClient, dataset, holds  # noqa: F401
from backend.tests.test_sdk_patch_layout_3d_spec import PatchClient, fits  # noqa: F401


def setting_answer(setting):
    """A dataset's answer; a server older than the setting sends none."""
    return {'id': 1, 'name': 'd', **({} if setting is None else {'map_dims': setting})}


class SettingClient(RecordingClient):
    """RecordingClient on a server with a layouts setting (None: a server older than it)."""

    def __init__(self, setting, vectors, on_map):
        super().__init__(vectors, on_map)
        self.setting = setting
        self.sent = []  # (method, map_dims, flat_projection, coordinates) of each upload that carried any
        self.completed = []  # the last calls' arguments
        self.fail_after = None  # how many uploads go through before one fails
        self.reason = None  # what the last call says there is to read

    def get_dataset_by_id(self, dataset_id):
        self.asked.append('get_dataset')
        return setting_answer(self.setting)

    def _store(self, method, coordinates, map_dims, projection):
        if self.fail_after is not None and len(self.sent) >= self.fail_after:
            raise ConnectionError('the server went away')
        self.sent.append((method, map_dims, projection, coordinates))
        self.asked.append(method)

    def upload_coordinates(
        self,
        dataset_id,
        field_name,
        coordinates,
        batch_size=5000,
        model_id=None,
        map_dims=None,
    ):
        self._store('upload_coordinates', coordinates, map_dims, None)
        self.on_map |= {c['sample_id'] for c in coordinates}
        return {'total': len(coordinates), 'layout_id': 'id-2d', 'layout3_id': None, 'flat': False}

    def upload_coordinates3(
        self,
        dataset_id,
        field_name,
        coordinates,
        batch_size=5000,
        map_dims=None,
        flat_projection=None,
    ):
        if not coordinates:
            return {'updated': 0, 'not_on_map': 0, 'layout_id': None, 'layout3_id': None, 'flat': False}
        self._store('upload_coordinates3', coordinates, map_dims, flat_projection)
        flat = self.setting == '3d'
        if flat:
            self.on_map |= {c['sample_id'] for c in coordinates}
        placed = sum(c['sample_id'] in self.on_map for c in coordinates)
        layout_id = 'id-flat' if flat else 'id-2d'
        answer = {'layout_id': layout_id, 'layout3_id': 'id-3d', 'flat': flat}
        return {'updated': placed, 'not_on_map': len(coordinates) - placed, **answer}

    def layout_complete(self, dataset_id, field_name, map_dims, layout_id=None, layout3_id=None):
        self.completed.append(
            {'field_name': field_name, 'map_dims': map_dims, 'layout_id': layout_id, 'layout3_id': layout3_id},
        )
        self.asked.append('layout_complete')
        dropped = self.reason is None
        return {'dropped': dropped, 'reason': self.reason, 'removed': 0, 'ranked': True if layout_id else None}


@pytest.fixture
def on_setting(dataset):  # noqa: F811
    """A Dataset over a SettingClient."""

    def make(setting, count=40, on_map=None):
        made = dataset(count=count)
        on_map = set(made.client.vectors) if on_map is None else set(on_map)
        made.client = SettingClient(setting, made.client.vectors, on_map)
        made.name, made._info = 'd', setting_answer(setting)
        return made

    return make


def compute(made, **more):
    return made.compute_visualization('clip', fit_sample_size=-1, method='pca', **more)


@pytest.mark.parametrize(
    'setting, layouts, fitted',
    [('2d', ['2d'], [2]), ('3d', ['3d'], [3]), ('both', ['2d', '3d'], [2, 3])],
)
def test_compute_visualization_follows_the_setting(on_setting, fits, setting, layouts, fitted):  # noqa: F811
    """Rules 12 (and the paragraph before it), 13, 14, 15, 21 and 23. The setting is read once, before the vectors;
    every upload and the last call send it; only a '3d' fit sends a projection, and it needs no 2D map."""
    made = on_setting(setting, on_map=[] if setting == '3d' else None)
    result = compute(made)
    client = made.client
    assert fits == [(40, n) for n in fitted]
    assert client.asked.count('get_dataset') == 1
    assert client.asked.index('get_dataset') < client.asked.index('get_vectors')
    uploaded = {'2d': 'upload_coordinates', '3d': 'upload_coordinates3'}
    assert [method for method, *_ in client.sent] == [uploaded[layout] for layout in layouts]
    assert {map_dims for _, map_dims, _, _ in client.sent} == {setting}
    assert [projection is not None for _, _, projection, _ in client.sent] == [setting == '3d'] * len(layouts)
    assert client.asked[-1] == 'layout_complete' and len(client.completed) == 1
    last = client.completed[0]
    assert (last['field_name'], last['map_dims']) == ('clip', setting)
    if setting == '3d':
        # Both ids: a flat map's x, y are places the fit wrote too.
        assert (last['layout_id'], last['layout3_id']) == ('id-flat', 'id-3d')
    else:
        assert last['layout_id'] == 'id-2d' and last['layout3_id'] == ('id-3d' if setting == 'both' else None)
    assert result['layouts'] == layouts
    assert (result['total_embeddings'], result['reduced'], result['fit_sample_size']) == (40, 40, 40)
    if setting != '3d':
        assert result['ranked'] is True


def test_a_3d_fit_sends_one_projection_of_the_whole_fit_with_every_request(on_setting, fits):  # noqa: F811
    """Rules 10 and 17 (which projection). Two requests, the same nine numbers: the middle of all the places and the
    two directions of greatest spread, each with its largest component positive."""
    made = on_setting('3d', count=6000)
    for i, vector in made.client.vectors.items():
        # Widest along the second axis, then the first; the second half of the ids sits elsewhere.
        vector[:3] = [(i % 11) - 5, -((i % 101) - 50) - (200 if i > 3000 else 0), (i % 3) * 0.1]
    compute(made)
    assert len(made.client.sent) == 2
    first, second = (projection for _, _, projection, _ in made.client.sent)
    assert first == second and len(first) == 9
    places = np.array([made.client.vectors[i][:3] for i in made.client.vectors], dtype=float)
    u, v = np.array(first[3:6]), np.array(first[6:])
    assert first[:3] == pytest.approx(places.mean(axis=0), abs=1e-4)
    assert np.linalg.norm(u) == pytest.approx(1, abs=1e-6) and np.linalg.norm(v) == pytest.approx(1, abs=1e-6)
    assert abs(u @ v) <= 1e-6
    assert u[1] > 0.99 and v[0] > 0.99


@pytest.mark.parametrize('setting, dims', [('2d', 3), ('3d', 2)])
def test_dims_naming_a_layout_the_setting_lacks_is_refused_before_reading(
    on_setting,
    fits,  # noqa: F811
    setting,
    dims,
):
    """Rule 24. ValueError with the setting and how to change it."""
    made = on_setting(setting)
    with pytest.raises(ValueError, match='map_dims') as raised:
        compute(made, dims=dims)
    assert setting in str(raised.value)
    assert 'get_vectors' not in made.client.asked and made.client.sent == [] and fits == []


@pytest.mark.parametrize('dims', [2, 3])
def test_dims_on_a_both_dataset_makes_that_one_layout(on_setting, fits, dims):  # noqa: F811
    """Rule 24."""
    made = on_setting('both')
    result = compute(made, dims=dims)
    assert fits == [(40, dims)] and result['layouts'] == [f'{dims}d']
    assert [map_dims for _, map_dims, _, _ in made.client.sent] == ['both']


@pytest.mark.parametrize('dims', [None, 3])
def test_against_a_server_without_the_setting_it_is_as_before(on_setting, fits, dims):  # noqa: F811
    """Rule 25. No setting sent, no projection, no last call."""
    made = on_setting(None)
    result = compute(made, **({} if dims is None else {'dims': dims}))
    assert fits == [(40, dims or 2)]
    assert [(map_dims, projection) for _, map_dims, projection, _ in made.client.sent] == [(None, None)]
    assert made.client.completed == []
    assert (result['total_embeddings'], result['reduced']) == (40, 40)


def test_on_a_mirror_the_copied_setting_is_not_obeyed(on_setting, fits):  # noqa: F811
    """Rule 29. A mirror's own fit is as before the setting: dims alone decides, none is sent, no last call."""
    made = on_setting('3d')
    made.client.get_dataset_by_id = lambda dataset_id: {**setting_answer('3d'), 'mirror': {'state': 'following'}}
    result = compute(made)
    assert fits == [(40, 2)]
    assert [(map_dims, projection) for _, map_dims, projection, _ in made.client.sent] == [(None, None)]
    assert made.client.completed == [] and 'layouts' not in result


@pytest.mark.parametrize('setting', ['2d', '3d'])
def test_a_broken_upload_says_the_layout_is_incomplete_and_to_run_again(on_setting, fits, setting):  # noqa: F811
    """Rule 22."""
    made = on_setting(setting, count=6000)
    made.client.fail_after = 1
    with pytest.raises(Exception) as raised:
        compute(made)
    said = str(raised.value).lower()
    assert 'incomplete' in said and re.search(r'\bagain\b', said), said
    assert made.client.completed == []


@pytest.mark.parametrize('code', ['map_dims_changed', None])
def test_a_last_call_that_fails_says_what_to_do_again(on_setting, fits, code):  # noqa: F811
    """Rule 22. The places are uploaded. The error names the last call, to make again without fitting; but after a
    change of the setting that call is refused for good, and then the fit is to be run again."""
    made = on_setting('2d')
    answer = SimpleNamespace(status_code=409, json=lambda: {'detail': 'the setting changed', 'code': code})

    def refused(*args, **kwargs):
        raise requests.HTTPError('409 Conflict', response=answer)

    made.client.layout_complete = refused
    with pytest.raises(RuntimeError, match='incomplete') as raised:
        compute(made)
    said = str(raised.value)
    assert ('client.layout_complete(' in said) is (code is None)
    assert ("compute_visualization('clip') again" in said) is (code == 'map_dims_changed')


def test_a_reason_from_the_last_call_is_passed_on_as_a_warning(on_setting, fits, recwarn):  # noqa: F811
    """Rule 21a. The server gives a reason only where there is something to read; without one nothing is warned."""
    compute(on_setting('2d'))
    assert not [w for w in recwarn if 'layout' in str(w.message)]
    made = on_setting('2d')
    made.client.reason = 'another fit stored a layout since, so nothing was dropped'
    with pytest.warns(UserWarning, match='another fit stored a layout since'):
        compute(made)


def test_the_setting_does_not_stop_a_patch_scales_3d_layout(dataset, fits):  # noqa: F811
    """Rule 27. On a '2d' dataset dims=3 of a patch scale is as it was."""
    made = dataset()
    made.client = PatchClient()
    made.client.get_dataset_by_id = lambda dataset_id: setting_answer('2d')
    made.name, made._info = 'd', setting_answer('2d')
    result = made.compute_visualization('clip_patch_2x2', fit_sample_size=-1, method='pca', dims=3)
    assert fits == [(48, 3)] and result['reduced'] == 48


# --- The client's requests ---


class Session:
    """Records what the client sends and answers every request with `answer`."""

    def __init__(self, answer):
        self.answer, self.sent = answer, []

    def _take(self, method, url, params=None, json=None, **_):
        self.sent.append((method, url.removeprefix('http://server.invalid/api/'), dict(params or {}), json))
        return SimpleNamespace(ok=True, status_code=200, headers={}, json=lambda: dict(self.answer))

    def post(self, url, **kwargs):
        return self._take('POST', url, **kwargs)

    def patch(self, url, **kwargs):
        return self._take('PATCH', url, **kwargs)

    def get(self, url, **kwargs):
        return self._take('GET', url, **kwargs)


def client_over(answer):
    client = object.__new__(sdk_client.Client)
    client.base_url = 'http://server.invalid/api'
    client.session = Session(answer)
    return client


def test_update_dataset_sends_the_setting_and_the_dataset_reads_it():
    """Rule 4."""
    client = client_over({'id': 1, 'name': 'd', 'map_dims': '3d'})
    assert client.update_dataset(1, map_dims='3d')['map_dims'] == '3d'
    assert client.session.sent == [('PATCH', 'datasets/1', {}, {'map_dims': '3d'})]
    made = object.__new__(sdk_dataset.Dataset)
    made.client, made._id, made.name = client, 1, 'd'
    made._info = client.session.answer
    assert made.map_dims == '3d'


def test_the_uploads_send_the_setting_and_the_projection():
    """Rules 12 (the paragraph before it), 17 and 21. The setting is a query parameter, the bodies stay lists, and
    with a projection the 3D body is an object. The answer's ids come back to the caller."""
    projection = [0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0]
    answer = {'updated': 1, 'not_on_map': 0, 'layout_id': 'a', 'layout3_id': 'b', 'flat': True}
    client = client_over(answer)
    two = [{'sample_id': 1, 'x': 1.0, 'y': 2.0}]
    three = [{'sample_id': 1, 'x3': 1.0, 'y3': 2.0, 'z3': 3.0}]

    stored = client.upload_coordinates(1, 'clip', two, map_dims='2d')
    stored3 = client.upload_coordinates3(1, 'clip', three, map_dims='3d', flat_projection=projection)
    client.upload_coordinates3(1, 'clip', three)
    client.upload_coordinates(1, 'clip', two)

    path = 'datasets/1/embeddings/coordinates'
    assert client.session.sent == [
        ('POST', path, {'field_name': 'clip', 'map_dims': '2d'}, two),
        (
            'POST',
            f'{path}3',
            {'field_name': 'clip', 'map_dims': '3d'},
            {'places': three, 'flat_projection': projection},
        ),
        ('POST', f'{path}3', {'field_name': 'clip'}, three),
        ('POST', path, {'field_name': 'clip'}, two),
    ]
    for result in (stored, stored3):
        assert (result['layout_id'], result['layout3_id']) == ('a', 'b')


def test_layout_complete_posts_the_setting_and_the_ids():
    """Rule 21."""
    answer = {'dropped': True, 'reason': None, 'removed': 3, 'ranked': None}
    client = client_over(answer)
    assert client.layout_complete(1, 'clip', '3d', layout3_id='b') == answer
    [(method, path, params, body)] = client.session.sent
    assert (method, path, params) == ('POST', 'datasets/1/embeddings/layout-complete', {})
    assert body.get('layout_id') is None
    assert (body['field_name'], body['map_dims'], body['layout3_id']) == ('clip', '3d', 'b')
