"""A write keeps a field's type (contract g15, pull request A: rules 1.1 to 1.11 but 1.12, and rules 2.3 to 2.5),
tested where a caller meets it: the HTTP API signed in with real API tokens (the region tests' world: a database of
its own per test), each stored value read back as the database spells it (4 and 4.0 apart, a text with its quotes),
the field's type as the schema serves it, the statistics' kept list of values, and the SDK
(test_sdk_field_type_error_spec.py). Written from the contract, not from the code.

This file holds the shared helpers and rules 1.1 to 1.4: what fits, the conversions of the table in 1.2 and their
stored form, the refused texts, the whole-request rule and the 422's body of 1.3, and a field's first write (1.4).
The routes of 1.5 and rules 1.6, 1.8, 1.10 and 1.11 are in test_write_keeps_type_spec_routes.py; 2.3 to 2.5 in
test_write_keeps_type_spec_stored.py.

Where the contract leaves a point open, these tests read it this way:
- "Stored as sent" and "the stored form" are compared as the text the database gives for the stored JSON value
  (`(metadata -> key)::text`), against the database's text for the same value sent as JSON.
- The 422 of 1.3 has exactly the keys `detail`, `code` and `fields` (since pinned, "(spec)"). An entry of `fields`
  has `field`, `type`, `count`, `sample` and `value`; an entry shows the value of the sample it names. A value that is
  not cut is the value itself with no `value_shortened`; a cut one is the first 200 characters of its JSON text, as a
  text, with `value_shortened` true (pinned).
- `detail` names the first five fields at fault in name order and, where there are more, says how many more ("1
  more", in a numeral or a word, after the fifth name); it ends with the two sentences (pinned).
- A same-value bulk-set over several samples counts one pair a sample (`count` 2 for two samples).
- 1.4's refused mix: its entry is exactly `{"field", "type": null, "kinds"}`, `kinds` the kinds found in name order
  (pinned); its detail is not asserted.
- Nothing of a refused request is written: its dataset's samples (metadata, own fields, tags, modification time),
  field records, statistics, vectors, tag registry, pending statistics blocks and jobs read the same before and after.
"""

import asyncio
import json
import os
import re
import time
from typing import Any, Optional

import httpx
import pytest

from backend import field_kinds, statistics
from backend.job_heartbeat import heartbeat_connector
from backend.job_runner import ServerWorker
from backend.tests import test_regions_spec, test_upgrade_paths
from backend.tests.test_access_rule_spec import ADMIN
from backend.tests.test_regions_spec import Regions, post

database = test_upgrade_paths.database
regions_world = test_regions_spec.regions_world
pytestmark = pytest.mark.skipif(
    not (os.getenv('FRIDGE_TEST_POSTGRES_DSN') and os.getenv('FRIDGE_TEST_POSTGRES_CONTAINER')),
    reason='Requires disposable PostgreSQL',
)

CODE = 'value_does_not_fit'
LAST_SENTENCE = "Change the field's type, or clear the field. Retrying won't pass."
ENTRY_KEYS = {'field', 'type', 'count', 'sample', 'value'}

Metadata = dict[str, Any]


# --- The world: datasets made and written through the API ---


def samples(rows: dict[str, Metadata]) -> list[dict[str, Any]]:
    return [{'filepath': filepath, 'metadata': metadata} for filepath, metadata in rows.items()]


async def add(r: Regions, dataset_id: int, rows: dict[str, Metadata], **options: Any) -> httpx.Response:
    """POST /samples of `rows` ({filepath: metadata}), with `on_duplicate` and the like in `options`."""
    return await post(r, f'/api/datasets/{dataset_id}/samples', {'samples': samples(rows), **options})


async def add_text(r: Regions, dataset_id: int, body: str) -> httpx.Response:
    """POST /samples with the body as JSON text, so that a number is sent exactly as written."""
    headers = {'Authorization': f'Bearer {r.tokens[ADMIN]}', 'Content-Type': 'application/json'}
    return await r.client.post(f'/api/datasets/{dataset_id}/samples', content=body.encode(), headers=headers)


async def patch(r: Regions, dataset_id: int, sample_id: int, body: dict[str, Any]) -> httpx.Response:
    return await r.call(ADMIN, 'PATCH', f'/api/datasets/{dataset_id}/samples/{sample_id}', json=body)


