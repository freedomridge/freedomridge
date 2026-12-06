"""A write keeps a field's type (contract g15, pull request A), part four: rule 1.13, a request that adds samples may
name the types of its fields (`field_types`), as the server meets it. Written from the contract, not from the code;
the helpers and how the contract is read are in test_write_keeps_type_spec.py. What the SDK and the copies send is in
test_write_keeps_type_spec_copy.py.

What is tested, bullet by bullet: the request key (the six types accepted; anything else a malformed request, 422,
nothing written); a named field with no type yet takes the named type and is judged by it (1.2 converts; what
neither fits nor converts gets 1.3's answer with the named type; all-null values still type it; 1.4's mix refusal
does not arise); what it does not do (a typed field keeps its type and judges; a name with no key in the request
registers nothing; a name that is no metadata field is passed over); 1.9 with named types, on cue; the `on_duplicate`
lines.

Where the contract leaves a point open, these tests read it this way:
- "A plain detail" is a `detail` that is a text, and the answer is not 1.3's (no `code` value_does_not_fit). An
  empty object is a request naming nothing, and `field_types` JSON null is as the key left out (both since pinned,
  "(spec 2)").
- 1.9 on cue: the other request's registration is stood in for by a transaction of the test's own that writes the
  field's record and is held open, so the request meets the record uncommitted, waits for it, and then meets it
  committed with another type. The request's answer is 1.9's 409 with the code `field_type_just_set` and
  `Retry-After: 1`, nothing of it written; the same request sent again is judged by the type the field took.
- A name that is no metadata field: the built-in `filepath`, `created_at` and `id`, the reserved `tags` and
  `media_type`, a mirror's `@local.` name on a dataset that is no mirror, and a list column the request writes.
  "Passed over" is read as: the request is answered as without the name, and no metadata field of that name is
  registered (the list column keeps its own record).
"""

import asyncio
from typing import Any, Optional

import pytest

from backend.tests import test_regions_spec, test_upgrade_paths
from backend.tests import test_write_keeps_type_spec as spec
from backend.tests.test_regions_spec import Regions, post
from backend.tests.test_write_keeps_type_spec import (
    CODE,
    Metadata,
    add,
    entry,
    everything,
    field_type,
    held,
    make,
    refusal,
    refused_for,
    spelled,
)

database = test_upgrade_paths.database
regions_world = test_regions_spec.regions_world
pytestmark = spec.pytestmark

SIX = ('number', 'string', 'boolean', 'datetime', 'list', 'object')


async def base(r: Regions) -> tuple[int, dict[str, int]]:
    """A dataset with a number field `n` on a.jpg and b.jpg."""
    dataset_id, ids = await make(r, 'named', {'a.jpg': {'n': 1, 'note': 'a'}, 'b.jpg': {'n': 2, 'note': 'b'}})
    assert await field_type(r, dataset_id, 'n') == 'number'
    return dataset_id, ids


async def records(r: Regions, dataset_id: int, name: str) -> list[tuple[str, str]]:
    """The dataset's records of the name: (type, origin) of each."""
    rows = await r.database.fetch(
        'SELECT field_type, origin FROM dataset_fields WHERE dataset_id = $1 AND field_name = $2',
        dataset_id,
        name,
    )
    return [(row['field_type'], row['origin']) for row in rows]


# --- The request key ---


def test_1_13_each_of_the_six_types_may_be_named(regions_world):
    """A pin: a request naming each of the six types for a new field whose values are of that kind is accepted, and
    each field has the named type."""

    async def scenario(r):
        dataset_id, _ = await base(r)
        values: Metadata = {
            'f_number': 4,
            'f_string': 'a',
            'f_boolean': True,
            'f_datetime': '2024-05-01T10:00:00Z',
            'f_list': ['a'],
            'f_object': {'a': 1},
        }
        named = {f'f_{kind}': kind for kind in SIX}
        response = await add(r, dataset_id, {'new.jpg': values}, field_types=named)
        assert response.status_code == 200, response.text
        for name, kind in named.items():
            assert await field_type(r, dataset_id, name) == kind, name

    regions_world(scenario)


def test_1_13_an_empty_field_types_names_nothing(regions_world):
    """A pin: `{}` is a request naming no type; the field takes its type from its values (1.4)."""

    async def scenario(r):
        dataset_id, _ = await base(r)
        response = await add(r, dataset_id, {'new.jpg': {'fresh': 4}}, field_types={})
        assert response.status_code == 200, response.text
        assert await field_type(r, dataset_id, 'fresh') == 'number'

    regions_world(scenario)


