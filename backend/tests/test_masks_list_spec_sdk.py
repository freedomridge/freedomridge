"""The SDK's side of a masks list (contract g13, rule 1.4): `InstanceMask`, `InstanceMasks`, `Detection(mask_path=)`,
and `Segmentation` as it is. The classes are asked as plain Python; the upload and the read back as a script drives the
SDK, its requests served by the app in the test's own process (the region tests' world, test_paths_do_not_change_spec's
signed-in SDK). Written from the contract, not from the code.

What the contract settles (section 9.5), as these tests use it:
- An `InstanceMask`'s made id is made the same way as a `Detection`'s today: the tests ask for the same form (its
  type, its length, hexadecimal text when a Detection's is), different for two masks made alike, kept by the upload.
- A left-out optional argument is an absent key, not a null; other attributes are stored under the key `attributes`
  (as a `Detection` stores them); a given id is kept as given, 0 included (corrected 9.5).
- `fridge.InstanceMask` and `fridge.InstanceMasks` are at the package's top level.

Where the contract leaves a point open, these tests read it this way:
- "JSON types like Detection and Detections": an `InstanceMask` is a dict (and JSON-serialisable as one), an
  `InstanceMasks` a list; the arguments land under the keys of rule 1.1 (`mask_path` as `maskPath`, `pixel_value`,
  `detection_id`, `confidence`, `id`, `label`).
"""

import json
import os
import re
from typing import Any

import fridge
import pytest
from fridge.core.dataset import Dataset
from fridge.core.sample import Sample

from backend.tests import test_regions_spec, test_upgrade_paths
from backend.tests.test_masks_list_spec import given_out, masks_kind
from backend.tests.test_paths_do_not_change_spec import sdk, signed_in
from backend.tests.test_regions_spec import Regions

database = test_upgrade_paths.database
regions_world = test_regions_spec.regions_world
needs_database = pytest.mark.skipif(
    not (os.getenv('FRIDGE_TEST_POSTGRES_DSN') and os.getenv('FRIDGE_TEST_POSTGRES_CONTAINER')),
    reason='Requires disposable PostgreSQL',
)


def sdk_class(name: str) -> Any:
    """`fridge.<name>`, which the contract names."""
    found = getattr(fridge, name, None)
    assert found is not None, f'the SDK has no fridge.{name}'
    return found


# --- The classes ---


def test_an_instance_mask_without_a_pixel_value_is_a_dict_with_its_file_label_and_a_made_id():
    instance_mask = sdk_class('InstanceMask')
    one = instance_mask('masks/a.png', 'cake')
    other = instance_mask('masks/a.png', 'cake')
    assert isinstance(one, dict)
    assert set(one) == {'maskPath', 'label', 'id'}, one
    assert (one['maskPath'], one['label']) == ('masks/a.png', 'cake')
    detection_id = fridge.Detection('car', bbox=[0, 0, 1, 1])['id']
    for made in (one['id'], other['id']):
        assert type(made) is type(detection_id), (made, detection_id)
        if isinstance(made, str):
            assert len(made) == len(detection_id), (made, detection_id)
            assert all(c in '0123456789abcdef' for c in made) == all(c in '0123456789abcdef' for c in detection_id)
    assert one['id'] != other['id']
    assert json.loads(json.dumps(one)) == dict(one)


def test_an_instance_mask_with_every_argument_keeps_each_under_its_key():
    instance_mask = sdk_class('InstanceMask')
    packed = instance_mask(
        'masks/packed.png',
        'strawberry',
        id='m2',
        detection_id='b7',
        confidence=0.75,
        pixel_value=3,
    )
    assert dict(packed) == {
        'maskPath': 'masks/packed.png',
        'label': 'strawberry',
        'id': 'm2',
        'detection_id': 'b7',
        'confidence': 0.75,
        'pixel_value': 3,
    }
    by_keyword = instance_mask(mask_path='masks/a.png', label='cup', id=7, pixel_value=255)
    assert dict(by_keyword) == {'maskPath': 'masks/a.png', 'label': 'cup', 'id': 7, 'pixel_value': 255}


def test_an_instance_masks_extra_keywords_are_kept_under_attributes_as_a_detections_are():
    """9.5: other attributes are stored under the key `attributes`, as a `Detection` stores them, not beside the
    named keys."""
    instance_mask = sdk_class('InstanceMask')
    one = instance_mask('masks/a.png', 'cake', id='m1', source='model-v2', iscrowd=1)
    assert dict(one) == {
        'maskPath': 'masks/a.png',
        'label': 'cake',
        'id': 'm1',
        'attributes': {'source': 'model-v2', 'iscrowd': 1},
    }
    detection = fridge.Detection('cake', bbox=[0, 0, 1, 1], id='d1', source='model-v2', iscrowd=1)
    assert one['attributes'] == detection['attributes']


def test_an_instance_masks_given_id_is_kept_as_given_0_included():
    """9.5: a given id is never replaced, 0 too (the route finds the element by it), text or number."""
    instance_mask = sdk_class('InstanceMask')
    for given in (0, 7, 'm1', '0'):
        assert instance_mask('masks/a.png', 'cake', id=given)['id'] == given, given


