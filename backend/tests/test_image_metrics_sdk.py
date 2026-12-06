"""The SDK's side of image metrics as a server job (contract g14, 1.5, 3.3, 9.5, 9.8): the builder's own tests, with a
stand-in client and samples in memory."""

from types import SimpleNamespace

import pytest
from fridge import FieldTypeError
from fridge.core.dataset import METRIC_FIELDS, Dataset, compute_image_metrics
from PIL import Image


class Client:
    """What compute_metrics asks of the client: the schema, the server's run, and nothing else."""

    def __init__(self, types=None):
        self.types, self.runs = types or {}, []

    def get_schema(self, dataset_id, filters=None, lightning_mode=True):
        return [{'name': name, 'type': kind, 'declared_type': kind} for name, kind in self.types.items()]

    def compute_image_metrics_on_server(self, dataset_id, *, recompute=False, wait=True):
        self.runs.append((dataset_id, recompute, wait))
        return {'computed': 3} if wait else SimpleNamespace(id='the job')

    def set_field_description(self, dataset_id, field_name, description=None, unit=None):
        return {}


def dataset(monkeypatch, client, samples=(), writes=None):
    ds = object.__new__(Dataset)
    monkeypatch.setattr(ds, '_id', 7, raising=False)
    monkeypatch.setattr(ds, 'client', client, raising=False)
    monkeypatch.setattr(ds, 'iter_samples', lambda **kwargs: iter(samples), raising=False)
    monkeypatch.setattr(
        ds,
        'set_values_per_sample_multi',
        lambda pending: (writes if writes is not None else []).append(dict(pending)),
        raising=False,
    )
    monkeypatch.setattr(ds, 'refresh_stats', lambda: None, raising=False)
    return ds


def test_on_the_server_the_run_is_asked_for_with_skip_existing_as_its_recompute(monkeypatch):
    client = Client()
    ds = dataset(monkeypatch, client)
    assert ds.compute_metrics(on_server=True) == {'computed': 3}
    assert ds.compute_metrics(on_server=True, skip_existing=False, batch_size=5).get('computed') == 3
    job = ds.compute_metrics(on_server=True, wait=False)
    assert job.id == 'the job'  # the Job, as the SDK's other job methods give with wait=False
    assert client.runs == [(7, False, True), (7, True, True), (7, False, False)]


def test_on_the_server_an_image_loader_is_a_value_error_and_nothing_is_asked(monkeypatch):
    client = Client()
    with pytest.raises(ValueError, match='image_loader'):
        dataset(monkeypatch, client).compute_metrics(image_loader=lambda path: None, on_server=True)
    assert client.runs == []


@pytest.mark.parametrize('kind', ['string', 'list', 'boolean'])
def test_a_metric_field_of_another_type_refuses_the_run_before_an_image_is_read(monkeypatch, kind):
    writes: list = []
    read: list = []
    client = Client({'brightness': 'number', 'contrast': kind, 'width': 'string'})
    sample = SimpleNamespace(id=1, filepath='a', metadata={})
    ds = dataset(monkeypatch, client, [sample], writes)
    with pytest.raises(FieldTypeError) as refused:
        ds.compute_metrics(image_loader=lambda path: read.append(path))
    assert refused.value.fields == [{'field': 'contrast', 'type': kind}]
    assert 'rename or clear' in str(refused.value)
    assert (writes, read) == ([], [])


def test_a_sample_with_no_key_missing_is_not_read_and_one_lacking_some_gets_only_those(monkeypatch):
    writes: list = []
    read: list = []
    image = Image.new('RGB', (8, 8), (10, 120, 200))
    full = dict.fromkeys(METRIC_FIELDS, 1.0)
    samples = [
        SimpleNamespace(
            id=1,
            filepath='typed',
            metadata={**full, 'contrast': 'high'},
        ),  # something else, nothing missing
        SimpleNamespace(id=2, filepath='partly', metadata={'brightness': 0.25, 'entropy': None}),
    ]
    ds = dataset(monkeypatch, Client({'brightness': 'number', 'contrast': 'unknown'}), samples, writes)

    def load(path):
        read.append(path)
        return image

    ds.compute_metrics(image_loader=load)
    assert read == ['partly']
    values = compute_image_metrics(image)
    assert writes == [{2: {name: values[name] for name in METRIC_FIELDS if name != 'brightness'}}]
