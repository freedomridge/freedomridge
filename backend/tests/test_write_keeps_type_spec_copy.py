"""A write keeps a field's type (contract g15, pull request A), part five: rule 1.13 where the types are named by the
SDK and by the copies (`Dataset.add_samples`, the client's `add_samples`, `Dataset.add_samples_from`,
`sync_between_instances` and scripts/copy_objects.py), and what a copy then keeps. Written from the contract, not
from the code; the helpers and how the contract is read are in test_write_keeps_type_spec.py.

The SDK runs as a script runs it, its requests answered by the app in the test's own process
(test_protected_metadata_keys_spec.AsgiAdapter: the region tests' world, a database of its own per test). What the
SDK sends is read from the requests that adapter is handed. The SDK's calls that name `field_types`, a parameter main
does not have, are made through `cast('Any', ...)`, so that the file type-checks on both.

Where the contract leaves a point open, these tests read it this way:
- "The types of that batch's fields": for each request that adds a batch to the copy, the source's type of each
  metadata key its samples carry, for the six types only; a field the source types `unknown` is left out, and the
  map is exactly that (nothing for a field the batch does not carry). The source here carries every key on every
  sample, so a batch split into several requests by the copy sends the same map with each.
- `sync_between_instances` is run in process with both ends on the one test server: the source end is the SDK's
  Client with its dataset lookup sent to the source dataset (the module looks both ends up by one name), both ends
  signed in by API token. `python -m` is not run: its `main` only parses the arguments for `sync`. A second server
  is not stood up.
- A copy "refused" raises fridge.FieldTypeError (test_sdk_field_type_error_spec), naming the field.
- scripts/copy_objects.py's answer for a value its destination's field does not take is an exception (or an exit)
  whose text carries 1.3's code `value_does_not_fit` and the field, never a database error; nothing of the refused
  batch is inserted (since pinned, "(spec 2)").
- 1.13's J3 (a source type that is not one of the six): the server's records hold only the six and `unknown`
  (`dataset_fields_type_check`), so only `unknown` is planted here; a source text field the schema shows as a list
  of choices (`enum`) is copied as text.
"""

import argparse
import asyncio
import json
from typing import Any, Optional, cast
from unittest.mock import Mock
from urllib.parse import urlsplit

import asyncpg
import fridge
import pytest
import requests
from fridge import sync_between_instances
from fridge.core.client import Client
from fridge.core.dataset import Dataset

from backend import index_jobs
from backend.tests import job_helpers, test_regions_spec, test_upgrade_paths
from backend.tests import test_write_keeps_type_spec as spec
from backend.tests.test_access_rule_spec import ADMIN
from backend.tests.test_protected_metadata_keys_spec import AsgiAdapter, sdk
from backend.tests.test_regions_spec import Regions, post
from backend.tests.test_sdk_field_type_error_spec import field_type_error
from backend.tests.test_write_keeps_type_spec import Metadata, field_type, held, make, patch, plant
from scripts import copy_objects

database = test_upgrade_paths.database
regions_world = test_regions_spec.regions_world
pytestmark = spec.pytestmark

SIX = ('number', 'string', 'boolean', 'datetime', 'list', 'object')


# --- The SDK names the types ---


def test_1_13_the_clients_add_samples_sends_field_types():
    """The client's add_samples sends the map as the request's `field_types` (no database: a stand-in session)."""
    client = Client.__new__(Client)
    client.base_url = 'http://test.invalid/api'
    answer = Mock(ok=True, status_code=200)
    answer.json.return_value = {'message': 'Added 1 samples', 'ids': [1]}
    client.session = Mock()
    client.session.post.return_value = answer
    samples = [{'filepath': 'a.jpg', 'metadata': {'n': '4'}}]
    cast('Any', client).add_samples(7, samples, field_types={'n': 'number'})
    sent = client.session.post.call_args.kwargs['json']
    assert sent['field_types'] == {'n': 'number'}, sent
    assert sent['samples'] == samples, sent


