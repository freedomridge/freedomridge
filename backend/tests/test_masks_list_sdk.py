"""The SDK's instance masks (contract g13, rules 1.4 and 9.5): `InstanceMask`, `InstanceMasks` and `Detection`'s
`mask_path`, JSON types that upload unchanged and read back as written."""

# ruff: noqa: F811
# flake8: noqa: F811
import asyncio
import json
import os

import fridge
import pytest
from fridge import Detection, InstanceMask, InstanceMasks, Sample
from fridge.core.labels import _new_id

from backend.routers import datasets
from backend.tests.test_access_rule_spec import world  # noqa: F401
from backend.tests.test_add_samples_from_objects import handle, no_array_fields, sdk  # noqa: F401
from backend.tests.test_field_registry_postgres import USER, registry_database  # noqa: F401


def test_an_instance_mask_holds_what_it_is_given_and_makes_an_id_as_a_detection_does():
    mask = InstanceMask('s3://b/m/1.png', 'cup')
    assert set(mask) == {'maskPath', 'label', 'id'}  # left-out arguments are absent keys, not nulls
    assert (mask.maskPath, mask.label) == ('s3://b/m/1.png', 'cup')
    assert isinstance(mask.id, str) and len(mask.id) == len(_new_id()) == len(Detection('x', [0, 0, 1, 1]).id)
    assert InstanceMask('/m.png', 'cup').id != mask.id

    full = InstanceMask(
        '/m/1.png',
        'coffee',
        id=7,
        detection_id='box-3',
        confidence=0.25,
        pixel_value=3,
        occluded=True,
        source='model',
    )
    assert dict(full) == {
        'maskPath': '/m/1.png',
        'label': 'coffee',
        'id': 7,
        'detection_id': 'box-3',
        'confidence': 0.25,
        'pixel_value': 3,
        'attributes': {'occluded': True, 'source': 'model'},  # stored as a Detection's other attributes are
    }
    assert InstanceMask('/m.png', 'a', id=0)['id'] == 0  # a whole number id, 0 included, is kept
    assert InstanceMasks([full, mask]) == [full, mask] and InstanceMasks() == []
    assert json.loads(json.dumps(InstanceMasks([full]))) == [dict(full)]


@pytest.mark.parametrize(
    ('arguments', 'refused'),
    [
        ({'id': True}, 'id must be text or a whole number'),
        ({'id': 7.5}, 'id must be text or a whole number'),
        ({'id': [1]}, 'id must be text or a whole number'),
        ({'id': {'n': 1}}, 'id must be text or a whole number'),
        ({'id': float('nan')}, 'id must be text or a whole number'),
        ({'pixel_value': '3'}, 'pixel_value must be a whole number from 1 to 255'),
        ({'pixel_value': 0}, 'pixel_value must be a whole number from 1 to 255'),
        ({'pixel_value': 256}, 'pixel_value must be a whole number from 1 to 255'),
        ({'pixel_value': 2.5}, 'pixel_value must be a whole number from 1 to 255'),
        ({'pixel_value': True}, 'pixel_value must be a whole number from 1 to 255'),
    ],
)
def test_an_instance_mask_refuses_what_the_app_could_not_draw(arguments, refused):
    with pytest.raises(ValueError, match=refused):
        InstanceMask('/m.png', 'cup', **arguments)


def test_whole_numbers_and_text_are_taken_as_given():
    assert InstanceMask('/m.png', 'cup', id='07')['id'] == '07'
    assert InstanceMask('/m.png', 'cup', id=2**60)['id'] == 2**60
    assert InstanceMask('/m.png', 'cup', id=7.0)['id'] == 7.0
    assert InstanceMask('/m.png', 'cup', pixel_value=3.0)['pixel_value'] == 3
    assert [InstanceMask('/m.png', 'cup', pixel_value=v)['pixel_value'] for v in (1, 255)] == [1, 255]
    assert dict(Detection('car', [0, 0, 1, 1], id=True, mask_path='/m.png'))['id'] is True  # Detection as before