def test_1_13_a_field_types_of_null_is_as_the_key_left_out(regions_world):
    """(spec 2) A pin: `field_types: null` names nothing; the request is answered as one without the key."""

    async def scenario(r):
        dataset_id, _ = await base(r)
        response = await add(r, dataset_id, {'new.jpg': {'fresh': 4, 'n': 3}}, field_types=None)
        assert response.status_code == 200, response.text
        assert await field_type(r, dataset_id, 'fresh') == 'number'
        assert await held(r, dataset_id, 'new.jpg', 'n') == '3'

    regions_world(scenario)


MALFORMED: dict[str, Any] = {
    'type-unknown': {'fresh': 'unknown'},
    'type-integer': {'fresh': 'integer'},
    'type-enum': {'fresh': 'enum'},
    'type-in-capitals': {'fresh': 'Number'},
    'type-a-number': {'fresh': 5},
    'type-null': {'fresh': None},
    'type-a-list': {'fresh': ['number']},
    'type-an-object': {'fresh': {'type': 'number'}},
    'a-list': ['fresh'],
    'a-text': 'number',
    'a-number': 5,
    'true': True,
}


@pytest.mark.parametrize('form', list(MALFORMED))
def test_1_13_a_field_types_that_is_not_a_map_of_names_to_the_six_types_is_a_malformed_request(regions_world, form):
    """Another type, `unknown`, a value that is no text, or a `field_types` that is no object: 422 with a plain
    detail, nothing written."""

    async def scenario(r):
        dataset_id, _ = await base(r)
        before = await everything(r, dataset_id)
        response = await add(r, dataset_id, {'new.jpg': {'fresh': 4, 'n': 3}}, field_types=MALFORMED[form])
        assert response.status_code == 422, response.text
        body = response.json()
        assert isinstance(body.get('detail'), str), body
        assert body.get('code') != CODE, body
        assert await everything(r, dataset_id) == before

    regions_world(scenario)


# --- What it does: a named field with no type yet takes the named type, and is judged by it ---

TAKES = [
    ('string', 4, '4'),
    ('string', True, 'true'),
    ('number', '4', '4'),
    ('number', '-3.5', '-3.5'),
    ('boolean', 'true', 'true'),
    ('datetime', '2024-05-01T10:00:00Z', '"2024-05-01T10:00:00Z"'),
    ('list', ['a'], '["a"]'),
    ('object', {'a': 1}, '{"a": 1}'),
]


@pytest.mark.parametrize(('named', 'sent', 'stored'), TAKES, ids=[f'{n}-{s!r}' for n, s, _ in TAKES])
def test_1_13_a_new_named_field_takes_the_named_type_and_its_value_is_stored_as_that_type_stores_it(
    regions_world,
    named,
    sent,
    stored,
):
    """In place of the kind its values share (1.4): a number named `string` makes a text field holding the number as
    sent; a text named `number` or `boolean` is converted by 1.2."""

    async def scenario(r):
        dataset_id, _ = await base(r)
        response = await add(r, dataset_id, {'new.jpg': {'fresh': sent}}, field_types={'fresh': named})
        assert response.status_code == 200, response.text
        assert await field_type(r, dataset_id, 'fresh') == named
        assert await held(r, dataset_id, 'new.jpg', 'fresh') == stored

    regions_world(scenario)


REFUSED = [
    ('number', 'cheap'),
    ('number', '07'),
    ('number', True),
    ('boolean', 'yes'),
    ('datetime', 5),
    ('datetime', ''),
    ('list', 'a'),
    ('object', [1]),
    ('string', [1]),
    ('string', {'a': 1}),
]


@pytest.mark.parametrize(('named', 'sent'), REFUSED, ids=[f'{n}-{s!r}' for n, s in REFUSED])
def test_1_13_a_new_named_fields_value_that_neither_fits_nor_converts_gets_1_3s_answer_with_the_named_type(
    regions_world,
    named,
    sent,
):
    async def scenario(r):
        dataset_id, _ = await base(r)
        before = await everything(r, dataset_id)
        response = await add(r, dataset_id, {'new.jpg': {'fresh': sent}}, field_types={'fresh': named})
        refused_for(response, 'fresh', named, sent, {'filepath': 'new.jpg'})
        assert await everything(r, dataset_id) == before

    regions_world(scenario)


