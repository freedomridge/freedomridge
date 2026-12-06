"""A field that holds a list of instance masks (contract g13, rules 1.5, 1.6, 1.8, 2 and 6): its kind `masks` in the
dataset's fields, its `<field>.label`, and the kinds every other list keeps."""

# ruff: noqa: F811
# flake8: noqa: F811
import os

import pytest

from backend.label_fields import overlay_type
from backend.routers import datasets
from backend.routers import filter_query as filter_query_router
from backend.tests.statistics_helpers import run_refresh
from backend.tests.test_field_registry_postgres import USER, ingest, registry_database  # noqa: F401

needs_database = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')
MASKS = [
    {'maskPath': '/m/a.png', 'label': 'cup', 'id': 'a'},
    {'maskPath': '/m/b.png', 'label': 'coffee', 'id': 'b', 'confidence': 0.8},
]
BOXES_WITH_MASKS = [{'label': 'car', 'bbox': [0.1, 0.1, 0.2, 0.2], 'id': 'c', 'maskPath': '/m/c.png'}]


@pytest.mark.parametrize(
    ('value', 'kind'),
    [
        (MASKS, 'masks'),
        ([{'maskPath': '/m/a.png', 'id': 1}], 'masks'),  # no label: read as nothing before
        (BOXES_WITH_MASKS, 'detections'),  # a box with a mask is a box
        ([{'maskPath': '/m/a.png', '_type': 'keypoints', 'points': [[0, 0]]}], 'keypoints'),
        ([{'maskPath': '/m/a.png', 'label': 'x', 'points': [[0, 0], [1, 1]]}], 'polygons'),
        ([{'maskPath': '/m/a.png', '_type': 'cuboid'}], 'cuboids'),
        ([{'label': 'x'}], 'classification'),
        ({'maskPath': '/m/a.png'}, 'segmentation'),  # the single mask is as it was
        ({'maskPath': '/m/a.png', 'label': 'x'}, 'segmentation'),
        ([], None),
    ],
)
def test_the_kind_of_a_list_has_masks_after_boxes_keypoints_and_polygons(value, kind):
    assert overlay_type(value) == kind


class _Fields(dict):
    """The dataset's fields by name, and every entry as given out (a name given twice is two entries)."""

    def __init__(self, response):
        super().__init__((field['name'], field) for field in response)
        self.response = response


async def _fields():
    return _Fields(await datasets._get_dataset_field_stats_impl(1, None))


async def _cache(database, name):
    return await database.fetchval(
        'SELECT unique_values FROM dataset_field_stats WHERE dataset_id=1 AND field_name=$1',
        name,
    )


def _entries(fields, name):
    return [field for field in fields.response if field['name'] == name]


@needs_database
def test_a_masks_list_is_one_entry_of_kind_masks_with_its_label_before_and_after_a_refresh(
    registry_database,
    monkeypatch,
):
    async def scenario(database):
        monkeypatch.setattr(filter_query_router, 'db', database)
        await ingest([{'instances': MASKS, 'boxes': BOXES_WITH_MASKS, 'mask': {'maskPath': '/m/s.png'}}, {}])
        for refresh in (False, True):
            if refresh:
                await database.execute('UPDATE datasets SET stats_need_refresh = TRUE, stats_full_refreshed_at = NULL')
                await run_refresh(database, 1)
            response = await datasets._get_dataset_field_stats_impl(1, None)
            assert [field['type'] for field in response if field['name'] == 'instances'] == ['masks']
            fields = {field['name']: field for field in response}
            assert fields['instances.label']['values'] == ['coffee', 'cup']
            assert fields['boxes']['type'] == 'detections' and fields['boxes.label']['values'] == ['car']
            assert fields['mask']['type'] == 'segmentation' and 'mask.label' not in fields
            schema = {field['name']: field for field in await datasets.get_dataset_schema(1)}
            assert (schema['instances']['type'], schema['boxes']['type']) == ('masks', 'detections')
            assert await _cache(database, '__mask_overlay_fields__') == ['instances', 'mask']
            assert 'instances' not in (await _cache(database, '__classification_fields__') or [])
            # `instances.label` is a field of the query language, after a full refresh too
            kinds = await filter_query_router.field_kinds(1)
            paths = await filter_query_router.list_paths(1, kinds)
            assert paths['instances.label'] == 'instances' and paths['boxes.label'] == 'boxes'
            for operator, value, total in (('=', 'cup', 1), ('in', ['coffee'], 1), ('not in', ['cup'], 0)):
                result = await datasets.list_samples_post(
                    1,
                    datasets.SamplesRequest(filters={'field': 'instances.label', 'operator': operator, 'value': value}),
                )
                assert result['total'] == total, (operator, value)

    registry_database(scenario)