async def bulk_set(r: Regions, dataset_id: int, body: dict[str, Any]) -> httpx.Response:
    return await post(r, f'/api/datasets/{dataset_id}/samples/bulk-set', body)


async def ids_of(r: Regions, dataset_id: int) -> dict[str, int]:
    rows = await r.database.fetch('SELECT id, filepath FROM samples WHERE dataset_id = $1', dataset_id)
    return {row['filepath']: row['id'] for row in rows}


async def make(r: Regions, name: str, rows: dict[str, Metadata]) -> tuple[int, dict[str, int]]:
    """A dataset made through the API and filled with `rows` in one request; its samples' ids by filepath."""
    made = await post(r, '/api/datasets', {'name': name})
    assert made.status_code == 200, made.text
    dataset_id = made.json()['id']
    if rows:
        added = await add(r, dataset_id, rows)
        assert added.status_code == 200, added.text
    return dataset_id, await ids_of(r, dataset_id)


async def plant(r: Regions, sample_id: int, key: str, value: Any) -> None:
    """A value written into a sample's metadata by SQL, as no route may write it any more."""
    await r.database.execute(
        'UPDATE samples SET metadata = metadata || jsonb_build_object($2::text, $3::jsonb) WHERE id = $1',
        sample_id,
        key,
        value,
    )


async def held(r: Regions, dataset_id: int, filepath: str, key: str) -> Optional[str]:
    """The key's value in the sample at `filepath` as the database spells it; None when the key (or sample) isn't."""
    return await r.database.fetchval(
        'SELECT (metadata -> $3)::text FROM samples WHERE dataset_id = $1 AND filepath = $2',
        dataset_id,
        filepath,
        key,
    )


async def spelled(r: Regions, value: Any) -> str:
    """How the database spells `value` stored as sent (as JSON, by the same encoding the server's writes use); a JSON
    null under a key is spelled null."""
    if value is None:
        return 'null'
    return await r.database.fetchval('SELECT $1::jsonb::text', value)


async def read_metadata(r: Regions, dataset_id: int, sample_id: int) -> Metadata:
    """The sample's metadata as the API reads it back (samples/query)."""
    node = {'field': 'id', 'operator': 'in', 'value': [sample_id]}
    response = await post(r, f'/api/datasets/{dataset_id}/samples/query', {'filters': node, 'limit': 1})
    assert response.status_code == 200, response.text
    [item] = response.json()['items']
    return item['metadata']


async def field_type(r: Regions, dataset_id: int, name: str) -> Optional[str]:
    """The field's type as the schema serves it (`declared_type`); None when the schema lists no such field."""
    schema = await r.call(ADMIN, 'GET', f'/api/datasets/{dataset_id}/schema')
    assert schema.status_code == 200, schema.text
    found = [entry for entry in schema.json() if entry['name'] == name]
    return found[0].get('declared_type') if found else None


async def listed(r: Regions, dataset_id: int, name: str) -> Optional[list[str]]:
    """The field's listed values: the list the statistics keep (dataset_field_stats.unique_values)."""
    return await r.database.fetchval(
        'SELECT unique_values FROM dataset_field_stats WHERE dataset_id = $1 AND field_name = $2',
        dataset_id,
        name,
    )


async def refresh(r: Regions, dataset_id: int, *, field_kinds_too: bool = False) -> None:
    """A full statistics refresh of the dataset run to its end, as a runner slot runs it; it must succeed. With
    `field_kinds_too` the slot runs the dataset's field kinds checks too, with the real handler a runner has."""
    job = await statistics.request_refresh(r.database.pool, dataset_id, force=True)
    handlers: dict[str, Any] = {statistics.KIND: statistics.handler(r.database.pool)}
    policies = {statistics.KIND: statistics.POLICY}
    if field_kinds_too:
        handlers[field_kinds.KIND] = field_kinds.handler(r.database.pool)
        policies[field_kinds.KIND] = field_kinds.POLICY
    worker = ServerWorker(
        r.database.pool,
        handlers,
        heartbeat_connect=heartbeat_connector(r.url),
        policies=policies,
    )
    deadline = time.monotonic() + 30
    while True:
        assert time.monotonic() < deadline, 'the statistics job did not finish within 30 seconds'
        await worker.run_once()
        state = await r.database.fetchval('SELECT state FROM jobs WHERE id = $1', job['id'])
        if state in ('succeeded', 'failed', 'cancelled'):
            assert state == 'succeeded', ('the statistics refresh', state)
            return
        await asyncio.sleep(0)