@pytest.mark.parametrize('named', ['number', 'list', 'string'])
def test_1_13_a_new_named_field_takes_the_named_type_where_every_value_sent_for_it_is_null(regions_world, named):
    async def scenario(r):
        dataset_id, _ = await base(r)
        rows: dict[str, Metadata] = {'c.jpg': {'later': None}, 'd.jpg': {'later': None}}
        response = await add(r, dataset_id, rows, field_types={'later': named})
        assert response.status_code == 200, response.text
        assert await field_type(r, dataset_id, 'later') == named

    regions_world(scenario)


MIXES = {
    'list-and-text-named-string': ('string', [1], 'a', 'c.jpg'),
    'list-and-text-named-list': ('list', [1], 'a', 'd.jpg'),
    'object-and-number-named-object': ('object', {'a': 1}, 3, 'd.jpg'),
}


@pytest.mark.parametrize('mix', list(MIXES))
def test_1_13_a_named_field_meets_no_mix_refusal_its_values_are_judged_by_the_named_type(regions_world, mix):
    """1.4's refusal of a mix (`type` null, `kinds`) cannot arise for a named field: the value the named type does not
    take gets 1.3's answer, naming its sample and value."""

    async def scenario(r):
        dataset_id, _ = await base(r)
        named, first, second, at_fault = MIXES[mix]
        sent: dict[str, Metadata] = {'c.jpg': {'mixed': first}, 'd.jpg': {'mixed': second}}
        before = await everything(r, dataset_id)
        response = await add(r, dataset_id, sent, field_types={'mixed': named})
        refused_for(response, 'mixed', named, sent[at_fault]['mixed'], {'filepath': at_fault})
        assert 'kinds' not in entry(refusal(response), 'mixed')
        assert await everything(r, dataset_id) == before

    regions_world(scenario)


def test_1_13_single_values_named_string_make_a_text_field_holding_each_as_sent(regions_world):
    """A pin: the same as a first write's mix of single values (1.4)."""

    async def scenario(r):
        dataset_id, _ = await base(r)
        sent: dict[str, Metadata] = {'c.jpg': {'mixed': 4}, 'd.jpg': {'mixed': 'four'}, 'e.jpg': {'mixed': True}}
        response = await add(r, dataset_id, sent, field_types={'mixed': 'string'})
        assert response.status_code == 200, response.text
        assert await field_type(r, dataset_id, 'mixed') == 'string'
        for filepath, metadata in sent.items():
            assert await held(r, dataset_id, filepath, 'mixed') == await spelled(r, metadata['mixed']), filepath

    regions_world(scenario)


def test_1_13_a_field_whose_type_is_unknown_takes_the_named_type(regions_world):
    """A field that has no type yet because its first write held only null (`unknown`) is a field with no type: the
    named type is its type, and "4" named `number` is stored as the number 4."""

    async def scenario(r):
        dataset_id, _ = await base(r)
        first = await add(r, dataset_id, {'c.jpg': {'later': None}})
        assert first.status_code == 200, first.text
        assert await field_type(r, dataset_id, 'later') == 'unknown'
        response = await add(r, dataset_id, {'d.jpg': {'later': '4'}}, field_types={'later': 'number'})
        assert response.status_code == 200, response.text
        assert await field_type(r, dataset_id, 'later') == 'number'
        assert await held(r, dataset_id, 'd.jpg', 'later') == '4'

    regions_world(scenario)


# --- What it does not do ---

TYPED_CASES = {'refused': ('cheap', None), 'converts': ('4', '4'), 'fits': (5, '5')}


@pytest.mark.parametrize('case', list(TYPED_CASES))
def test_1_13_a_named_field_that_already_has_a_type_keeps_it_and_that_type_judges(regions_world, case):
    """`n` is a number field; a request naming it `string` changes nothing of that: "cheap" gets 1.3's answer with
    `number`, "4" is converted to the number 4, 5 is stored (a pin)."""

    async def scenario(r):
        dataset_id, _ = await base(r)
        sent, stored = TYPED_CASES[case]
        before = await everything(r, dataset_id)
        response = await add(r, dataset_id, {'new.jpg': {'n': sent}}, field_types={'n': 'string'})
        if stored is None:
            refused_for(response, 'n', 'number', sent, {'filepath': 'new.jpg'})
            assert await everything(r, dataset_id) == before
        else:
            assert response.status_code == 200, response.text
            assert await held(r, dataset_id, 'new.jpg', 'n') == stored
        assert await field_type(r, dataset_id, 'n') == 'number'

    regions_world(scenario)


