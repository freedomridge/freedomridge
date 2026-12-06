"""One field holds a list of instance masks (contract g13, pull request (a)): the kind of a list (rules 1.5, 1.6, 1.8)
and what stays as it is (rules 6.1, 6.2), tested where a caller meets them: the HTTP API signed in with real API tokens
(the region tests' world: a database of its own per test), the fields the sidebar is given (`GET .../field-stats`),
the filter query language (`.../filter_query/parse`) and the grid's own query. Written from the contract, not from the
code. The other files of this piece: test_masks_list_spec_label.py (rule 2), test_masks_list_spec_route.py (section 3),
test_masks_list_spec_carriers.py (rules 6.2 and 6.3), test_masks_list_spec_sdk.py (rule 1.4); the sample view is
frontend/e2e/masks-list*.spec.ts.

What the contract settles, as these tests use it:
- "One kind more" (1.5) is named `masks` (9.1): a masks list is given out as ONE entry of the sidebar's fields, of
  type `masks`.
- A list whose first element names a `maskPath` and no `label` is a masks list too (10.11; 9.11 leaves open only how
  such an element looks).
- Both of the page's readings of the dataset's fields give the type `masks`: the field statistics and the schema
  (10.3).

Where the contract leaves a point open, these tests read it this way:
- "The same in the server's field discovery, the statistics and the page": the server's two readings are asked through
  what they feed, the fields given out right after a write (discovery) and after a full statistics refresh.
- A list stored before this release (1.6) is planted through the API in a form both releases read as classifications
  (elements with a `label` and no `maskPath`), then given its `maskPath`s by SQL: no write through the app and no
  refresh, so the dataset's lists of fields hold it exactly as the release before left it.
- 1.6's "nothing errors": the field-stats, schema and query routes answer 200.
- "Reads as a masks list until a full refresh, also after it has gone back to classifications" (1.5, review 4): after
  the full refresh, with only classification lists left, the field is given out as a classification again.
"""

import json
import os
from typing import Any, Optional

import pytest

from backend.tests import test_regions_spec, test_upgrade_paths
from backend.tests.test_access_rule_spec import ADMIN
from backend.tests.test_objects_filter_reading_spec import card
from backend.tests.test_regions_spec import Regions, nodes, parse, post, selected
from backend.tests.test_write_keeps_type_spec import add, field_type, ids_of, make, patch, refresh

database = test_upgrade_paths.database
regions_world = test_regions_spec.regions_world
pytestmark = pytest.mark.skipif(
    not (os.getenv('FRIDGE_TEST_POSTGRES_DSN') and os.getenv('FRIDGE_TEST_POSTGRES_CONTAINER')),
    reason='Requires disposable PostgreSQL',
)

MASKS = 'masks'  # the kind of a masks list (9.1)


# --- Values ---


def mask(element_id: Any, label: Optional[str] = 'cake', path: Optional[str] = None, **more: Any) -> dict[str, Any]:
    """A mask of a masks list (rule 1.1): its file, label and id, and any other keys."""
    element: dict[str, Any] = {'maskPath': path or f'masks/{element_id}.png', 'id': element_id}
    if label is not None:
        element['label'] = label
    element.update(more)
    return element


def box(element_id: Any, label: str = 'car', **more: Any) -> dict[str, Any]:
    return {'label': label, 'bbox': [0.1, 0.1, 0.2, 0.2], 'id': element_id, **more}


# --- What the sidebar is given ---


async def given_out(r: Regions, dataset_id: int) -> list[dict[str, Any]]:
    """The fields the sidebar is given (GET field-stats), which must answer 200."""
    response = await r.call(ADMIN, 'GET', f'/api/datasets/{dataset_id}/field-stats')
    assert response.status_code == 200, response.text
    entries = response.json()
    assert isinstance(entries, list), entries
    return entries


