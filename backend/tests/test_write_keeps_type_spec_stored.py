"""A write keeps a field's type (contract g15, pull request A), part three: where a value that does not fit is stored
all the same (2.3), a number field's listed values (2.4), and what the other readers show for such a value (2.5).
Written from the contract, not from the code; the helpers and how the contract is read are in
test_write_keeps_type_spec.py.

Each state of 2.3 is planted by SQL as the release before left it: text in a number field (the fault that brought the
piece, found with `license`, and the same with "07" and with a text that is itself JSON); a field whose record says
another type than its stored values (what a type change by hand left: the record changed as main's type change
changes it, and nothing else); and a version restored over newer samples of another type (made by main's own restore,
then the newer sample's value and the record set by SQL, so the state stands whatever a later restore does). Each
takes, in three orders, a correct write (a new sample added), a converting write (a new sample with a number text), a
write that sends the stored value back unchanged (the planted sample's metadata as read back, another key changed) and
a full statistics refresh, and each answers as rule 1 says.

Where the contract leaves a point open, these tests read it this way:
- 2.4 is asked of the list the statistics keep (dataset_field_stats.unique_values): after a refresh it is exactly the
  stored JSON numbers' texts; a text, one that looks like a number included, is not among them.
- 2.5 pins what main shows, run on main first: the number filters, the aggregate's lowest and highest, the
  refresh's lowest, highest and count, `is null` / `is not null`, and the sort. The histogram, the export and the
  sidebar's "(no value)" are not pinned here.
"""

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

import httpx
import pytest

from backend.tests import test_regions_spec, test_upgrade_paths
from backend.tests import test_write_keeps_type_spec as spec
from backend.tests.test_access_rule_spec import ADMIN
from backend.tests.test_bulk_jobs import finish
from backend.tests.test_regions_spec import Regions, post, selected
from backend.tests.test_write_keeps_type_spec import (
    add,
    bulk_set,
    field_type,
    held,
    listed,
    make,
    patch,
    plant,
    read_metadata,
    refresh,
    spelled,
)

database = test_upgrade_paths.database
regions_world = test_regions_spec.regions_world
pytestmark = spec.pytestmark


# --- The planted states ---


@dataclass
class Planted:
    dataset_id: int
    ids: dict[str, int]
    field: str
    at: str  # the filepath of the sample holding the value that does not fit
    value: Any  # that value


async def text_in_a_number_field(r: Regions, text: Any = 'CC BY 2.0') -> Planted:
    dataset_id, ids = await make(
        r,
        'licenses',
        {
            'a.jpg': {'license': 1, 'note': 'a'},
            'b.jpg': {'license': 2, 'note': 'b'},
            'c.jpg': {'license': 1, 'note': 'c'},
        },
    )
    assert await field_type(r, dataset_id, 'license') == 'number'
    await plant(r, ids['c.jpg'], 'license', text)
    return Planted(dataset_id, ids, 'license', 'c.jpg', text)


async def record_changed_by_hand(r: Regions, field_type_: str, values: tuple[Any, Any]) -> Planted:
    """A text field whose record was changed by hand to `field_type_`, as main's type change changes it: the record,
    its display type and overlay, its statistics forgotten and a full refresh asked; no value rewritten."""
    dataset_id, ids = await make(
        r,
        'by-hand',
        {'a.jpg': {'code': values[0], 'note': 'a'}, 'b.jpg': {'code': values[1], 'note': 'b'}},
    )
    assert await field_type(r, dataset_id, 'code') == 'string'
    await r.database.execute(
        'UPDATE dataset_fields SET field_type = $3, display_type = NULL, overlay_config = NULL '
        'WHERE dataset_id = $1 AND field_name = $2',
        dataset_id,
        'code',
        field_type_,
    )
    await r.database.execute(
        'DELETE FROM dataset_field_stats WHERE dataset_id = $1 AND field_name = $2',
        dataset_id,
        'code',
    )
    await r.database.execute(
        'UPDATE datasets SET stats_need_refresh = TRUE, stats_full_refreshed_at = NULL, '
        'stats_full_requests = stats_full_requests + 1 WHERE id = $1',
        dataset_id,
    )
    assert await field_type(r, dataset_id, 'code') == field_type_
    return Planted(dataset_id, ids, 'code', 'b.jpg', values[1])