def test_1_13_a_name_the_request_writes_no_key_for_registers_nothing(regions_world):
    """A pin: a caller may send one map with every batch; a name none of the batch's samples carries is no field."""

    async def scenario(r):
        dataset_id, _ = await base(r)
        response = await add(r, dataset_id, {'new.jpg': {'n': 3}}, field_types={'ghost': 'number', 'n': 'number'})
        assert response.status_code == 200, response.text
        assert await field_type(r, dataset_id, 'ghost') is None
        assert await records(r, dataset_id, 'ghost') == []

    regions_world(scenario)


NOT_METADATA = ['filepath', 'created_at', 'id', 'tags', 'media_type', '@local.note', 'pests']


@pytest.mark.parametrize('name', NOT_METADATA)
def test_1_13_a_name_that_is_no_metadata_field_is_passed_over(regions_world, name):
    """A pin: a built-in field, a reserved key, a mirror's `@local.` name, a list column the request writes: named,
    none of them is an error, and none becomes a metadata field."""

    async def scenario(r):
        dataset_id, _ = await base(r)
        sample: dict[str, Any] = {'filepath': 'new.jpg', 'metadata': {'n': 3}, 'tags': ['seen']}
        if name == 'pests':
            made = await post(r, f'/api/datasets/{dataset_id}/array-fields', {'field_name': 'pests'})
            assert made.status_code in (200, 201), made.text
            sample['array_fields'] = {'pests': ['aphid']}
        body = {'samples': [sample], 'field_types': {name: 'number', 'n': 'number'}}
        response = await post(r, f'/api/datasets/{dataset_id}/samples', body)
        assert response.status_code == 200, response.text
        found = await records(r, dataset_id, name)
        assert ('number', 'metadata') not in found and ('number', 'local') not in found, found
        if name == 'pests':
            assert found == [('list', 'native_array')], found

    regions_world(scenario)


# --- 1.5's on_duplicate lines with named types ---


@pytest.mark.parametrize('mode', ['error', 'skip'])
def test_1_13_a_duplicate_not_written_is_not_judged_and_its_named_field_is_not_registered(regions_world, mode):
    """A pin: b.jpg is there already and is not written (error: the duplicates' 409; skip: skipped), so its value is
    not judged, and a field only it carries is not registered."""

    async def scenario(r):
        dataset_id, _ = await base(r)
        rows: dict[str, Metadata] = {'b.jpg': {'n': 2, 'onlydup': 'cheap'}, 'c.jpg': {'n': 3}}
        response = await add(r, dataset_id, rows, on_duplicate=mode, field_types={'onlydup': 'number'})
        assert response.status_code == (409 if mode == 'error' else 200), response.text
        assert await held(r, dataset_id, 'c.jpg', 'n') == '3'
        assert await held(r, dataset_id, 'b.jpg', 'onlydup') is None
        assert await records(r, dataset_id, 'onlydup') == []

    regions_world(scenario)


def test_1_13_a_duplicate_written_with_update_is_judged_by_the_named_type(regions_world):
    async def scenario(r):
        dataset_id, _ = await base(r)
        before = await everything(r, dataset_id)
        rows: dict[str, Metadata] = {'b.jpg': {'n': 2, 'fresh': 'cheap'}}
        response = await add(r, dataset_id, rows, on_duplicate='update', field_types={'fresh': 'number'})
        refused_for(response, 'fresh', 'number', 'cheap', {'filepath': 'b.jpg'})
        assert await everything(r, dataset_id) == before

    regions_world(scenario)


# --- 1.9 with named types, on cue ---


async def blocked_by(r: Regions, task: asyncio.Task, pid: int) -> None:
    """Until a backend waits on the transaction of `pid` (the request meeting the uncommitted record), as the
    suite's lock tests wait for one; the request ending first fails the test."""
    async with asyncio.timeout(10):
        while not await r.database.fetchval(
            'SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database() '
            'AND $1::integer = ANY(pg_blocking_pids(pid)))',
            pid,
        ):
            if task.done():
                pytest.fail(f'the request ended without meeting the uncommitted record: {task.result().text}')
            await asyncio.sleep(0.01)