def test_1_13_dataset_add_samples_names_the_types_and_the_server_types_by_them(regions_world, monkeypatch):
    """An importer that wants its field a number whatever its first batch holds: "4" named `number` is stored as 4."""

    async def scenario(r):
        dataset_id, _ = await make(r, 'sdk-named', {'a.jpg': {'note': 'a'}})
        sdk(r, asyncio.get_running_loop(), monkeypatch)

        def script() -> None:
            ds = cast('Any', Dataset('sdk-named'))
            ds.add_samples([fridge.Sample(filepath='b.jpg', metadata={'fresh': '4'})], field_types={'fresh': 'number'})

        await asyncio.to_thread(script)
        assert await field_type(r, dataset_id, 'fresh') == 'number'
        assert await held(r, dataset_id, 'b.jpg', 'fresh') == '4'

    regions_world(scenario)


class Recording(AsgiAdapter):
    """AsgiAdapter that keeps each request's method, path and JSON body."""

    def __init__(self, loop: asyncio.AbstractEventLoop, client: Any):
        super().__init__(loop, client)
        self.sent: list[tuple[str, str, Any]] = []

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):  # type: ignore[override]
        body = request.body
        try:
            decoded = json.loads(body) if body else None
        except ValueError:
            decoded = None
        self.sent.append((request.method, urlsplit(str(request.url)).path, decoded))
        return super().send(request, stream=stream, timeout=timeout, verify=verify, cert=cert, proxies=proxies)


def recording_sdk(r: Regions, loop: asyncio.AbstractEventLoop, monkeypatch: Any) -> Recording:
    """The SDK's global client, signed in with the admin's API token, its requests served by the app and kept."""
    from fridge.core import client as client_module

    client = Client('http://test/api', api_token=r.tokens[ADMIN])
    adapter = Recording(loop, r.client)
    client.session.mount('http://test', adapter)
    monkeypatch.setattr(client_module, '_client', client)
    return adapter


def copy(source: str, destination: str, batch_size: int) -> Any:
    return Dataset(destination).add_samples_from(Dataset(source), batch_size=batch_size)


# A source whose text field `code` holds numbers in the samples written (and copied) first and texts later, a number
# field `n`, a yes/no field `flag` and a field `later` that holds only null (no type, `unknown`).
NUMBERS_FIRST: dict[str, Metadata] = {
    's1.jpg': {'code': 1, 'n': 1, 'flag': True, 'later': None},
    's2.jpg': {'code': 2, 'n': 2, 'flag': False, 'later': None},
    's3.jpg': {'code': 3, 'n': 3, 'flag': True, 'later': None},
    's4.jpg': {'code': 'x', 'n': 4, 'flag': False, 'later': None},
    's5.jpg': {'code': 'y', 'n': 5, 'flag': True, 'later': None},
}
SOURCE_TYPES = {'code': 'string', 'n': 'number', 'flag': 'boolean', 'later': 'unknown'}


async def source(r: Regions, name: str = 'copy-source') -> int:
    """NUMBERS_FIRST written in one request (so `code` is a text field), its types checked."""
    source_id, _ = await make(r, name, NUMBERS_FIRST)
    for field, kind in SOURCE_TYPES.items():
        assert await field_type(r, source_id, field) == kind, field
    return source_id


def test_1_13_add_samples_from_sends_with_each_batch_the_sources_types_of_its_fields(regions_world, monkeypatch):
    """Each request that adds a batch to the copy names the source's types of the batch's fields; `later`, whose
    type is `unknown`, is not named."""

    async def scenario(r):
        await source(r)
        destination_id, _ = await make(r, 'copy-destination', {})
        adapter = recording_sdk(r, asyncio.get_running_loop(), monkeypatch)
        await asyncio.to_thread(copy, 'copy-source', 'copy-destination', 2)
        adding = [
            body
            for method, path, body in adapter.sent
            if method == 'POST' and path == f'/api/datasets/{destination_id}/samples'
        ]
        assert len(adding) >= 3, adapter.sent
        expected = {field: kind for field, kind in SOURCE_TYPES.items() if kind in SIX}
        for body in adding:
            carried = {key for sample in body['samples'] for key in sample.get('metadata', {})}
            assert carried == set(SOURCE_TYPES), carried
            assert body.get('field_types') == expected, body.get('field_types')

    regions_world(scenario)