async def restored_over_newer_text(r: Regions) -> Planted:
    """A version saved while `f` was a number field; then `f` cleared and written again as text on a newer sample;
    then the version restored with the newer sample kept: `f` a number field again, the newer sample holding text."""
    dataset_id, ids = await make(r, 'restored', {'v1.jpg': {'f': 1, 'note': 'a'}, 'v2.jpg': {'f': 2, 'note': 'b'}})
    version = await post(r, f'/api/datasets/{dataset_id}/versions', {'name': 'numbers'})
    assert version.status_code == 200, version.text
    cleared = await post(r, f'/api/datasets/{dataset_id}/fields/f/clear', {})
    assert cleared.status_code == 200, cleared.text
    newer = await add(r, dataset_id, {'newer.jpg': {'f': 'x', 'note': 'c'}})
    assert newer.status_code == 200, newer.text
    reverted = await post(r, f"/api/datasets/{dataset_id}/versions/{version.json()['id']}/revert", {})
    assert reverted.status_code == 200, reverted.text
    ids = await spec.ids_of(r, dataset_id)
    # As the release before left it (main's restore leaves exactly this; set again in case a restore no longer does).
    await r.database.execute(
        "UPDATE dataset_fields SET field_type = 'number' WHERE dataset_id = $1 AND field_name = 'f'",
        dataset_id,
    )
    await plant(r, ids['newer.jpg'], 'f', 'x')
    assert await field_type(r, dataset_id, 'f') == 'number'
    assert [await held(r, dataset_id, filepath, 'f') for filepath in ('v1.jpg', 'v2.jpg', 'newer.jpg')] == [
        '1',
        '2',
        '"x"',
    ]
    return Planted(dataset_id, ids, 'f', 'newer.jpg', 'x')


@dataclass(frozen=True)
class State:
    name: str
    plant: Callable[[Regions], Awaitable[Planted]]
    correct: Any  # a value that fits the record's type
    converting: Optional[tuple[str, str]]  # a text rule 1.2 converts to the record's type, and how it is stored
    # Its restore queues a field kinds check that the next refresh waits behind (g22 rule 2): the slot runs it too.
    field_kinds_too: bool = False


STATES = [
    State('text-in-a-number-field', text_in_a_number_field, 3, ('4', '4')),
    State('leading-zero-text-in-a-number-field', lambda r: text_in_a_number_field(r, '07'), 3, ('4', '4')),
    State('json-text-in-a-number-field', lambda r: text_in_a_number_field(r, '"abc"'), 3, ('4', '4')),
    State('number-record-over-text', lambda r: record_changed_by_hand(r, 'number', ('alpha', 'beta')), 5, ('6', '6')),
    State(
        'list-record-over-text',
        lambda r: record_changed_by_hand(r, 'list', ('one caption', 'two')),
        ['a caption'],
        None,
    ),
    State('restored-version-over-newer-text', restored_over_newer_text, 5, ('6', '6'), field_kinds_too=True),
]


# --- The four actions of 2.3, each checked as rule 1 says ---


async def correct(r: Regions, state: State, planted: Planted, step: int) -> None:
    filepath = f'correct-{step}.jpg'
    response = await add(r, planted.dataset_id, {filepath: {planted.field: state.correct, 'note': 'new'}})
    assert response.status_code == 200, ('a correct write', response.status_code, response.text)
    assert await held(r, planted.dataset_id, filepath, planted.field) == await spelled(r, state.correct)