@needs_database
def test_a_new_label_written_shows_in_the_label_field_before_any_refresh(registry_database):
    async def scenario(database):
        await ingest([{'instances': MASKS}])
        assert (await _fields())['instances.label']['values'] == ['coffee', 'cup']
        await ingest([{'instances': [{'maskPath': '/m/d.png', 'label': 'saucer', 'id': 'd'}]}], prefix='later')
        assert (await _fields())['instances.label']['values'] == ['coffee', 'cup', 'saucer']

    registry_database(scenario)


@needs_database
def test_a_list_named_segmentation_is_a_masks_list_with_its_label(registry_database):
    async def scenario(database):
        await ingest([{'segmentation': MASKS}])
        fields = await _fields()
        assert [field['type'] for field in _entries(fields, 'segmentation')] == ['masks']
        assert fields['segmentation.label']['values'] == ['coffee', 'cup']
        assert 'segmentation.labels' not in fields

    registry_database(scenario)


@needs_database
def test_a_list_stored_before_this_release_reads_as_a_classification_until_its_first_write(registry_database):
    """Rule 1.6: the release before kept such a list in the classifications' cache only. With no write and no refresh
    since, its entry is typed classification with its eye, and `<field>.label` has the values it had; nothing errors.
    The first write that holds it makes it a masks list, one entry."""

    async def scenario(database):
        await ingest([{'instances': MASKS}])
        await datasets._get_dataset_field_stats_impl(1, None)
        await database.execute(
            """UPDATE dataset_field_stats SET unique_values = array_remove(unique_values, 'instances')
               WHERE dataset_id = 1 AND field_name = '__mask_overlay_fields__'""",
        )
        await database.execute(
            """UPDATE dataset_field_stats SET unique_values = ARRAY['instances']
               WHERE dataset_id = 1 AND field_name = '__classification_fields__'""",
        )
        fields = await _fields()
        assert [field['type'] for field in _entries(fields, 'instances')] == ['classification']
        assert fields['instances.label']['values'] == ['coffee', 'cup']
        result = await datasets.list_samples_post(
            1,
            datasets.SamplesRequest(filters={'field': 'instances.label', 'operator': '=', 'value': 'cup'}),
        )
        assert result['total'] == 1
        await ingest([{'instances': MASKS}], prefix='later')
        fields = await _fields()
        assert [field['type'] for field in _entries(fields, 'instances')] == ['masks']
        assert fields['instances.label']['values'] == ['coffee', 'cup']

    registry_database(scenario)


@needs_database
def test_a_list_field_holding_classifications_and_masks_by_turns_merges_both_labels(registry_database):
    """Rule 1.5's pin: a field registered `list` holds classification lists, then masks lists, then classifications
    again. Each value keeps its own form; the label holds both, and the field reads as a masks list until a refresh."""

    async def scenario(database):
        await ingest([{'tags_or_masks': [{'label': 'sunny'}]}])
        assert (await _fields())['tags_or_masks']['type'] == 'classification'
        await ingest([{'tags_or_masks': MASKS}], on_duplicate='update')  # the same sample, written again
        fields = await _fields()
        assert [field['type'] for field in _entries(fields, 'tags_or_masks')] == ['masks']
        await ingest([{'tags_or_masks': [{'label': 'rainy'}]}], on_duplicate='update')
        fields = await _fields()
        assert [field['type'] for field in _entries(fields, 'tags_or_masks')] == ['masks']
        assert fields['tags_or_masks.label']['values'] == ['coffee', 'cup', 'rainy', 'sunny']
        await database.execute('UPDATE datasets SET stats_need_refresh = TRUE, stats_full_refreshed_at = NULL')
        await run_refresh(database, 1)
        fields = await _fields()
        assert [field['type'] for field in _entries(fields, 'tags_or_masks')] == ['classification']
        assert fields['tags_or_masks.label']['values'] == ['rainy']

    registry_database(scenario)


@needs_database
def test_a_list_from_before_cleared_and_written_as_single_masks_is_given_out_once(registry_database):
    async def scenario(database):
        await ingest([{'instances': [{'label': 'old'}]}])
        await datasets._get_dataset_field_stats_impl(1, None)
        await datasets.clear_field(1, 'instances', USER)
        await ingest([{'instances': {'maskPath': '/m/s.png'}}], prefix='later')
        # As the release before left it: the name is still in the classifications' cache.
        await database.execute(
            """UPDATE dataset_field_stats SET unique_values = ARRAY(SELECT DISTINCT unnest(
                   COALESCE(unique_values, '{}') || ARRAY['instances']))
               WHERE dataset_id = 1 AND field_name = '__classification_fields__'""",
        )
        fields = await datasets._get_dataset_field_stats_impl(1, None)
        assert [field['type'] for field in fields if field['name'] == 'instances'] == ['segmentation']

    registry_database(scenario)