# --- What a copy then keeps ---


@pytest.mark.parametrize('batch_size', [1, 2, 3])
def test_1_13_a_copy_into_a_dataset_without_its_fields_keeps_the_sources_types_whatever_its_batches(
    regions_world,
    monkeypatch,
    batch_size,
):
    """The source's text field holds numbers in the batches copied first: the copy is never refused, its `code` is a
    text field holding each value as sent, and every field has the source's type."""

    async def scenario(r):
        await source(r)
        destination_id, _ = await make(r, 'copy-destination', {})
        sdk(r, asyncio.get_running_loop(), monkeypatch)
        result = await asyncio.to_thread(copy, 'copy-source', 'copy-destination', batch_size)
        assert result['added'] == len(NUMBERS_FIRST), result
        for field, kind in SOURCE_TYPES.items():
            assert await field_type(r, destination_id, field) == kind, field
        for filepath, metadata in NUMBERS_FIRST.items():
            assert await held(r, destination_id, filepath, 'code') == json.dumps(metadata['code']), filepath

    regions_world(scenario)


@pytest.mark.parametrize('batch_size', [1, 2])
def test_1_13_a_copy_of_images_and_objects_keeps_a_text_parent_id_among_numbers(regions_world, monkeypatch, batch_size):
    """Paths contract 5.4 as it stood: the source's `parent_id` is a text field (its objects name their images by id,
    one names `abc`); the copy writes every image first and then the objects in batches, and keeps `abc` as it is in
    a text field, the others naming the copies of their images."""

    async def scenario(r):
        images: dict[str, Metadata] = {'i1.jpg': {'kind': 'image'}, 'i2.jpg': {'kind': 'image'}}
        source_id, ids = await make(r, 'copy-source', images)
        objects = [
            {'filepath': 'o1.jpg', 'media_type': 'object', 'metadata': {'parent_id': ids['i1.jpg']}},
            {'filepath': 'o2.jpg', 'media_type': 'object', 'metadata': {'parent_id': ids['i2.jpg']}},
            {'filepath': 'o3.jpg', 'media_type': 'object', 'metadata': {'parent_id': 'abc'}},
        ]
        added = await post(r, f'/api/datasets/{source_id}/samples', {'samples': objects})
        assert added.status_code == 200, added.text
        assert await field_type(r, source_id, 'parent_id') == 'string'
        destination_id, _ = await make(r, 'copy-destination', {})
        sdk(r, asyncio.get_running_loop(), monkeypatch)
        result = await asyncio.to_thread(copy, 'copy-source', 'copy-destination', batch_size)
        assert result['added'] == 5, result
        copied = await spec.ids_of(r, destination_id)
        assert await held(r, destination_id, 'o3.jpg', 'parent_id') == '"abc"'
        assert await held(r, destination_id, 'o1.jpg', 'parent_id') == str(copied['i1.jpg'])
        assert await field_type(r, destination_id, 'parent_id') == 'string'

    regions_world(scenario)


