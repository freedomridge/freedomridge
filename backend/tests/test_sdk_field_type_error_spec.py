"""The SDK's side of "a write keeps a field's type" (contract g15, pull request A, rule 1.3 and the routes of 1.5 the
SDK drives): a refused write raises `fridge.FieldTypeError`, a `requests.HTTPError` with `.fields`, the answer's list
of fields at fault. Written from the contract, not from the code.

Two kinds of test, as the SDK's tests here are: a client whose session is a stand-in answering the refusal (no
database), and the SDK driven as a script drives it with its requests served by the app in the test's own process
(test_protected_metadata_keys_spec.sdk: the region tests' world, a database of its own per test). The SDK suite run
against a live server (python/fridge/test_sdk.py) is not added to: a stored value that does not fit can't be planted
from outside a server.

Where the contract leaves a point open, these tests read it this way:
- `.fields` is the refusal's `fields` list as the server sent it.
- set_values, set_values_per_sample and set_values_per_sample_multi raise it both when they would wait (a request
  answered inline) and with wait=False (the request for a job), and no job is made.
- add_samples_from (1.5, a dataset copy) raises it when a source value does not fit the destination's field, and
  converts a number text into the destination's number field as any write does.
"""

import asyncio
import json
import os
from typing import Any, cast
from unittest.mock import Mock

import fridge
import pytest
import requests
from fridge.core.client import Client
from fridge.core.dataset import Dataset

from backend.tests import test_regions_spec, test_upgrade_paths
from backend.tests.test_protected_metadata_keys_spec import sdk
from backend.tests.test_regions_spec import Regions
from backend.tests.test_write_keeps_type_spec import bulk_jobs, everything, field_type, held, make, plant

database = test_upgrade_paths.database
regions_world = test_regions_spec.regions_world
needs_database = pytest.mark.skipif(
    not (os.getenv('FRIDGE_TEST_POSTGRES_DSN') and os.getenv('FRIDGE_TEST_POSTGRES_CONTAINER')),
    reason='Requires disposable PostgreSQL',
)

REFUSAL = {
    'detail': "Field n (number): 1 value does not fit, e.g. 'cheap' in a.jpg. Change the field's type, or clear the "
    "field. Retrying won't pass.",
    'code': 'value_does_not_fit',
    'fields': [{'field': 'n', 'type': 'number', 'count': 1, 'sample': {'filepath': 'a.jpg'}, 'value': 'cheap'}],
}


def field_type_error() -> type:
    """fridge.FieldTypeError, which the contract names."""
    error = getattr(fridge, 'FieldTypeError', None)
    assert error is not None, 'the SDK has no fridge.FieldTypeError'
    return error


def test_fridge_field_type_error_is_a_requests_http_error():
    assert issubclass(field_type_error(), requests.HTTPError)


# --- A client whose session answers the refusal ---


def refused_answer() -> requests.Response:
    response = requests.Response()
    response.status_code = 422
    response.reason = 'Unprocessable Content'
    response.url = 'http://test.invalid/api/datasets/7/samples'
    response.headers['Content-Type'] = 'application/json'
    response._content = json.dumps(REFUSAL).encode()
    response.encoding = 'utf-8'
    return response


def answering_client() -> Client:
    client = Client.__new__(Client)
    client.base_url = 'http://test.invalid/api'
    client.session = Mock()
    client.session.post.return_value = refused_answer()
    client.session.patch.return_value = refused_answer()
    return client


CALLS = {
    'add_samples': lambda client: client.add_samples(7, [{'filepath': 'a.jpg', 'metadata': {'n': 'cheap'}}]),
    'update_sample': lambda client: client.update_sample(7, 1, metadata={'n': 'cheap'}),
    'bulk_set_metadata': lambda client: client.bulk_set_metadata(7, [1], metadata={'n': 'cheap'}),
    'bulk_set_metadata-per-sample': lambda client: client.bulk_set_metadata(
        7,
        updates=[{'sample_id': 1, 'metadata': {'n': 'cheap'}}],
    ),
}


