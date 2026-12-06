"""The label of a masks list (contract g13, rule 2): `<field>.label` is a field of the sidebar and of filters as a
box field's label is, on both grids; it stays a field of the query language after a full statistics refresh; the
field's one Overlays row has the filter every overlay row has. Written from the contract, not from the code; the
helpers and the reading of the open points are test_masks_list_spec.py's.

Where the contract leaves a point open, these tests read it this way:
- "Working on both grids as they do for a box's label" (2.1) is asked by equivalence: every image and object row
  holds a masks list and a box list with the same labels in the same places (or the same empty list, or neither),
  and each test written on `masks.label` must show on each grid (the page's wrapped filter of the image and the object
  grain, test_objects_filter_reading_spec.page_filter) exactly the rows the same test on `boxes.label` shows. "The
  rules of the pieces before" are those the box label already keeps; the one named (a NOT shows no row with no value)
  is also asserted directly.
- "Listed and suggested": listed is the label's `values` in the sidebar's fields, suggested is the autocomplete route.
- "The kinds record" (contract g6): the label's entry says on which kinds of row it was seen (`on_images`,
  `on_objects`) as the box label's entry does.
- 2.3, the Overlays row's filter: "has the key" is the filter `{"operator": "exists"}` and "has not" `not_exists`, as
  the sidebar's presence button sends them; an empty list and a JSON null count as having it.
"""

import json
import os
from typing import Any

import pytest

from backend.tests import test_regions_spec, test_upgrade_paths
from backend.tests.test_access_rule_spec import ADMIN
from backend.tests.test_masks_list_spec import (
    a_field_of_the_query_language,
    given_out,
    label_values,
    labelled,
    mask,
    masks_kind,
    named,
)
from backend.tests.test_objects_filter_reading_spec import card, page_filter
from backend.tests.test_regions_spec import Regions, nodes, parse, post, selected
from backend.tests.test_write_keeps_type_spec import ids_of, make, refresh

database = test_upgrade_paths.database
regions_world = test_regions_spec.regions_world
pytestmark = pytest.mark.skipif(
    not (os.getenv('FRIDGE_TEST_POSTGRES_DSN') and os.getenv('FRIDGE_TEST_POSTGRES_CONTAINER')),
    reason='Requires disposable PostgreSQL',
)

GRAINS = ('image', 'object')

# Each row's labels (None: the row has neither field). Objects name their image.
ROWS: dict[str, tuple[Any, ...]] = {
    # name: (labels or None, the image of an object or None)
    'img-1': (['cake', 'strawberry'], None),
    'img-2': (['cup'], None),
    'img-3': ([], None),
    'img-4': (None, None),
    'img-5': (['cake'], None),
    'obj-1': (['coffee'], 'img-1'),
    'obj-2': ([], 'img-2'),
    'obj-3': (None, 'img-4'),
    'obj-4': (['cake', 'cup'], 'img-5'),
}

TESTS = [
    '{f}.label = "cake"',
    '{f}.label != "cake"',
    '{f}.label in ["cake", "cup"]',
    '{f}.label not in ["cake", "cup"]',
    '{f}.label contains "c"',
    'NOT {f}.label = "cake"',
    '{f}.label is null',
    '{f}.label is not null',
    '{f} is empty',
    '{f} is not empty',
    '{f}.label = "cake" AND {f}.label = "strawberry"',
    '{f}.label = "coffee" OR {f}.label = "cup"',
]


def metadata_of(labels: Any, image_id: Any) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    if labels is not None:
        metadata['masks'] = [mask(f'm{k}', label) for k, label in enumerate(labels)]
        metadata['boxes'] = [
            {'label': label, 'bbox': [0.1 * k, 0.1, 0.1, 0.1], 'id': f'b{k}'} for k, label in enumerate(labels)
        ]
    if image_id is not None:
        metadata['parent_id'] = image_id
    return metadata


async def plant(r: Regions) -> tuple[int, dict[str, int]]:
    """The rows of ROWS made through the API: the images, then the objects naming them."""
    made = await post(r, '/api/datasets', {'name': 'masks-label'})
    assert made.status_code == 200, made.text
    dataset_id = made.json()['id']
    ids: dict[str, int] = {}
    for objects in (False, True):
        batch = []
        for name, (labels, image) in ROWS.items():
            if (image is not None) is not objects:
                continue
            sent: dict[str, Any] = {
                'filepath': f'{name}.jpg',
                'metadata': metadata_of(labels, ids[f'{image}.jpg'] if image else None),
            }
            if objects:
                sent['media_type'] = 'object'
            batch.append(sent)
        added = await post(r, f'/api/datasets/{dataset_id}/samples', {'samples': batch})
        assert added.status_code == 200, added.text
        ids = await ids_of(r, dataset_id)
    return dataset_id, ids


async def grid(r: Regions, dataset_id: int, query: str, grain: str) -> set[int]:
    """What the grid of the grain shows for one card written in the query language, as the page wraps it."""
    stage = card(await nodes(r, query, dataset_id))
    return await selected(r, page_filter([stage], grain, True), dataset_id)