@pytest.mark.parametrize(
    'given',
    [{'pixel_value': value} for value in ('3', 0, 256, 2.5, True, False, -1)]
    + [{'id': value} for value in (True, False, 7.5, [1], {'a': 1})],
    ids=lambda given: f'{next(iter(given))}={next(iter(given.values()))!r}',
)
def test_an_instance_mask_refuses_what_the_page_could_not_draw_saying_why(given):
    """10.16 (N3): a `pixel_value` that is no whole number from 1 to 255 (a text, 0, 256, 2.5, a bool, -1) and an `id`
    that is neither text nor a whole number (a bool, 7.5, a list, a dict) raise ValueError, whose message names the
    argument at fault."""
    instance_mask = sdk_class('InstanceMask')
    with pytest.raises(ValueError) as refused:
        instance_mask('masks/a.png', 'cake', **given)
    assert re.search(rf'\b{next(iter(given))}\b', str(refused.value)), str(refused.value)


@pytest.mark.parametrize(
    'given',
    [{'id': 'a'}, {'id': 7}, {'id': 0}, {'id': -3}, {'id': 7.0}, {'pixel_value': 1}, {'pixel_value': 255}]
    + [{'pixel_value': 3.0}, {'pixel_value': None}],
    ids=lambda given: f'{next(iter(given))}={next(iter(given.values()))!r}',
)
def test_an_instance_mask_takes_text_and_whole_number_ids_and_pixel_values_from_1_to_255(given):
    """10.16 (N3) with 9.4: a text id, a whole number id (0 and a negative one included) and a whole-valued float id
    are taken; a pixel_value from 1 to 255, 3.0 (which is 3) and None (as if left out) are taken."""
    instance_mask = sdk_class('InstanceMask')
    made = instance_mask('masks/a.png', 'cake', **given)
    assert made['maskPath'] == 'masks/a.png'


def test_instance_masks_is_a_list_of_them():
    instance_mask, instance_masks = sdk_class('InstanceMask'), sdk_class('InstanceMasks')
    a, b = instance_mask('masks/a.png', 'cake', id='a'), instance_mask('masks/b.png', 'cup', id='b', pixel_value=1)
    masks = instance_masks([a, b])
    assert isinstance(masks, list)
    assert list(masks) == [a, b]
    assert json.loads(json.dumps(masks)) == [dict(a), dict(b)]
    assert list(instance_masks()) == []


def test_a_detection_takes_a_mask_path_as_its_mask_file():
    with_mask = fridge.Detection('car', bbox=[0.1, 0.2, 0.3, 0.4], id='d1', mask_path='masks/d1.png')
    assert with_mask['maskPath'] == 'masks/d1.png'
    assert with_mask['bbox'] == [0.1, 0.2, 0.3, 0.4]
    assert 'mask_path' not in with_mask and 'mask_path' not in (with_mask.get('attributes') or {}), with_mask
    plain = fridge.Detection('car', bbox=[0.1, 0.2, 0.3, 0.4], id='d1')
    assert 'maskPath' not in plain
    assert {key: value for key, value in with_mask.items() if key != 'maskPath'} == dict(plain)


def test_segmentation_stays_as_it_is():
    assert dict(fridge.Segmentation('masks/s.png')) == {'maskPath': 'masks/s.png'}
    assert dict(fridge.Segmentation('masks/s.png', labels=['weed'])) == {'maskPath': 'masks/s.png', 'labels': ['weed']}


# --- An upload and a read back ---


@needs_database
def test_instance_masks_and_detections_with_masks_upload_unchanged_and_read_back(regions_world, monkeypatch):
    """1.4: an `InstanceMasks` (masks with and without `pixel_value`, one with a made id) and `Detections` whose boxes
    carry `mask_path` upload as they are: read back through the SDK and stored by the database exactly as built; the
    masks list is given out as a masks list and the box field as a box field."""

    async def scenario(r: Regions) -> None:
        signed_in(r, monkeypatch)
        instance_mask, instance_masks = sdk_class('InstanceMask'), sdk_class('InstanceMasks')
        masks = instance_masks(
            [
                instance_mask('masks/a.png', 'cake', confidence=0.5),
                instance_mask('masks/packed.png', 'strawberry', id='m2', pixel_value=1, detection_id='d1'),
                instance_mask('masks/packed.png', 'cup', id=3, pixel_value=2),
            ],
        )
        boxes = fridge.Detections(
            [
                fridge.Detection('car', bbox=[0.1, 0.1, 0.2, 0.2], id='d1', mask_path='masks/d1.png'),
                fridge.Detection('truck', bbox=[0.5, 0.5, 0.2, 0.2], id='d2'),
            ],
        )
        built = json.loads(json.dumps({'masks': masks, 'boxes': boxes}))

        def upload_and_read() -> tuple[int, dict[str, Any]]:
            ds = Dataset('sdk-masks')
            ds.add_samples([Sample(filepath='a.jpg', metadata={'masks': masks, 'boxes': boxes})])
            read = Dataset('sdk-masks')['a.jpg']
            return int(ds.id or 0), json.loads(json.dumps(read.metadata))

        dataset_id, read = await sdk(upload_and_read)
        assert {'masks': read['masks'], 'boxes': read['boxes']} == built
        stored = await r.database.fetchval(
            "SELECT jsonb_build_object('masks', metadata -> 'masks', 'boxes', metadata -> 'boxes') FROM samples "
            "WHERE dataset_id = $1 AND filepath = 'a.jpg'",
            dataset_id,
        )
        assert stored == built
        entries = await given_out(r, dataset_id)
        masks_kind(entries, 'masks')
        assert [entry.get('type') for entry in entries if entry.get('name') == 'boxes'] == ['detections']

    regions_world(scenario)