async def on_cue(r: Regions, dataset_id: int, taken: str, rows: dict[str, Metadata], named: dict[str, str]) -> Any:
    """The request sent while another write's registration of `fresh` as `taken` is uncommitted, and its answer once
    that registration commits."""
    async with r.database.pool.acquire() as holder:
        transaction = holder.transaction()
        await transaction.start()
        try:
            await holder.execute(
                "INSERT INTO dataset_fields (dataset_id, field_name, field_type, origin) VALUES ($1, 'fresh', $2, "
                "'metadata')",
                dataset_id,
                taken,
            )
            task = asyncio.create_task(add(r, dataset_id, rows, field_types=named))
            await blocked_by(r, task, await holder.fetchval('SELECT pg_backend_pid()'))
        except BaseException:
            await transaction.rollback()
            raise
        await transaction.commit()
    return await task


def just_set(response: Any) -> None:
    assert response.status_code == 409, response.text
    assert response.json().get('code') == 'field_type_just_set', response.text
    assert response.headers.get('Retry-After') == '1', dict(response.headers)


async def lists_in(r: Regions, dataset_id: int, name: str) -> int:
    return await r.database.fetchval(
        "SELECT count(*) FROM samples WHERE dataset_id = $1 AND jsonb_typeof(metadata -> $2) = 'array'",
        dataset_id,
        name,
    )


def test_1_13_on_cue_a_request_naming_list_beside_a_write_that_made_the_field_text_lands_no_list(regions_world):
    """Review 7, J2: the request named `list`, the other write made `fresh` a text field first. The request gets the
    409 and writes nothing; sent again, its list is judged by the text field and refused. No list is ever stored in
    the text field."""

    async def scenario(r):
        dataset_id, _ = await base(r)
        rows: dict[str, Metadata] = {'c.jpg': {'fresh': ['a']}}
        response = await on_cue(r, dataset_id, 'string', rows, {'fresh': 'list'})
        just_set(response)
        assert await held(r, dataset_id, 'c.jpg', 'fresh') is None
        assert await lists_in(r, dataset_id, 'fresh') == 0
        retried = await add(r, dataset_id, rows, field_types={'fresh': 'list'})
        refused_for(retried, 'fresh', 'string', ['a'], {'filepath': 'c.jpg'})
        assert await lists_in(r, dataset_id, 'fresh') == 0
        assert await field_type(r, dataset_id, 'fresh') == 'string'

    regions_world(scenario)


ON_CUE: dict[str, tuple[Any, Optional[str]]] = {'cheap': ('cheap', None), 'four': ('4', '4')}


@pytest.mark.parametrize('case', list(ON_CUE))
def test_1_13_on_cue_a_request_naming_string_beside_a_write_that_made_the_field_a_number_retries_by_number(
    regions_world,
    case,
):
    """The request named `string`, the other write made `fresh` a number field first: the 409, nothing written; sent
    again, "cheap" gets 1.3's answer with `number`, and "4" is stored as the number 4."""

    async def scenario(r):
        dataset_id, _ = await base(r)
        sent, stored = ON_CUE[case]
        rows: dict[str, Metadata] = {'c.jpg': {'fresh': sent}}
        just_set(await on_cue(r, dataset_id, 'number', rows, {'fresh': 'string'}))
        assert await held(r, dataset_id, 'c.jpg', 'fresh') is None
        retried = await add(r, dataset_id, rows, field_types={'fresh': 'string'})
        if stored is None:
            refused_for(retried, 'fresh', 'number', sent, {'filepath': 'c.jpg'})
        else:
            assert retried.status_code == 200, retried.text
            assert await held(r, dataset_id, 'c.jpg', 'fresh') == stored
        assert await field_type(r, dataset_id, 'fresh') == 'number'

    regions_world(scenario)


def test_1_13_on_cue_the_409s_detail_does_not_promise_that_the_retry_passes(regions_world):
    """1.9 (review 5): the 409's detail does not promise that the retry passes. Read as: it does not say the retry
    will succeed."""

    async def scenario(r):
        dataset_id, _ = await base(r)
        rows: dict[str, Metadata] = {'c.jpg': {'fresh': ['a']}}
        response = await on_cue(r, dataset_id, 'string', rows, {'fresh': 'list'})
        just_set(response)
        detail = str(response.json().get('detail', '')).lower()
        assert 'will pass' not in detail and 'will succeed' not in detail, detail

    regions_world(scenario)