def test_the_label_of_a_masks_list_filters_on_both_grids_as_a_box_label_does(regions_world):
    """2.1: every test of `masks.label` shows on each grid what the same test of `boxes.label` shows; a NOT shows no
    row with no value; the label's values are listed and suggested; its entry records the kinds of row as the box
    label's does."""

    async def scenario(r: Regions) -> None:
        dataset_id, ids = await plant(r)
        entries = await given_out(r, dataset_id)
        masks_kind(entries, 'masks')
        assert label_values(entries, 'masks.label') == label_values(entries, 'boxes.label')
        assert label_values(entries, 'masks.label') == {'cake', 'strawberry', 'cup', 'coffee'}
        [masks_entry], [boxes_entry] = named(entries, 'masks.label'), named(entries, 'boxes.label')
        for member in ('on_images', 'on_objects'):
            assert masks_entry.get(member) == boxes_entry.get(member), (member, masks_entry, boxes_entry)

        for test in TESTS:
            await a_field_of_the_query_language(r, dataset_id, test.format(f='masks'))
            for grain in GRAINS:
                shown = await grid(r, dataset_id, test.format(f='masks'), grain)
                expected = await grid(r, dataset_id, test.format(f='boxes'), grain)
                assert shown == expected, (test, grain, sorted(shown), sorted(expected))

        # A NOT shows no row with no value: the rows with neither field are not shown on either grid.
        without = {ids['img-4.jpg'], ids['obj-3.jpg']}
        for grain in GRAINS:
            assert not (await grid(r, dataset_id, 'NOT masks.label = "cake"', grain)) & without, grain

        # `is empty` asked of the label is refused as a path through its list, as the box label's is.
        refusals = []
        for f in ('masks', 'boxes'):
            refused = await parse(r, f'{f}.label is empty', dataset_id)
            assert refused.status_code == 400, refused.text
            refusals.append(json.dumps(refused.json()['detail']))
        assert refusals[0].replace('masks', 'boxes') == refusals[1], refusals

        suggested = await r.call(
            ADMIN,
            'POST',
            f'/api/datasets/{dataset_id}/fields/masks.label/autocomplete',
            json={'q': 'ca', 'limit': 10},
        )
        assert suggested.status_code == 200, suggested.text
        values = suggested.json()['values']
        texts = {value['value'] if isinstance(value, dict) else value for value in values}
        assert 'cake' in texts, values
        assert 'strawberry' not in texts, values

    regions_world(scenario)


def test_the_label_is_still_a_field_of_the_query_language_after_a_full_statistics_refresh(regions_world):
    """Round 1's third silent breaker: a masks list's `masks.label` is listed, named in the query language and
    filtering before a full statistics refresh, and still after it (when the field is in the mask overlays' list of
    fields only)."""

    async def scenario(r: Regions) -> None:
        dataset_id, ids = await make(
            r,
            'masks-label-refresh',
            {
                'a.jpg': {'masks': [mask('m1', 'cake'), mask('m2', 'strawberry')]},
                'b.jpg': {'masks': [mask('m1', 'cup')]},
                'c.jpg': {'other': 1},
            },
        )
        for moment in ('before the refresh', 'after the refresh'):
            if moment == 'after the refresh':
                await refresh(r, dataset_id)
            entries = await given_out(r, dataset_id)
            masks_kind(entries, 'masks')  # after the refresh only in the mask overlays' list of fields
            assert label_values(entries, 'masks.label') == {'cake', 'strawberry', 'cup'}, moment
            await a_field_of_the_query_language(r, dataset_id, 'masks.label = "cup"')
            assert await labelled(r, dataset_id, 'masks.label = "cup"') == {ids['b.jpg']}, moment
            assert await labelled(r, dataset_id, 'masks.label in ["cake", "cup"]') == {
                ids['a.jpg'],
                ids['b.jpg'],
            }, moment

    regions_world(scenario)


def test_the_overlays_rows_filter_is_has_the_key_or_has_not_with_an_empty_list_and_null_counting_as_having_it(
    regions_world,
):
    """2.3: the masks list's Overlays row filters as every overlay row does: "has the key" finds the samples with the
    key (a list, an empty list, a JSON null), "has not" the samples without it; the same as a box field with the same
    pattern of values."""

    async def scenario(r: Regions) -> None:
        dataset_id, ids = await make(
            r,
            'masks-presence',
            {
                'a.jpg': {'masks': [mask('m1')], 'boxes': [{'label': 'car', 'bbox': [0, 0, 0.1, 0.1], 'id': 'b'}]},
                'b.jpg': {'masks': [], 'boxes': []},
                'c.jpg': {'masks': None, 'boxes': None},
                'd.jpg': {'other': 1},
            },
        )
        has = {'field': 'masks', 'operator': 'exists'}
        has_not = {'field': 'masks', 'operator': 'not_exists'}
        assert await selected(r, has, dataset_id) == {ids['a.jpg'], ids['b.jpg'], ids['c.jpg']}
        assert await selected(r, has_not, dataset_id) == {ids['d.jpg']}
        for operator in ('exists', 'not_exists'):
            assert await selected(r, {'field': 'masks', 'operator': operator}, dataset_id) == await selected(
                r,
                {'field': 'boxes', 'operator': operator},
                dataset_id,
            ), operator

    regions_world(scenario)