# Everything of a dataset a write request could write (1.3: no sample, no field, no tag, no vector, no statistic).
WRITTEN = {
    'samples': 'SELECT id, filepath, metadata::text, local_metadata::text, tags, last_modified_at '
    'FROM samples WHERE dataset_id = $1 ORDER BY id',
    'fields': 'SELECT field_name, field_type, origin, is_promoted FROM dataset_fields WHERE dataset_id = $1 '
    'ORDER BY field_name',
    'statistics': 'SELECT field_name, field_type, sample_count, min_value, max_value, unique_values, values_complete '
    'FROM dataset_field_stats WHERE dataset_id = $1 ORDER BY field_name',
    'vectors': 'SELECT sample_id, field_name FROM embeddings WHERE dataset_id = $1 ORDER BY sample_id, field_name',
    'tags': 'SELECT field_name, tag FROM dataset_tags WHERE dataset_id = $1 ORDER BY field_name, tag',
    'pending statistics': 'SELECT block_id, field_names FROM dataset_stats_pending WHERE dataset_id = $1 '
    'ORDER BY block_id, transaction_id',
    'jobs': 'SELECT id, kind, state FROM jobs WHERE dataset_id = $1 ORDER BY id',
}


async def everything(r: Regions, dataset_id: int) -> dict[str, list[tuple]]:
    return {
        name: [tuple(row.values()) for row in await r.database.fetch(sql, dataset_id)] for name, sql in WRITTEN.items()
    }


async def bulk_jobs(r: Regions) -> int:
    return await r.database.fetchval("SELECT count(*) FROM jobs WHERE kind = 'bulk_mutation'")


# --- The refusal ---


def refusal(response: httpx.Response) -> dict[str, Any]:
    """The body of rule 1.3's refusal: a 422 whose code is value_does_not_fit, with exactly the keys `detail`,
    `code` and `fields` (spec)."""
    assert response.status_code == 422, ('expected the 422 of rule 1.3', response.status_code, response.text)
    body = response.json()
    assert isinstance(body, dict) and body.get('code') == CODE, body
    assert set(body) == {'detail', 'code', 'fields'}, body
    return body


def entry(body: dict[str, Any], name: str) -> dict[str, Any]:
    """The refusal's entry for the field `name`."""
    found = [item for item in body.get('fields', []) if item.get('field') == name]
    assert len(found) == 1, (name, body)
    return found[0]


def shows(item: dict[str, Any], sent: Any) -> None:
    """The entry shows the caller's own value: as sent, with no `value_shortened`; or, when its JSON text is over 200
    characters, the first 200 characters of that text, as a text, with `value_shortened` true (spec)."""
    if len(json.dumps(sent)) > 200:
        assert item.get('value_shortened') is True, item
        assert item['value'] == json.dumps(sent)[:200], item
    else:
        assert 'value_shortened' not in item, item
        assert item['value'] == sent and type(item['value']) is type(sent), (item, sent)


def refused_for(response: httpx.Response, name: str, field_type_: str, sent: Any, sample: dict[str, Any]) -> None:
    """Rule 1.3's 422 naming the one field at fault, its type, one value and the sample that sent it."""
    body = refusal(response)
    item = entry(body, name)
    assert item['type'] == field_type_, item
    assert item['count'] == 1, item
    assert item['sample'] == sample, item
    shows(item, sent)


# --- 1.1 A value that fits is stored as sent; and what fits each type ---

TYPED: Metadata = {
    'n': 1,
    'ok': True,
    'when': '2024-05-01T10:00:00Z',
    'items': ['a'],
    'shape': {'a': 1},
    'text': 'a',
}
TYPES = {'n': 'number', 'ok': 'boolean', 'when': 'datetime', 'items': 'list', 'shape': 'object', 'text': 'string'}


async def typed(r: Regions) -> int:
    """A dataset with a field of each type, each made by its first write."""
    dataset_id, _ = await make(r, 'typed', {'first.jpg': TYPED})
    for name, expected in TYPES.items():
        assert await field_type(r, dataset_id, name) == expected, name
    return dataset_id


FITS = [
    ('n', 2.5),
    ('n', -7),
    ('n', 12345678901234567890),
    ('ok', False),
    ('when', '2025-01-02T03:04:05+02:00'),
    ('items', [1, 'b']),
    ('items', []),
    ('shape', {'b': [1]}),
    ('text', 'b'),
    ('text', 4),
    ('text', 2.5),
    ('text', True),
    *[(name, None) for name in TYPES],
]