def test_1_13_a_copy_into_a_dataset_whose_field_has_another_type_is_judged_by_that_type(regions_world, monkeypatch):
    """The destination's `code` is a number field: the batch holding the source's texts is refused, naming `code`,
    and the batches before it are written."""

    async def scenario(r):
        await source(r)
        destination_id, _ = await make(r, 'copy-destination', {'d0.jpg': {'code': 0}})
        assert await field_type(r, destination_id, 'code') == 'number'
        sdk(r, asyncio.get_running_loop(), monkeypatch)

        def script() -> Optional[BaseException]:
            try:
                copy('copy-source', 'copy-destination', 3)
            except requests.HTTPError as error:
                return error
            return None

        error = await asyncio.to_thread(script)
        assert error is not None, 'the copy was accepted'
        assert isinstance(error, field_type_error()), error
        assert 'code' in [item['field'] for item in cast('Any', error).fields], error
        copied = await spec.ids_of(r, destination_id)
        assert {'s1.jpg', 's2.jpg', 's3.jpg'} <= set(copied), sorted(copied)  # the first batch: numbers
        assert not {'s4.jpg', 's5.jpg'} & set(copied), sorted(copied)  # the batch with the texts
        assert await field_type(r, destination_id, 'code') == 'number'

    regions_world(scenario)


def test_1_13_a_copy_of_a_source_field_holding_an_object_beside_text_is_refused_naming_the_field(
    regions_world,
    monkeypatch,
):
    """What an older first write left in the source (put in by SQL): a text field `meta` that holds an object too. The
    copy, which names `meta` a text field, is refused and the answer names `meta`; nothing is added."""

    async def scenario(r):
        source_id, ids = await make(r, 'copy-source', {'s1.jpg': {'meta': 'a'}, 's2.jpg': {'meta': 'b'}})
        await plant(r, ids['s2.jpg'], 'meta', {'k': 1})
        assert await field_type(r, source_id, 'meta') == 'string'
        destination_id, _ = await make(r, 'copy-destination', {})
        sdk(r, asyncio.get_running_loop(), monkeypatch)

        def script() -> Optional[BaseException]:
            try:
                copy('copy-source', 'copy-destination', 500)
            except requests.HTTPError as error:
                return error
            return None

        error = await asyncio.to_thread(script)
        assert error is not None, 'the copy was accepted'
        assert isinstance(error, field_type_error()), error
        assert 'meta' in [item['field'] for item in cast('Any', error).fields], error
        assert await spec.ids_of(r, destination_id) == {}

    regions_world(scenario)


# --- sync_between_instances ---


def test_1_13_sync_between_instances_gives_the_targets_fields_the_sources_types(regions_world, monkeypatch):
    """Run with batches of two: the source's text field `code` holds numbers in the first batches and is a text field
    on the target; its other fields have the source's types too."""

    async def scenario(r):
        await source(r, 'sync-source')
        loop = asyncio.get_running_loop()
        made: list[Client] = []

        class InProcess(Client):
            def login(self, username, password):
                return None  # signed in by its API token

        class SourceEnd(InProcess):
            def get_dataset(self, name):
                return super().get_dataset('sync-source')

        def connect(url: str, *args: Any, **kwargs: Any) -> Client:
            kind = SourceEnd if not made else InProcess
            client = kind('http://test/api', api_token=r.tokens[ADMIN])
            client.session.mount('http://test', AsgiAdapter(loop, r.client))
            made.append(client)
            return client

        monkeypatch.setattr(sync_between_instances, 'Client', connect)
        target_id = await asyncio.to_thread(
            sync_between_instances.sync,
            'http://source/api',
            'http://target/api',
            'sync-copy',
            batch_size=2,
            skip_embeddings=True,
            skip_hashes=True,
        )
        assert await r.database.fetchval('SELECT name FROM datasets WHERE id = $1', target_id) == 'sync-copy'
        for field, kind in SOURCE_TYPES.items():
            assert await field_type(r, target_id, field) == kind, field
        assert await held(r, target_id, 's4.jpg', 'code') == '"x"'

    regions_world(scenario)


# --- scripts/copy_objects.py ---