@pytest.mark.parametrize('call', list(CALLS))
def test_a_refused_write_raises_field_type_error_with_the_answers_fields(call):
    error_type = field_type_error()
    with pytest.raises(error_type) as raised:
        CALLS[call](answering_client())
    error = raised.value
    assert isinstance(error, requests.HTTPError)
    assert cast('Any', error).fields == REFUSAL['fields']
    assert error.response is not None and error.response.status_code == 422


# --- The SDK as a script drives it, served by the app ---


def raises_field_type_error(call: Any, name: str) -> Any:
    """The SDK call raises fridge.FieldTypeError naming `name` among its fields; returns the error."""
    try:
        call()
    except requests.HTTPError as error:
        assert isinstance(error, field_type_error()), f'a plain HTTPError, not fridge.FieldTypeError: {error}'
        fields = cast('Any', error).fields
        assert name in [item['field'] for item in fields], fields
        return error
    raise AssertionError('the SDK call was accepted')


async def numbers(r: Regions) -> tuple[int, dict[str, int]]:
    dataset_id, ids = await make(r, 'sdk-numbers', {'a.jpg': {'n': 1, 'note': 'a'}, 'b.jpg': {'n': 2, 'note': 'b'}})
    assert await field_type(r, dataset_id, 'n') == 'number'
    return dataset_id, ids


@needs_database
def test_add_samples_refused_raises_field_type_error_and_writes_nothing(regions_world, monkeypatch):
    async def scenario(r):
        dataset_id, _ = await numbers(r)
        before = await everything(r, dataset_id)
        sdk(r, asyncio.get_running_loop(), monkeypatch)

        def script() -> None:
            ds = Dataset('sdk-numbers')
            good = fridge.Sample(filepath='c.jpg', metadata={'n': 3})
            bad = fridge.Sample(filepath='d.jpg', metadata={'n': 'cheap'})
            error = raises_field_type_error(lambda: ds.add_samples([good, bad]), 'n')
            [item] = error.fields
            assert (item['type'], item['value'], item['sample']) == ('number', 'cheap', {'filepath': 'd.jpg'}), item

        await asyncio.to_thread(script)
        assert await everything(r, dataset_id) == before

    regions_world(scenario)


@needs_database
def test_sample_save_of_a_value_that_does_not_fit_raises_field_type_error(regions_world, monkeypatch):
    async def scenario(r):
        dataset_id, _ = await numbers(r)
        before = await everything(r, dataset_id)
        sdk(r, asyncio.get_running_loop(), monkeypatch)

        def script() -> None:
            sample = Dataset('sdk-numbers')['b.jpg']
            sample.metadata['n'] = 'cheap'
            raises_field_type_error(sample.save, 'n')

        await asyncio.to_thread(script)
        assert await everything(r, dataset_id) == before

    regions_world(scenario)


@needs_database
def test_sample_save_of_a_sample_holding_a_value_that_does_not_fit_with_another_key_changed_passes(
    regions_world,
    monkeypatch,
):
    """Rule 1.8 through the SDK: save() sends the whole metadata, the stored value among it, unchanged."""

    async def scenario(r):
        dataset_id, ids = await numbers(r)
        await plant(r, ids['b.jpg'], 'n', 'cheap')
        sdk(r, asyncio.get_running_loop(), monkeypatch)

        def script() -> None:
            sample = Dataset('sdk-numbers')['b.jpg']
            sample.metadata['note'] = 'changed'
            sample.save()

        await asyncio.to_thread(script)
        assert await held(r, dataset_id, 'b.jpg', 'n') == '"cheap"'
        assert await held(r, dataset_id, 'b.jpg', 'note') == '"changed"'

    regions_world(scenario)