@pytest.mark.parametrize(('name', 'value'), FITS, ids=[f'{name}-{json.dumps(value)}' for name, value in FITS])
def test_1_1_a_value_that_fits_its_fields_type_is_stored_as_sent(regions_world, name, value):
    """A pin: a number fits a number field, true and false a yes/no field, an instant a datetime field, a list a list
    field, an object an object field, any single value a text field, and null every field."""

    async def scenario(r):
        dataset_id = await typed(r)
        response = await add(r, dataset_id, {'second.jpg': {name: value}})
        assert response.status_code == 200, response.text
        assert await held(r, dataset_id, 'second.jpg', name) == await spelled(r, value)
        assert await field_type(r, dataset_id, name) == TYPES[name]

    regions_world(scenario)


DOES_NOT_FIT = [
    ('n', True),
    ('n', [1]),
    ('n', {'a': 1}),
    ('n', 'abc'),
    ('n', '2024-05-01T10:00:00Z'),
    ('ok', 1),
    ('ok', 'yes'),
    ('when', 1700000000),
    ('when', ''),
    ('when', 'not a date'),
    ('when', True),
    ('items', 'a'),
    ('items', 3),
    ('items', {'a': 1}),
    ('shape', [1]),
    ('shape', 'a'),
    ('text', [1]),
    ('text', {'a': 1}),
]


@pytest.mark.parametrize(
    ('name', 'value'),
    DOES_NOT_FIT,
    ids=[f'{name}-{json.dumps(value)}' for name, value in DOES_NOT_FIT],
)
def test_1_3_a_value_of_another_kind_that_1_2_does_not_convert_is_refused_and_nothing_is_written(
    regions_world,
    name,
    value,
):
    """No list from one value, no date from a number, no number from true; a list or an object is refused even by a
    text field; `""` into a datetime field (the changelog's example) too."""

    async def scenario(r):
        dataset_id = await typed(r)
        before = await everything(r, dataset_id)
        response = await add(r, dataset_id, {'second.jpg': {name: value}})
        refused_for(response, name, TYPES[name], value, {'filepath': 'second.jpg'})
        assert await everything(r, dataset_id) == before

    regions_world(scenario)


# --- 1.2 The conversions ---


async def numbers(r: Regions) -> int:
    dataset_id, _ = await make(r, 'numbers', {'first.jpg': {'n': 1}})
    assert await field_type(r, dataset_id, 'n') == 'number'
    return dataset_id


def test_1_2_the_number_row_text_4_converts_and_text_07_is_refused(regions_world):
    async def scenario(r):
        dataset_id = await numbers(r)
        converted = await add(r, dataset_id, {'four.jpg': {'n': '4'}})
        assert converted.status_code == 200, converted.text
        assert await held(r, dataset_id, 'four.jpg', 'n') == '4'
        before = await everything(r, dataset_id)
        refused_for(
            await add(r, dataset_id, {'seven.jpg': {'n': '07'}}),
            'n',
            'number',
            '07',
            {'filepath': 'seven.jpg'},
        )
        assert await everything(r, dataset_id) == before

    regions_world(scenario)


def test_1_2_the_yes_no_row_texts_true_and_false_convert_and_text_True_is_refused(regions_world):
    async def scenario(r):
        dataset_id, _ = await make(r, 'yes-no', {'first.jpg': {'ok': True}})
        converted = await add(r, dataset_id, {'yes.jpg': {'ok': 'true'}, 'no.jpg': {'ok': 'false'}})
        assert converted.status_code == 200, converted.text
        assert await held(r, dataset_id, 'yes.jpg', 'ok') == 'true'
        assert await held(r, dataset_id, 'no.jpg', 'ok') == 'false'
        before = await everything(r, dataset_id)
        refused_for(
            await add(r, dataset_id, {'cap.jpg': {'ok': 'True'}}),
            'ok',
            'boolean',
            'True',
            {'filepath': 'cap.jpg'},
        )
        assert await everything(r, dataset_id) == before

    regions_world(scenario)


NUMBER_REFUSED: list[Any] = [
    '07',
    ' 4',
    '+4',
    '4.',
    '.5',
    '1e3',
    '1.5e-05',
    'NaN',
    'Infinity',
    '',
    '4\n',
    '٤',  # a digit of another script
    '1' * 400,  # a number past what a float holds
    '-07',
    '4 ',
    '0x10',
    True,
    False,
]