def test_a_detection_takes_the_path_of_its_mask():
    box = Detection('car', [0.1, 0.1, 0.2, 0.2], mask_path='/m/car.png', id='c')
    assert dict(box) == {'label': 'car', 'bbox': [0.1, 0.1, 0.2, 0.2], 'id': 'c', 'maskPath': '/m/car.png'}
    assert 'maskPath' not in Detection('car', [0.1, 0.1, 0.2, 0.2])


def test_the_package_gives_them_at_its_top_level():
    assert fridge.InstanceMask is InstanceMask and fridge.InstanceMasks is InstanceMasks
    assert {'InstanceMask', 'InstanceMasks'} <= set(fridge.__all__)


@pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')
def test_they_upload_unchanged_and_read_back_as_written(registry_database):
    async def scenario(database):
        sample = Sample('/images/a.jpg')
        sample.instances = InstanceMasks(
            [
                InstanceMask('/m/a-1.png', 'cup', id='a1'),
                InstanceMask('/m/a.png', 'coffee', id=2, pixel_value=1, confidence=0.9),
                InstanceMask('/m/a.png', 'saucer', id=3, pixel_value=2, detection_id='b1'),
            ],
        )
        sample.boxes = [Detection('cup', [0.1, 0.1, 0.3, 0.3], id='b1', mask_path='/m/a-1.png')]
        payload = sample.to_dict()
        assert payload['metadata']['instances'] == [dict(mask) for mask in sample.instances]
        await datasets.add_samples(1, {'samples': [payload]}, user=USER)
        [row] = (await datasets.list_samples_post(1, datasets.SamplesRequest()))['items']
        assert row['metadata']['instances'] == payload['metadata']['instances']
        assert row['metadata']['boxes'] == payload['metadata']['boxes']
        fields = {field['name']: field for field in await datasets._get_dataset_field_stats_impl(1, None)}
        assert fields['instances']['type'] == 'masks' and fields['boxes']['type'] == 'detections'
        assert fields['instances.label']['values'] == ['coffee', 'cup', 'saucer']

    registry_database(scenario)


@pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')
def test_the_sdk_uploads_reads_back_and_copies_them_with_new_paths(world, sdk):
    """Through the SDK and the app's own routes: an upload, a read back, and a copy whose path_prefixes rewrite each
    mask's path in the list as a single mask's path is rewritten (rule 6.3)."""

    async def scenario(w):
        for dataset_id in (1001, 1002):
            await w.dataset(dataset_id)
        client = sdk(w)
        source, target = handle(client, 1001, 'source'), handle(client, 1002, 'target')
        masks = InstanceMasks(
            [InstanceMask('/m/a-1.png', 'cup', id='a1'), InstanceMask('/m/a.png', 'coffee', id=2, pixel_value=1)],
        )
        sample = Sample('/m/a.jpg', metadata={'instances': masks, 'single': {'maskPath': '/m/s.png'}})
        await asyncio.to_thread(source.add_samples, [sample])
        read = await asyncio.to_thread(source.__getitem__, '/m/a.jpg')
        assert read.metadata['instances'] == [dict(mask) for mask in masks]

        answer = await asyncio.to_thread(target.add_samples_from, source, path_prefixes={'/m': 'photos'})
        assert answer['added'] == 1
        copy = await asyncio.to_thread(target.__getitem__, 'photos/a.jpg')
        assert [mask['maskPath'] for mask in copy.metadata['instances']] == ['photos/a-1.png', 'photos/a.png']
        assert copy.metadata['single'] == {'maskPath': 'photos/s.png'}
        assert [{k: v for k, v in mask.items() if k != 'maskPath'} for mask in copy.metadata['instances']] == [
            {k: v for k, v in dict(mask).items() if k != 'maskPath'} for mask in masks
        ]

    world(scenario)