async def converting(r: Regions, state: State, planted: Planted, step: int) -> None:
    assert state.converting is not None
    text, stored = state.converting
    filepath = f'converting-{step}.jpg'
    response = await add(r, planted.dataset_id, {filepath: {planted.field: text, 'note': 'new'}})
    assert response.status_code == 200, ('a converting write', response.status_code, response.text)
    assert await held(r, planted.dataset_id, filepath, planted.field) == stored


async def sent_back(r: Regions, state: State, planted: Planted, step: int) -> None:
    sample_id = planted.ids[planted.at]
    metadata = await read_metadata(r, planted.dataset_id, sample_id)
    assert metadata[planted.field] == planted.value, metadata
    response = await patch(r, planted.dataset_id, sample_id, {'metadata': {**metadata, 'note': f'step-{step}'}})
    assert response.status_code == 200, ('the stored value sent back', response.status_code, response.text)
    assert await held(r, planted.dataset_id, planted.at, 'note') == f'"step-{step}"'


async def refreshed(r: Regions, state: State, planted: Planted, step: int) -> None:
    await refresh(r, planted.dataset_id, field_kinds_too=state.field_kinds_too)


ACTIONS = {'refresh': refreshed, 'correct': correct, 'converting': converting, 'sent back': sent_back}
ORDERS = {
    'refresh-first': ('refresh', 'correct', 'converting', 'sent back', 'refresh', 'correct'),
    'writes-first': ('correct', 'converting', 'sent back', 'refresh', 'correct', 'converting', 'refresh'),
    'sent-back-first': ('sent back', 'refresh', 'converting', 'refresh', 'correct', 'sent back'),
}


@pytest.mark.parametrize('order', list(ORDERS))
@pytest.mark.parametrize('state', STATES, ids=[state.name for state in STATES])
def test_2_3_a_stored_value_that_does_not_fit_blocks_no_write(regions_world, state, order):
    async def scenario(r):
        planted = await state.plant(r)
        stored = await held(r, planted.dataset_id, planted.at, planted.field)
        for step, action in enumerate(ORDERS[order]):
            if action == 'converting' and state.converting is None:
                continue  # nothing converts into this type
            await ACTIONS[action](r, state, planted, step)
        assert await held(r, planted.dataset_id, planted.at, planted.field) == stored, 'the planted value changed'

    regions_world(scenario)


Write = Callable[[Regions, Planted], Awaitable[httpx.Response]]


async def adding_new(r: Regions, planted: Planted) -> httpx.Response:
    return await add(r, planted.dataset_id, {'new.jpg': {'license': 3}})


async def adding_with_update(r: Regions, planted: Planted) -> httpx.Response:
    return await add(r, planted.dataset_id, {'a.jpg': {'license': 3, 'note': 'a'}}, on_duplicate='update')


async def patching(r: Regions, planted: Planted) -> httpx.Response:
    return await patch(r, planted.dataset_id, planted.ids['a.jpg'], {'metadata': {'license': 3}})


async def bulk_setting(r: Regions, planted: Planted) -> httpx.Response:
    return await bulk_set(r, planted.dataset_id, {'sample_ids': [planted.ids['a.jpg']], 'metadata': {'license': 3}})


async def bulk_job(r: Regions, planted: Planted) -> httpx.Response:
    body = {'sample_ids': [planted.ids['a.jpg']], 'metadata': {'license': 3}, 'background': True}
    response = await bulk_set(r, planted.dataset_id, body)
    if response.status_code == 202:
        assert (await finish(r.database))['state'] == 'succeeded'
    return response


AFTER_A_REFRESH: dict[str, tuple[Write, str, int]] = {
    'adding-a-new-sample': (adding_new, 'new.jpg', 200),
    'adding-with-update': (adding_with_update, 'a.jpg', 200),
    'one-samples-patch': (patching, 'a.jpg', 200),
    'bulk-set': (bulk_setting, 'a.jpg', 200),
    'bulk-job': (bulk_job, 'a.jpg', 202),
}