@pytest.mark.parametrize('value', NUMBER_REFUSED, ids=[repr(value)[:24] for value in NUMBER_REFUSED])
def test_1_2_a_text_that_is_not_a_plain_decimal_number_is_refused_by_a_number_field(regions_world, value):
    async def scenario(r):
        dataset_id = await numbers(r)
        before = await everything(r, dataset_id)
        refused_for(
            await add(r, dataset_id, {'second.jpg': {'n': value}}),
            'n',
            'number',
            value,
            {'filepath': 'second.jpg'},
        )
        assert await everything(r, dataset_id) == before

    regions_world(scenario)


BOOLEAN_REFUSED: list[Any] = ['True', 'TRUE', 'yes', '1', '0', ' true', 'true\n', 'false ', 1, 0]


@pytest.mark.parametrize('value', BOOLEAN_REFUSED, ids=[repr(value) for value in BOOLEAN_REFUSED])
def test_1_2_only_the_exact_texts_true_and_false_convert_for_a_yes_no_field(regions_world, value):
    async def scenario(r):
        dataset_id, _ = await make(r, 'yes-no', {'first.jpg': {'ok': True}})
        before = await everything(r, dataset_id)
        refused_for(
            await add(r, dataset_id, {'second.jpg': {'ok': value}}),
            'ok',
            'boolean',
            value,
            {'filepath': 'second.jpg'},
        )
        assert await everything(r, dataset_id) == before

    regions_world(scenario)


# Each text that converts, and the same number written as a JSON number: stored the same, compared as text.
STORED_FORMS = [
    ('4', '4'),
    ('4.0', '4.0'),
    ('4.50', '4.50'),
    ('-0', '-0'),
    ('0', '0'),
    ('-3.5', '-3.5'),
    ('-0.0', '-0.0'),
    ('12345678901234567890', '12345678901234567890'),
    ('1' + '0' * 300, '1' + '0' * 300),
    ('1000000000000000.0', '1000000000000000.0'),
    (
        '0.1000000000000000055511151231257827021181583404541015625',
        '0.1000000000000000055511151231257827021181583404541015625',
    ),
    ('0.30000000000000004441', '0.30000000000000004441'),
    ('123456789.123456789123456789', '123456789.123456789123456789'),
]


@pytest.mark.parametrize(('text', 'literal'), STORED_FORMS, ids=[text[:24] for text, _ in STORED_FORMS])
def test_1_2_a_converted_text_is_stored_as_the_same_number_sent_as_a_json_number_is_stored(
    regions_world,
    text,
    literal,
):
    """The pair is sent in one request written as JSON text (the number exactly as written), and the two stored
    values compared as the database spells them."""

    async def scenario(r):
        dataset_id = await numbers(r)
        body = (
            '{"samples": ['
            f'{{"filepath": "text.jpg", "metadata": {{"n": {json.dumps(text)}}}}}, '
            f'{{"filepath": "number.jpg", "metadata": {{"n": {literal}}}}}]}}'
        )
        response = await add_text(r, dataset_id, body)
        assert response.status_code == 200, response.text
        as_number = await held(r, dataset_id, 'number.jpg', 'n')
        assert await held(r, dataset_id, 'text.jpg', 'n') == as_number, (text, as_number)

    regions_world(scenario)


def test_1_2_the_yes_no_conversions_are_stored_as_true_and_false_sent_are(regions_world):
    async def scenario(r):
        dataset_id, _ = await make(r, 'yes-no', {'first.jpg': {'ok': True}})
        body = (
            '{"samples": [{"filepath": "t.jpg", "metadata": {"ok": "true"}}, '
            '{"filepath": "f.jpg", "metadata": {"ok": "false"}}, '
            '{"filepath": "tt.jpg", "metadata": {"ok": true}}, {"filepath": "ff.jpg", "metadata": {"ok": false}}]}'
        )
        response = await add_text(r, dataset_id, body)
        assert response.status_code == 200, response.text
        assert await held(r, dataset_id, 't.jpg', 'ok') == await held(r, dataset_id, 'tt.jpg', 'ok')
        assert await held(r, dataset_id, 'f.jpg', 'ok') == await held(r, dataset_id, 'ff.jpg', 'ok')

    regions_world(scenario)