def named(entries: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [entry for entry in entries if entry.get('name') == name]


def kind(entries: list[dict[str, Any]], name: str) -> Optional[str]:
    """The kind the one entry named `name` is given; it must be given out exactly once."""
    found = named(entries, name)
    assert len(found) == 1, (f'{name!r} is given out {len(found)} times', found)
    return found[0].get('type')


def masks_kind(entries: list[dict[str, Any]], *names: str) -> str:
    """Each named field is given out once as a masks list: of kind `masks` (rule 1.5's "one kind more", 9.1)."""
    kinds = {name: kind(entries, name) for name in names}
    assert kinds == dict.fromkeys(names, MASKS), ('a masks list is given out as one entry of kind masks', kinds)
    return MASKS


def label_values(entries: list[dict[str, Any]], name: str) -> set[Any]:
    """The values listed for `<name>.label` (or any label path): its one entry's `values`."""
    found = named(entries, name)
    assert len(found) == 1, (f'{name!r} is given out {len(found)} times', found)
    values = found[0].get('values')
    assert isinstance(values, list), found[0]
    return set(values)


async def nothing_errors(r: Regions, dataset_id: int) -> None:
    """Rule 1.6's "nothing errors": the sidebar's fields, the schema and the grid's query answer 200."""
    for method, path, body in (
        ('GET', f'/api/datasets/{dataset_id}/field-stats', None),
        ('GET', f'/api/datasets/{dataset_id}/schema', None),
        ('POST', f'/api/datasets/{dataset_id}/samples/query', {'limit': 100}),
    ):
        response = await r.call(ADMIN, method, path, json=body) if body else await r.call(ADMIN, method, path)
        assert response.status_code == 200, (path, response.status_code, response.text)


async def labelled(r: Regions, dataset_id: int, query: str) -> set[int]:
    """The samples the grid shows for one filter card written in the query language (parsed by the server)."""
    return await selected(r, card(await nodes(r, query, dataset_id)), dataset_id)


async def a_field_of_the_query_language(r: Regions, dataset_id: int, query: str) -> None:
    response = await parse(r, query, dataset_id)
    assert response.status_code == 200, (query, response.text)


# --- 1.5: the kind of a list ---


def test_a_list_whose_first_element_has_a_mask_file_is_a_masks_list_given_out_once_with_its_label(regions_world):
    """1.5: a list whose first element has `maskPath` is a masks list, given out once as `masks` (9.1), right after
    the write and after a full refresh; its `<field>.label` is listed with the labels written, before any refresh (the
    label merged on the write)."""

    async def scenario(r: Regions) -> None:
        dataset_id, _ = await make(
            r,
            'masks-kind',
            {
                'a.jpg': {'masks': [mask('m1', 'cake'), mask('m2', 'strawberry')], 'other': [mask('o1', 'tea')]},
                'b.jpg': {'masks': [mask('m1', 'cup')], 'other': [mask('o1', 'tea'), mask('o2', 'pie')]},
            },
        )
        entries = await given_out(r, dataset_id)
        masks_kind(entries, 'masks', 'other')
        assert label_values(entries, 'masks.label') == {'cake', 'strawberry', 'cup'}
        # A label written later is listed before any refresh (merged on the write, as a box field's label is).
        added = await add(r, dataset_id, {'c.jpg': {'masks': [mask('m1', 'coffee')]}})
        assert added.status_code == 200, added.text
        entries = await given_out(r, dataset_id)
        assert label_values(entries, 'masks.label') == {'cake', 'strawberry', 'cup', 'coffee'}
        assert await field_type(r, dataset_id, 'masks') == 'list'
        await refresh(r, dataset_id)
        entries = await given_out(r, dataset_id)
        masks_kind(entries, 'masks', 'other')
        assert label_values(entries, 'masks.label') == {'cake', 'strawberry', 'cup', 'coffee'}
        # 10.3: the schema gives the type `masks` too.
        schema = await r.call(ADMIN, 'GET', f'/api/datasets/{dataset_id}/schema')
        assert schema.status_code == 200, schema.text
        typed = {name: [e.get('type') for e in schema.json() if e.get('name') == name] for name in ('masks', 'other')}
        assert typed == {'masks': [MASKS], 'other': [MASKS]}, typed

    regions_world(scenario)


PRECEDENCE = {
    # field: (its value, the kind it is given; None for a masks list)
    'boxes_with_masks': ([box('d1', maskPath='masks/d1.png')], 'detections'),
    'boxes': ([box('d1')], 'detections'),
    'polygons_with_masks': (
        [{'label': 'lane', 'points': [[0, 0], [0.5, 0.5], [0, 0.5]], 'maskPath': 'masks/p.png', 'id': 'p1'}],
        'polygons',
    ),
    'keypoints_with_masks': (
        [{'_type': 'keypoints', 'points': [[0.1, 0.1]], 'label': 'head', 'maskPath': 'masks/k.png', 'id': 'k1'}],
        'keypoints',
    ),
    'classifications': ([{'label': 'sunny', 'id': 'c1'}], 'classification'),
    'mask_after_a_classification': ([{'label': 'sunny', 'id': 'c1'}, mask('m1')], 'classification'),
    'masks': ([mask('m1'), mask('m2', 'cup')], None),
    'masks_with_more_keys': ([mask('m1', confidence=0.5, pixel_value=3, detection_id='d1')], None),
    'masks_without_labels': ([mask('m1', None), mask('m2', None)], None),
    'single': ({'maskPath': 'masks/single.png'}, 'segmentation'),
}


def test_every_other_list_keeps_its_kind_the_precedence_among_them_included(regions_world):
    """1.5 and 6.2: boxes, polygons and keypoints whose elements also name a mask file keep their kinds (a list of
    boxes stays a box field: section 0, point 2), a list read by its first element (a mask after a classification is a
    classification list), a single mask stays a single mask; masks lists are `masks`. Right after the write and after
    a full refresh: the discovery and the statistics read alike."""

    async def scenario(r: Regions) -> None:
        dataset_id, _ = await make(
            r,
            'masks-precedence',
            {'a.jpg': {name: value for name, (value, _) in PRECEDENCE.items()}},
        )
        for moment in ('after the write', 'after a full refresh'):
            if moment == 'after a full refresh':
                await refresh(r, dataset_id)
            entries = await given_out(r, dataset_id)
            the_kind = masks_kind(entries, *[name for name, (_, k) in PRECEDENCE.items() if k is None])
            kinds = {name: kind(entries, name) for name in PRECEDENCE}
            assert kinds == {name: k or the_kind for name, (_, k) in PRECEDENCE.items()}, (moment, kinds)
            assert label_values(entries, 'boxes_with_masks.label') == {'car'}, moment

    regions_world(scenario)


# --- 1.5's two pins (review 4) ---


def test_a_list_field_that_held_classifications_then_masks_then_classifications_again(regions_world):
    """Review 4, the first pin: a field registered `list` holding classification lists and masks lists one after the
    other reads as a masks list from the masks' write until a full refresh, also after it has gone back to
    classifications; its label holds both forms' labels; its type stays `list` throughout. After the full refresh,
    with classifications alone left, it is a classification list again."""

    async def scenario(r: Regions) -> None:
        dataset_id, ids = await make(r, 'masks-both-forms', {'a.jpg': {'f': [{'label': 'sunny', 'id': 'c1'}]}})
        assert kind(await given_out(r, dataset_id), 'f') == 'classification'
        added = await add(r, dataset_id, {'b.jpg': {'f': [mask('m1', 'cake')]}})
        assert added.status_code == 200, added.text
        ids = await ids_of(r, dataset_id)
        entries = await given_out(r, dataset_id)
        masks_kind(entries, 'f')
        assert label_values(entries, 'f.label') >= {'sunny', 'cake'}
        assert await field_type(r, dataset_id, 'f') == 'list'

        # b goes back to a classification list: still a masks list until a full refresh.
        changed = await patch(r, dataset_id, ids['b.jpg'], {'metadata': {'f': [{'label': 'rainy', 'id': 'c2'}]}})
        assert changed.status_code == 200, changed.text
        entries = await given_out(r, dataset_id)
        masks_kind(entries, 'f')
        assert 'sunny' in label_values(entries, 'f.label')  # (a label an edit writes is merged by no rule here)
        assert await field_type(r, dataset_id, 'f') == 'list'

        await refresh(r, dataset_id)
        entries = await given_out(r, dataset_id)
        assert kind(entries, 'f') == 'classification'
        assert label_values(entries, 'f.label') == {'sunny', 'rainy'}
        assert await field_type(r, dataset_id, 'f') == 'list'

    regions_world(scenario)


async def plant_a_list_from_before(r: Regions, name: str) -> tuple[int, dict[str, int]]:
    """A dataset holding a masks list as the release before left it (rule 1.6): written through the API as a
    classification list (a label, no `maskPath`: what both releases read so), then given its `maskPath`s by SQL, with
    no write through the app and no refresh. Labels: a holds cake and strawberry, b holds cup."""
    dataset_id, ids = await make(
        r,
        name,
        {
            'a.jpg': {'masks': [{'label': 'cake', 'id': 'm1'}, {'label': 'strawberry', 'id': 'm2'}]},
            'b.jpg': {'masks': [{'label': 'cup', 'id': 'm1'}]},
        },
    )
    assert kind(await given_out(r, dataset_id), 'masks') == 'classification'
    await r.database.execute(
        """UPDATE samples SET metadata = jsonb_set(metadata, '{masks}', (
               SELECT jsonb_agg(element || jsonb_build_object('maskPath', 'masks/' || (element ->> 'id') || '.png'))
               FROM jsonb_array_elements(metadata -> 'masks') AS element))
           WHERE dataset_id = $1""",
        dataset_id,
    )
    planted = await r.database.fetchval(
        "SELECT bool_and(metadata -> 'masks' -> 0 ? 'maskPath') FROM samples WHERE dataset_id = $1",
        dataset_id,
    )
    assert planted, 'the planting did not give the elements their maskPath'
    return dataset_id, ids


def test_a_list_stored_before_this_release_reads_as_the_contract_says_with_no_write_and_no_refresh(regions_world):
    """1.6: a masks list stored before this release, the dataset's lists of fields holding it as classifications,
    asked with no write and no refresh: nothing errors, its one entry is typed as classifications (the contract's
    "what it is"), `<field>.label` works with the values it had (listed, named in the query language, filtering).
    After a write of a masks list the field is in both lists of fields and is given out once as a masks list; after a
    full refresh too."""

    async def scenario(r: Regions) -> None:
        dataset_id, ids = await plant_a_list_from_before(r, 'masks-before')
        await nothing_errors(r, dataset_id)
        entries = await given_out(r, dataset_id)
        assert kind(entries, 'masks') == 'classification'
        assert label_values(entries, 'masks.label') == {'cake', 'strawberry', 'cup'}
        await a_field_of_the_query_language(r, dataset_id, 'masks.label = "cake"')
        assert await labelled(r, dataset_id, 'masks.label = "cake"') == {ids['a.jpg']}

        added = await add(r, dataset_id, {'c.jpg': {'masks': [mask('m1', 'coffee')]}})
        assert added.status_code == 200, added.text
        await nothing_errors(r, dataset_id)
        entries = await given_out(r, dataset_id)
        masks_kind(entries, 'masks')
        assert label_values(entries, 'masks.label') >= {'cake', 'strawberry', 'cup', 'coffee'}
        assert await labelled(r, dataset_id, 'masks.label = "cake"') == {ids['a.jpg']}

        await refresh(r, dataset_id)
        entries = await given_out(r, dataset_id)
        masks_kind(entries, 'masks')
        assert label_values(entries, 'masks.label') == {'cake', 'strawberry', 'cup', 'coffee'}

    regions_world(scenario)


def test_a_list_from_before_this_release_cleared_and_written_again_as_single_masks_is_given_out_once(regions_world):
    """Review 4, the second pin: a list from before this release (in the classifications' list of fields), cleared,
    then written again as single masks: the field is now in both lists of fields, registered `object`, and is given out
    exactly once, as a single mask."""

    async def scenario(r: Regions) -> None:
        dataset_id, _ = await plant_a_list_from_before(r, 'masks-cleared')
        cleared = await r.call(ADMIN, 'POST', f'/api/datasets/{dataset_id}/fields/masks/clear')
        assert cleared.status_code == 200, cleared.text
        added = await add(r, dataset_id, {'c.jpg': {'masks': {'maskPath': 'masks/single.png'}}})
        assert added.status_code == 200, added.text
        assert await field_type(r, dataset_id, 'masks') == 'object'
        entries = await given_out(r, dataset_id)
        assert kind(entries, 'masks') == 'segmentation'
        await nothing_errors(r, dataset_id)

    regions_world(scenario)


# --- 1.8: a list named `segmentation` ---


def test_a_list_named_segmentation_is_a_masks_list_with_its_label(regions_world):
    """1.8: the field named `segmentation` holding a list is a masks list like any other: given out once under the
    masks lists' kind, with `segmentation.label` listed right after the write (merged on the write, which today it is
    not) and after a full refresh, named in the query language and filtering."""

    async def scenario(r: Regions) -> None:
        dataset_id, ids = await make(
            r,
            'masks-segmentation',
            {
                'a.jpg': {'segmentation': [mask('m1', 'weed'), mask('m2', 'corn')], 'other': [mask('o1')]},
                'b.jpg': {'segmentation': [mask('m1', 'corn')]},
            },
        )
        for moment in ('after the write', 'after a full refresh'):
            if moment == 'after a full refresh':
                await refresh(r, dataset_id)
            entries = await given_out(r, dataset_id)
            masks_kind(entries, 'segmentation', 'other')
            assert label_values(entries, 'segmentation.label') == {'weed', 'corn'}, moment
            await a_field_of_the_query_language(r, dataset_id, 'segmentation.label = "weed"')
            assert await labelled(r, dataset_id, 'segmentation.label = "weed"') == {ids['a.jpg']}, moment

    regions_world(scenario)


# --- 6.1: the single mask stays as it is ---


# Single masks as main gives them out: each its own entry of kind `segmentation`, but the field named `segmentation`,
# whose name's own reading keeps it out of the single masks' list: it is given out as an object field, and its
# classes as `segmentation.labels`.
SINGLE_KINDS = {
    'instance_mask_000': 'segmentation',
    'instance_mask_001': 'segmentation',
    'instance_mask_000_bank_1': 'segmentation',
    'segmentation': 'object',
}


def test_single_masks_numbered_and_bank_fields_included_are_recognised_as_today(regions_world):
    """6.1, a pin (passes on main): single masks (`{"maskPath": ...}` a field), the importers' numbered fields and
    `_bank_N` fields among them, and the field named `segmentation`, are given out as main gives them (SINGLE_KINDS),
    `segmentation.labels` listing its classes, each registered `object`, right after the write and after a full
    refresh."""

    async def scenario(r: Regions) -> None:
        metadata: dict[str, Any] = {name: {'maskPath': f'masks/{name}.png'} for name in SINGLE_KINDS}
        metadata['segmentation']['labels'] = ['weed']
        dataset_id, _ = await make(r, 'masks-single', {'a.jpg': metadata})
        for moment in ('after the write', 'after a full refresh'):
            if moment == 'after a full refresh':
                await refresh(r, dataset_id)
            entries = await given_out(r, dataset_id)
            assert {name: kind(entries, name) for name in SINGLE_KINDS} == SINGLE_KINDS, moment
            assert 'weed' in label_values(entries, 'segmentation.labels'), moment
            for name in SINGLE_KINDS:
                assert await field_type(r, dataset_id, name) == 'object'

    regions_world(scenario)


def test_the_box_field_of_a_dataset_keeps_its_label_values_whether_or_not_its_boxes_have_masks(regions_world):
    """6.2, a pin: two box fields holding the same boxes, one with a mask file on each box, give out the same kind and
    the same `<field>.label` values, and a filter on either label finds the same samples."""

    async def scenario(r: Regions) -> None:
        rows = {
            'a.jpg': [box('d1', 'car'), box('d2', 'truck')],
            'b.jpg': [box('d1', 'car')],
            'c.jpg': [],
        }
        dataset_id, _ = await make(
            r,
            'masks-boxes',
            {
                path: {'plain': boxes, 'with_masks': [{**b, 'maskPath': f'masks/{b["id"]}.png'} for b in boxes]}
                for path, boxes in rows.items()
            },
        )
        entries = await given_out(r, dataset_id)
        assert kind(entries, 'plain') == kind(entries, 'with_masks') == 'detections'
        assert label_values(entries, 'plain.label') == label_values(entries, 'with_masks.label') == {'car', 'truck'}
        for value in ('car', 'truck'):
            assert await labelled(r, dataset_id, f'plain.label = "{value}"') == await labelled(
                r,
                dataset_id,
                f'with_masks.label = "{value}"',
            )

    regions_world(scenario)


def test_the_lists_are_stored_as_sent(regions_world):
    """1.7: writers check nothing more than today: masks lists with elements that cannot be drawn (no id, a duplicate
    id, a `pixel_value` that is no whole number from 1 to 255, ids that are neither text nor a whole number, an id past
    what the page holds exactly) are stored as sent, and read back so through the API."""

    async def scenario(r: Regions) -> None:
        odd = [
            mask('ok'),
            {'maskPath': 'masks/no-id.png', 'label': 'cake'},
            mask('dup'),
            mask('dup'),
            mask('p0', pixel_value=0),
            mask('p256', pixel_value=256),
            mask('p-half', pixel_value=2.5),
            mask('p-text', pixel_value='3'),
            mask(7.5),
            mask(True),
            mask(None),
            mask({'a': 1}),
        ]
        dataset_id, ids = await make(r, 'masks-as-sent', {'a.jpg': {'masks': odd}})
        response = await post(
            r,
            f'/api/datasets/{dataset_id}/samples/query',
            {'filters': {'field': 'id', 'operator': 'in', 'value': [ids['a.jpg']]}, 'limit': 1},
        )
        assert response.status_code == 200, response.text
        [item] = response.json()['items']
        assert item['metadata']['masks'] == json.loads(json.dumps(odd))
        sent = await add(r, dataset_id, {'big.jpg': {'masks': [mask(9007199254740993)]}})
        assert sent.status_code == 200, sent.text
        stored = await r.database.fetchval(
            "SELECT metadata -> 'masks' -> 0 ->> 'id' FROM samples WHERE dataset_id = $1 AND filepath = 'big.jpg'",
            dataset_id,
        )
        assert stored == '9007199254740993'

    regions_world(scenario)