async def crops(r: Regions, codes: list[Any], destination_code: Optional[Any] = None) -> tuple[int, int]:
    """An image dataset `objects-dest` (two images, each with `grade` when `destination_code` is given) and a crops
    dataset `objects-src`, one crop of img-1 a value of `codes`. Returns both ids."""
    images: dict[str, Metadata] = {'img-1.jpg': {'colour': 'red'}, 'img-2.jpg': {'colour': 'blue'}}
    if destination_code is not None:
        for metadata in images.values():
            metadata['grade'] = destination_code
    destination_id, image_ids = await make(r, 'objects-dest', images)
    rows: dict[str, Metadata] = {
        f'crop-{k}.jpg': {'label': 'car', 'grade': code, 'parent_id': image_ids['img-1.jpg']}
        for k, code in enumerate(codes)
    }
    source_id, _ = await make(r, 'objects-src', rows)
    return destination_id, source_id


async def copy_crops(r: Regions) -> None:
    r.monkeypatch.setattr(copy_objects, 'DATABASE_URL', r.url)
    await copy_objects.run(
        argparse.Namespace(src_dataset='objects-src', dest_dataset='objects-dest', field='clip_obj', no_viz=True),
    )


async def objects_in(r: Regions, dataset_id: int) -> int:
    return await r.database.fetchval(
        "SELECT count(*) FROM samples WHERE dataset_id = $1 AND media_type = 'object'",
        dataset_id,
    )


def test_1_13_copy_objects_gives_the_copys_fields_the_sources_types(regions_world):
    """The crops' `grade` is a text field whose stored values are numbers (the crop that made it text had its
    `grade` removed since): the objects' `grade` in the image dataset is a text field too."""

    async def scenario(r):
        destination_id, source_id = await crops(r, [1, 2, 'x'])
        source_ids = await spec.ids_of(r, source_id)
        removed = await patch(r, source_id, source_ids['crop-2.jpg'], {'remove_metadata_keys': ['grade']})
        assert removed.status_code == 200, removed.text
        assert await field_type(r, source_id, 'grade') == 'string'
        await copy_crops(r)
        assert await objects_in(r, destination_id) == 3
        assert await field_type(r, destination_id, 'grade') == 'string'
        assert await held(r, destination_id, 'crop-0.jpg', 'grade') == '1'

    regions_world(scenario)


async def refused_copy(r: Regions, capsys: Any) -> None:
    """The script run, answering 1.3's refusal, never a database error: (spec 2) an error or an exit whose text
    carries `value_does_not_fit` and the field."""
    try:
        await copy_crops(r)
    except BaseException as error:  # an exception or an exit
        assert not isinstance(error, asyncpg.PostgresError), f'the database answered first: {error!r}'
        captured = capsys.readouterr()
        said = f'{error!r} {error} {captured.out} {captured.err}'
        assert 'value_does_not_fit' in said, said
        text = f'{error!r} {error}'
        assert 'value_does_not_fit' in text and 'grade' in text, ('the error itself names the code and the field', text)
        return
    raise AssertionError('the copy was accepted')


@pytest.mark.parametrize('promoted', [False, True], ids=['number-field', 'promoted-number-field'])
def test_1_13_copy_objects_judges_before_it_inserts(regions_world, capsys, promoted):
    """Review 7, C1: the image dataset's `grade` is a number field (indexed, in one case) and a crop's `grade` is
    "abc": the script answers with 1.3's refusal, never the index's own error, and inserts no object."""

    async def scenario(r):
        destination_id, _ = await crops(r, ['abc'], destination_code=1)
        assert await field_type(r, destination_id, 'grade') == 'number'
        if promoted:
            asked = await r.call(
                ADMIN,
                'POST',
                f'/api/datasets/{destination_id}/fields/grade/promote',
                params={'wait': 'false'},
            )
            assert asked.status_code in (200, 202), asked.text
            assert (await job_helpers.finish(r.database, index_jobs.FIELD_KIND))['state'] == 'succeeded'
        await refused_copy(r, capsys)
        assert await objects_in(r, destination_id) == 0

    regions_world(scenario)