def test_1_2_a_converted_number_is_what_the_statistics_count_and_list(regions_world):
    """After a write of the text "4" to a number field holding 1, the field's kept list holds 4 and its highest is 4."""

    async def scenario(r):
        dataset_id = await numbers(r)
        response = await add(r, dataset_id, {'four.jpg': {'n': '4'}})
        assert response.status_code == 200, response.text
        kept = await r.database.fetchrow(
            'SELECT unique_values, max_value FROM dataset_field_stats WHERE dataset_id = $1 AND field_name = $2',
            dataset_id,
            'n',
        )
        assert kept is not None
        assert '4' in (kept['unique_values'] or []), kept
        assert kept['max_value'] == 4, kept

    regions_world(scenario)


# --- 1.3 The whole request; the 422's body ---


async def whole_request_adding(r: Regions, dataset_id: int, ids: dict[str, int]) -> httpx.Response:
    """Good new samples with a new tag, a new field and a vector, and one sample whose value does not fit."""
    good = [
        {
            'filepath': f'good-{k}.jpg',
            'metadata': {'n': k, 'brand_new': 'x'},
            'tags': ['fresh'],
            'embeddings': {'clip': [1.0, 0.0]},
        }
        for k in range(3)
    ]
    bad = {'filepath': 'bad.jpg', 'metadata': {'n': 'cheap'}}
    return await post(r, f'/api/datasets/{dataset_id}/samples', {'samples': [*good, bad]})


async def whole_request_updating(r: Regions, dataset_id: int, ids: dict[str, int]) -> httpx.Response:
    rows: dict[str, Metadata] = {
        'a.jpg': {'n': 10, 'note': 'changed', 'brand_new': 'x'},
        'b.jpg': {'n': 'cheap', 'note': 'b'},
    }
    return await add(r, dataset_id, rows, on_duplicate='update')


async def whole_request_patching(r: Regions, dataset_id: int, ids: dict[str, int]) -> httpx.Response:
    return await patch(r, dataset_id, ids['a.jpg'], {'tags': ['fresh'], 'metadata': {'note': 'changed', 'n': 'cheap'}})


async def whole_request_per_sample(r: Regions, dataset_id: int, ids: dict[str, int]) -> httpx.Response:
    updates = [
        {'sample_id': ids['a.jpg'], 'metadata': {'note': 'changed', 'brand_new': 'x'}},
        {'sample_id': ids['b.jpg'], 'metadata': {'n': 'cheap'}},
    ]
    return await bulk_set(r, dataset_id, {'updates': updates})


WHOLE_REQUESTS = {
    'adding-samples': whole_request_adding,
    'adding-with-update': whole_request_updating,
    'one-samples-patch': whole_request_patching,
    'bulk-set-per-sample': whole_request_per_sample,
}


@pytest.mark.parametrize('request_name', list(WHOLE_REQUESTS))
def test_1_3_a_request_of_good_values_and_one_that_does_not_fit_writes_none_of_them(regions_world, request_name):
    async def scenario(r):
        dataset_id, ids = await make(r, 'whole', {'a.jpg': {'n': 1, 'note': 'a'}, 'b.jpg': {'n': 2, 'note': 'b'}})
        before = await everything(r, dataset_id)
        response = await WHOLE_REQUESTS[request_name](r, dataset_id, ids)
        assert entry(refusal(response), 'n')['type'] == 'number'
        assert await everything(r, dataset_id) == before

    regions_world(scenario)


def test_1_3_the_refusals_body_names_each_field_at_fault_in_name_order_with_its_count_sample_and_value(regions_world):
    async def scenario(r):
        dataset_id, _ = await make(r, 'body', {'first.jpg': {'zeta': 1, 'alpha': 1, 'mid': True, 'untouched': 'a'}})
        sent: dict[str, Metadata] = {
            's1.jpg': {'zeta': 'z1', 'alpha': 'bad', 'untouched': 'b'},
            's2.jpg': {'zeta': 'z2'},
            's3.jpg': {'alpha': 5},
            's4.jpg': {'mid': 'yes'},
        }
        response = await add(r, dataset_id, sent)
        body = refusal(response)
        assert set(body) == {'detail', 'code', 'fields'}, body
        assert [item['field'] for item in body['fields']] == ['alpha', 'mid', 'zeta'], body
        expected = {
            'alpha': ('number', 1, {'s1.jpg'}),
            'mid': ('boolean', 1, {'s4.jpg'}),
            'zeta': ('number', 2, {'s1.jpg', 's2.jpg'}),
        }
        for item in body['fields']:
            assert set(item) == ENTRY_KEYS, item  # none of these values is cut
            field_type_, count, at_fault = expected[item['field']]
            assert (item['type'], item['count']) == (field_type_, count), item
            assert set(item['sample']) == {'filepath'} and item['sample']['filepath'] in at_fault, item
            shows(item, sent[item['sample']['filepath']][item['field']])
        assert isinstance(body['detail'], str) and body['detail'].endswith(LAST_SENTENCE), body['detail']
        for name in ('alpha', 'mid', 'zeta'):
            assert name in body['detail'], (name, body['detail'])
        positions = [body['detail'].index(name) for name in ('alpha', 'mid', 'zeta')]
        assert positions == sorted(positions), ('the fields are named in name order', body['detail'])
        assert 'untouched' not in body['detail'], body['detail']

    regions_world(scenario)