@pytest.mark.parametrize('route', list(AFTER_A_REFRESH))
def test_2_3_the_fault_text_in_a_number_field_listed_by_a_refresh_then_a_correct_number_is_written(
    regions_world,
    route,
):
    """The fault that brought the piece (coco's `license`): text stored in a number field, a statistics refresh, and
    then a correct number. Today adding samples fails at this point with `invalid input syntax for type json`; a patch
    and a bulk-set pass (pins)."""

    async def scenario(r):
        planted = await text_in_a_number_field(r)
        await refresh(r, planted.dataset_id)
        write, filepath, status = AFTER_A_REFRESH[route]
        response = await write(r, planted)
        assert response.status_code == status, response.text
        assert await held(r, planted.dataset_id, filepath, 'license') == '3'
        assert await held(r, planted.dataset_id, 'c.jpg', 'license') == '"CC BY 2.0"'

    regions_world(scenario)


# --- 2.4 A number field's listed values hold numbers only ---

PLANTED_TEXTS = {'c.jpg': 'CC BY 2.0', 'd.jpg': '07', 'e.jpg': '4', 'f.jpg': '1e3', 'g.jpg': '"abc"'}


async def numbers_and_texts(r: Regions) -> tuple[int, dict[str, int]]:
    """A number field `n` holding 1 and 2, and texts planted by SQL, some that look like numbers."""
    rows = {'a.jpg': {'n': 1}, 'b.jpg': {'n': 2}, **{filepath: {'n': 0} for filepath in PLANTED_TEXTS}}
    dataset_id, ids = await make(r, 'listed', rows)
    for filepath, text in PLANTED_TEXTS.items():
        await plant(r, ids[filepath], 'n', text)
    return dataset_id, ids


def test_2_4_after_a_refresh_a_number_fields_listed_values_are_its_numbers_only(regions_world):
    async def scenario(r):
        dataset_id, _ = await numbers_and_texts(r)
        await refresh(r, dataset_id)
        assert sorted(await listed(r, dataset_id, 'n') or []) == ['1', '2']

    regions_world(scenario)


def test_2_4_after_a_refresh_and_then_writes_the_listed_values_are_still_numbers_only(regions_world):
    """The write joins its values with the kept list; no kept item is read as a number by a cast, and a kept item that
    is JSON text breaks no second write."""

    async def scenario(r):
        dataset_id, _ = await numbers_and_texts(r)
        await refresh(r, dataset_id)
        for k, value in enumerate((3, 5)):
            response = await add(r, dataset_id, {f'new-{k}.jpg': {'n': value}})
            assert response.status_code == 200, (k, response.text)
        assert sorted(await listed(r, dataset_id, 'n') or []) == ['1', '2', '3', '5']

    regions_world(scenario)


def test_2_4_after_writes_a_number_fields_listed_values_are_its_numbers_a_converted_text_among_them(regions_world):
    async def scenario(r):
        dataset_id, _ = await make(r, 'listed', {'a.jpg': {'n': 1}, 'b.jpg': {'n': 2}})
        response = await add(r, dataset_id, {'c.jpg': {'n': '3'}, 'd.jpg': {'n': 5}})
        assert response.status_code == 200, response.text
        assert sorted(await listed(r, dataset_id, 'n') or []) == ['1', '2', '3', '5']

    regions_world(scenario)


# --- 2.5 What the other readers show for a stored value that does not fit stays as it is (pins, from main) ---


async def readers_world(r: Regions) -> tuple[int, dict[str, int]]:
    """`n` a number field: p1..p3 hold 1, 2, 3; p4 has no `n`; p5 holds the text "07", p6 "4", p7 "abc" (planted)."""
    rows: dict[str, dict[str, Any]] = {
        'p1.jpg': {'n': 1},
        'p2.jpg': {'n': 2},
        'p3.jpg': {'n': 3},
        'p4.jpg': {'other': 'x'},
    }
    rows.update({filepath: {'n': 0} for filepath in ('p5.jpg', 'p6.jpg', 'p7.jpg')})
    dataset_id, ids = await make(r, 'readers', rows)
    for filepath, text in (('p5.jpg', '07'), ('p6.jpg', '4'), ('p7.jpg', 'abc')):
        await plant(r, ids[filepath], 'n', text)
    return dataset_id, ids