SETTERS = {
    'set_values': lambda ds, ids, wait: ds.set_values([ids['b.jpg']], 'n', 'cheap', wait=wait),
    'set_values_per_sample': lambda ds, ids, wait: ds.set_values_per_sample('n', {ids['b.jpg']: 'cheap'}, wait=wait),
    'set_values_per_sample_multi': lambda ds, ids, wait: ds.set_values_per_sample_multi(
        {ids['b.jpg']: {'n': 'cheap', 'note': 'changed'}},
        wait=wait,
    ),
}


@needs_database
@pytest.mark.parametrize('wait', [True, False], ids=['waiting', 'as-a-job'])
@pytest.mark.parametrize('setter', list(SETTERS))
def test_the_sdks_bulk_setters_refused_raise_field_type_error_and_make_no_job(regions_world, monkeypatch, setter, wait):
    async def scenario(r):
        dataset_id, ids = await numbers(r)
        before, jobs_before = await everything(r, dataset_id), await bulk_jobs(r)
        sdk(r, asyncio.get_running_loop(), monkeypatch)

        def script() -> None:
            ds = Dataset('sdk-numbers')
            raises_field_type_error(lambda: SETTERS[setter](ds, ids, wait), 'n')

        await asyncio.to_thread(script)
        assert await everything(r, dataset_id) == before
        assert await bulk_jobs(r) == jobs_before

    regions_world(scenario)


# --- 1.5 A dataset copy (add_samples_from) onto a field of another type ---


async def source_and_destination(r: Regions, source: dict[str, Any], destination: Any) -> tuple[int, int]:
    """A source dataset whose samples hold `source` ({filepath: n}) and a destination whose one sample holds
    `destination` under `n`."""
    source_id, _ = await make(r, 'sdk-source', {filepath: {'n': value} for filepath, value in source.items()})
    destination_id, _ = await make(r, 'sdk-destination', {'d0.jpg': {'n': destination}})
    return source_id, destination_id


def copy() -> Any:
    return Dataset('sdk-destination').add_samples_from(Dataset('sdk-source'))


@needs_database
def test_a_copy_whose_source_value_does_not_fit_the_destinations_field_raises_field_type_error(
    regions_world,
    monkeypatch,
):
    async def scenario(r):
        _, destination_id = await source_and_destination(r, {'s1.jpg': 'abc', 's2.jpg': '5'}, 1)
        assert await field_type(r, destination_id, 'n') == 'number'
        before = await everything(r, destination_id)
        sdk(r, asyncio.get_running_loop(), monkeypatch)
        await asyncio.to_thread(lambda: raises_field_type_error(copy, 'n'))
        assert await everything(r, destination_id) == before

    regions_world(scenario)


@needs_database
def test_a_copy_of_number_texts_into_a_number_field_stores_numbers(regions_world, monkeypatch):
    async def scenario(r):
        source_id, destination_id = await source_and_destination(r, {'s1.jpg': '4', 's2.jpg': '5'}, 1)
        assert await field_type(r, source_id, 'n') == 'string'
        sdk(r, asyncio.get_running_loop(), monkeypatch)
        result = await asyncio.to_thread(copy)
        assert result['added'] == 2, result
        assert [await held(r, destination_id, filepath, 'n') for filepath in ('s1.jpg', 's2.jpg')] == ['4', '5']

    regions_world(scenario)


@needs_database
def test_a_copy_of_numbers_into_a_text_field_stores_them_as_sent(regions_world, monkeypatch):
    """A pin: a text field takes any single value."""

    async def scenario(r):
        _, destination_id = await source_and_destination(r, {'s1.jpg': 4, 's2.jpg': 5.5}, 'text')
        sdk(r, asyncio.get_running_loop(), monkeypatch)
        result = await asyncio.to_thread(copy)
        assert result['added'] == 2, result
        assert [await held(r, destination_id, filepath, 'n') for filepath in ('s1.jpg', 's2.jpg')] == ['4', '5.5']
        assert await field_type(r, destination_id, 'n') == 'string'

    regions_world(scenario)