def test_1_3_the_detail_names_at_most_five_fields_and_fields_lists_all_six(regions_world):
    """(spec) The detail names the first five fields in name order and says how many more there are."""

    async def scenario(r):
        names = ['aa_field', 'bb_field', 'cc_field', 'dd_field', 'ee_field', 'ff_field']
        dataset_id, _ = await make(r, 'six', {'first.jpg': {name: 1 for name in names}})
        body = refusal(await add(r, dataset_id, {'bad.jpg': {name: 'cheap' for name in names}}))
        assert [item['field'] for item in body['fields']] == names, body
        detail = body['detail']
        assert sum(name in detail for name in names) <= 5, detail
        assert all(name in detail for name in names[:5]) and names[5] not in detail, detail
        positions = [detail.index(name) for name in names[:5]]
        assert positions == sorted(positions), ('the first five, in name order', detail)
        assert re.search(r'\b(1|one)\b[^.]*\bmore\b', detail[positions[-1] :], re.IGNORECASE), ('how many more', detail)
        assert detail.endswith(LAST_SENTENCE), detail

    regions_world(scenario)


def test_1_3_a_value_whose_json_is_over_200_characters_is_shown_cut_and_marked(regions_world):
    async def scenario(r):
        dataset_id = await numbers(r)
        sent = 'x' * 500
        item = entry(refusal(await add(r, dataset_id, {'long.jpg': {'n': sent}})), 'n')
        assert item['value_shortened'] is True, item
        shows(item, sent)

    regions_world(scenario)


def test_1_3_the_refusal_shows_the_callers_value_never_the_stored_one(regions_world):
    """A sample holding a value that does not fit (planted by SQL), added again with update and another value that
    does not fit: the answer shows the value sent, and the stored one is nowhere in it."""

    async def scenario(r):
        dataset_id, ids = await make(r, 'stored', {'a.jpg': {'n': 1}, 'b.jpg': {'n': 2}})
        await plant(r, ids['b.jpg'], 'n', 'stored-secret')
        response = await add(r, dataset_id, {'b.jpg': {'n': 'sent-value'}}, on_duplicate='update')
        item = entry(refusal(response), 'n')
        assert item['value'] == 'sent-value', item
        assert 'stored-secret' not in response.text, response.text

    regions_world(scenario)


def test_1_3_a_same_value_bulk_set_on_two_samples_counts_two_pairs(regions_world):
    async def scenario(r):
        dataset_id, ids = await make(r, 'pairs', {'a.jpg': {'n': 1}, 'b.jpg': {'n': 2}})
        both = [ids['a.jpg'], ids['b.jpg']]
        item = entry(refusal(await bulk_set(r, dataset_id, {'sample_ids': both, 'metadata': {'n': 'cheap'}})), 'n')
        assert item['count'] == 2, item
        assert set(item['sample']) == {'id'} and item['sample']['id'] in both, item

    regions_world(scenario)


# --- 1.4 A field's first write ---


def test_1_4_a_new_field_never_converts_a_text_that_looks_like_a_number_makes_a_text_field(regions_world):
    """A pin."""

    async def scenario(r):
        dataset_id = await numbers(r)
        response = await add(r, dataset_id, {'second.jpg': {'fresh': '4'}, 'third.jpg': {'fresh': '07'}})
        assert response.status_code == 200, response.text
        assert await field_type(r, dataset_id, 'fresh') == 'string'
        assert await held(r, dataset_id, 'second.jpg', 'fresh') == '"4"'
        assert await held(r, dataset_id, 'third.jpg', 'fresh') == '"07"'

    regions_world(scenario)