def names(ids: dict[str, int], found: set[int]) -> set[str]:
    by_id = {sample_id: filepath[: -len('.jpg')] for filepath, sample_id in ids.items()}
    return {by_id[sample_id] for sample_id in found}


FILTERS = {
    'n = 4': ({'field': 'n', 'operator': '=', 'value': 4}, {'p6'}),
    'n = 7': ({'field': 'n', 'operator': '=', 'value': 7}, {'p5'}),
    'n >= 3': ({'field': 'n', 'operator': '>=', 'value': 3}, {'p3', 'p5', 'p6'}),
    'n is null': ({'field': 'n', 'operator': 'is_null', 'value': None}, {'p4'}),
    'n is not null': ({'field': 'n', 'operator': 'is_not_null', 'value': None}, {'p1', 'p2', 'p3', 'p5', 'p6', 'p7'}),
}


@pytest.mark.parametrize('name', list(FILTERS))
def test_2_5_the_number_filters_read_a_text_as_main_does(regions_world, name):
    async def scenario(r):
        dataset_id, ids = await readers_world(r)
        node, expected = FILTERS[name]
        assert names(ids, await selected(r, node, dataset_id)) == expected

    regions_world(scenario)


def test_2_5_the_aggregates_lowest_and_highest_read_a_text_that_is_a_number_as_main_does(regions_world):
    """The aggregate reads "07" as 7: its highest is 7, where the refresh's is 3."""

    async def scenario(r):
        dataset_id, _ = await readers_world(r)
        aggregations = [{'field': 'n', 'op': 'min'}, {'field': 'n', 'op': 'max'}]
        response = await post(r, f'/api/datasets/{dataset_id}/aggregate', {'aggregations': aggregations})
        assert response.status_code == 200, response.text
        assert [result['value'] for result in response.json()['results']] == [1, 7]

    regions_world(scenario)


def test_2_5_the_refreshs_lowest_highest_and_count_are_as_main_has_them(regions_world):
    """JSON numbers only for the lowest and highest; every value, a text too, counted."""

    async def scenario(r):
        dataset_id, _ = await readers_world(r)
        await refresh(r, dataset_id)
        kept = await r.database.fetchrow(
            'SELECT min_value, max_value, sample_count FROM dataset_field_stats '
            "WHERE dataset_id = $1 AND field_name = 'n'",
            dataset_id,
        )
        assert (kept['min_value'], kept['max_value'], kept['sample_count']) == (1, 3, 6), dict(kept)

    regions_world(scenario)


def test_2_5_the_sort_puts_a_number_text_by_its_number_and_other_text_with_no_value(regions_world):
    async def scenario(r):
        dataset_id, ids = await readers_world(r)
        response = await post(
            r,
            f'/api/datasets/{dataset_id}/samples/query',
            {'limit': 100, 'sort_by': 'n', 'sort_order': 'asc'},
        )
        assert response.status_code == 200, response.text
        order = [item['filepath'][: -len('.jpg')] for item in response.json()['items']]
        assert order[:5] == ['p1', 'p2', 'p3', 'p6', 'p5'], order
        assert set(order[5:]) == {'p4', 'p7'}, order

    regions_world(scenario)


def test_2_5_the_samples_read_back_hold_the_stored_text_as_stored(regions_world):
    """The API reads a sample back with its value as stored (the export's "as stored" is the same read)."""

    async def scenario(r):
        dataset_id, ids = await readers_world(r)
        metadata = await read_metadata(r, dataset_id, ids['p5.jpg'])
        assert metadata['n'] == '07', metadata
        schema = (await r.call(ADMIN, 'GET', f'/api/datasets/{dataset_id}/schema')).json()
        assert [item['declared_type'] for item in schema if item['name'] == 'n'] == ['number'], schema

    regions_world(scenario)