def test_1_4_a_first_write_mixing_single_values_makes_a_text_field_holding_each_as_sent(regions_world):
    """A pin: numbers, text and true stay what they are in the text field the mix makes."""

    async def scenario(r):
        dataset_id = await numbers(r)
        sent: dict[str, Metadata] = {
            'a.jpg': {'mixed': 4},
            'b.jpg': {'mixed': 'four'},
            'c.jpg': {'mixed': True},
            'd.jpg': {'mixed': 2.5},
        }
        response = await add(r, dataset_id, sent)
        assert response.status_code == 200, response.text
        assert await field_type(r, dataset_id, 'mixed') == 'string'
        for filepath, metadata in sent.items():
            assert await held(r, dataset_id, filepath, 'mixed') == await spelled(r, metadata['mixed']), filepath

    regions_world(scenario)


MIXES: dict[str, tuple[Any, Any, list[str]]] = {  # the two values, and the kinds found, in name order
    'a-list-and-a-text': ([1], 'a', ['list', 'string']),
    'a-list-and-a-number': (['a'], 3, ['list', 'number']),
    'an-object-and-a-number': ({'a': 1}, 3, ['number', 'object']),
    'an-object-and-a-text': ({'a': 1}, 'a', ['object', 'string']),
    'a-list-and-an-object': ([1], {'a': 1}, ['list', 'object']),
}


@pytest.mark.parametrize('mix', list(MIXES))
def test_1_4_a_first_write_mixing_a_list_or_an_object_with_another_kind_is_refused(regions_world, mix):
    """Today such a write makes a text field holding both. Refused with 1.3's shape: `type` null, `kinds` in place of
    `value`; nothing written."""

    async def scenario(r):
        dataset_id = await numbers(r)
        first, second, kinds = MIXES[mix]
        before = await everything(r, dataset_id)
        body = refusal(await add(r, dataset_id, {'a.jpg': {'mixed': first}, 'b.jpg': {'mixed': second}}))
        item = entry(body, 'mixed')
        assert item['type'] is None, item
        assert 'value' not in item, item
        assert {'list', 'object'} & set(item.get('kinds') or []), item
        assert item == {'field': 'mixed', 'type': None, 'kinds': kinds}, item
        assert await everything(r, dataset_id) == before

    regions_world(scenario)


def test_1_4_a_first_write_of_a_list_and_null_makes_a_list_field(regions_world):
    """A pin: null is no value, so it mixes with nothing."""

    async def scenario(r):
        dataset_id = await numbers(r)
        response = await add(r, dataset_id, {'a.jpg': {'mixed': [1]}, 'b.jpg': {'mixed': None}})
        assert response.status_code == 200, response.text
        assert await field_type(r, dataset_id, 'mixed') == 'list'

    regions_world(scenario)


def test_1_4_a_field_with_no_type_yet_takes_it_from_the_next_write_without_converting(regions_world):
    """A pin: a field whose first write held only null has no type (`unknown`); the next write gives it one, as a new
    field's first write does."""

    async def scenario(r):
        dataset_id = await numbers(r)
        response = await add(r, dataset_id, {'a.jpg': {'later': None}})
        assert response.status_code == 200, response.text
        assert await field_type(r, dataset_id, 'later') == 'unknown'
        response = await add(r, dataset_id, {'b.jpg': {'later': '4'}})
        assert response.status_code == 200, response.text
        assert await field_type(r, dataset_id, 'later') == 'string'
        assert await held(r, dataset_id, 'b.jpg', 'later') == '"4"'

    regions_world(scenario)


def test_1_4_a_field_with_no_type_yet_refuses_a_first_write_mixing_a_list_with_text(regions_world):
    async def scenario(r):
        dataset_id = await numbers(r)
        response = await add(r, dataset_id, {'a.jpg': {'later': None}})
        assert response.status_code == 200, response.text
        before = await everything(r, dataset_id)
        body = refusal(await add(r, dataset_id, {'b.jpg': {'later': ['x']}, 'c.jpg': {'later': 'x'}}))
        assert entry(body, 'later')['type'] is None, body
        assert entry(body, 'later') == {'field': 'later', 'type': None, 'kinds': ['list', 'string']}, body
        assert await everything(r, dataset_id) == before

    regions_world(scenario)
