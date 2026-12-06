"""A version restore ends as the upgrade's repair leaves a dataset (rule 2.2): a version saved before this release
brings back its own values, planted here by SQL in its snapshot as the release before stored them. The restore's
answer names what it repaired and what it left; a promoted field whose type it would change, or whose index would
refuse a value of the version, refuses the restore before anything is written."""

import os

import pytest

from backend.api_errors import CodedHTTPException
from backend.routers import versions
from backend.tests import test_field_registry_postgres

registry_database = test_field_registry_postgres.registry_database
ingest, USER = test_field_registry_postgres.ingest, test_field_registry_postgres.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)


async def saved_with(database, values: dict):
    """A version of the dataset whose snapshot holds, for each filepath, these values (merged into what it saved), as
    a version saved before this release could hold them."""
    version = await versions.create_version(1, versions.CreateVersionRequest(name='saved'))
    for filepath, metadata in values.items():
        await database.execute(
            'UPDATE version_snapshots SET metadata = metadata || $3 WHERE version_id = $1 AND filepath = $2',
            version['id'],
            filepath,
            metadata,
        )
    return version['id']


async def restore(version_id):
    return await versions.revert_to_version(1, version_id, user=USER)


async def held(database, field):
    rows = await database.fetch(
        'SELECT filepath, (metadata -> $1)::text AS value FROM samples WHERE dataset_id = 1 ORDER BY filepath',
        field,
    )
    return {row['filepath']: row['value'] for row in rows}


async def field_type(database, field):
    return await database.fetchval(
        'SELECT field_type FROM dataset_fields WHERE dataset_id = 1 AND field_name = $1',
        field,
    )


def test_a_restore_converts_what_converts_and_says_so(registry_database):
    async def scenario(database):
        await ingest([{'n': 1}, {'n': 2}], prefix='s')
        version_id = await saved_with(database, {'s-1.jpg': {'n': '4.50'}})
        await ingest([{'n': 3}], prefix='newer')  # kept by the restore
        answer = await restore(version_id)
        assert await held(database, 'n') == {'newer-0.jpg': '3', 's-0.jpg': '1', 's-1.jpg': '4.5'}
        assert answer['repaired'] == [{'field': 'n', 'type_before': 'number', 'type_after': 'number', 'converted': 1}]
        assert answer['left'] == []
        assert await field_type(database, 'n') == 'number'

    registry_database(scenario)


def test_a_restore_whose_values_no_longer_fit_gives_the_field_the_type_they_call_for(registry_database):
    async def scenario(database):
        await ingest([{'license': 1}, {'license': 2}], prefix='s')
        version_id = await saved_with(database, {'s-1.jpg': {'license': 'CC BY 2.0'}})
        answer = await restore(version_id)
        assert await field_type(database, 'license') == 'string'
        assert answer['repaired'] == [
            {'field': 'license', 'type_before': 'number', 'type_after': 'string', 'converted': 0},
        ]
        assert (await held(database, 'license'))['s-1.jpg'] == '"CC BY 2.0"'

    registry_database(scenario)


def test_a_restore_names_a_field_it_leaves(registry_database):
    async def scenario(database):
        await ingest([{'note': 'a'}, {'note': 'b'}], prefix='s')
        version_id = await saved_with(database, {'s-1.jpg': {'note': ['x']}})
        answer = await restore(version_id)
        assert answer['repaired'] == []
        assert answer['left'] == [{'field': 'note', 'type': 'string', 'kinds': ['list', 'string']}]
        assert (await held(database, 'note'))['s-1.jpg'] == '["x"]'

    registry_database(scenario)


async def promoted(database, field):
    await database.execute(
        'UPDATE dataset_fields SET is_promoted = TRUE WHERE dataset_id = 1 AND field_name = $1',
        field,
    )
    await database.execute(
        f"CREATE INDEX idx_samples_meta_1_{field} ON samples (((metadata->>'{field}')::float)) WHERE dataset_id = 1",
    )


async def untouched(database, field, before):
    """Nothing of the restore written: the values, the type, no version made beside the one saved."""
    assert await held(database, field) == before
    assert await field_type(database, field) == 'number'
    assert await database.fetchval('SELECT count(*) FROM dataset_versions WHERE dataset_id = 1') == 1


@pytest.mark.parametrize(
    'stray, count',
    [
        ('abc', 1),  # its index's cast refuses it: the check before the first write
        ('07', 1),  # the cast reads it, but the field would become text: the repair, which rolls the restore back
    ],
)
def test_a_restore_that_would_change_a_promoted_fields_type_is_refused_before_anything_is_written(
    registry_database,
    stray,
    count,
):
    async def scenario(database):
        await ingest([{'code': 1}, {'code': 2}], prefix='s')
        version_id = await saved_with(database, {'s-1.jpg': {'code': stray}})
        await promoted(database, 'code')
        before = await held(database, 'code')
        with pytest.raises(CodedHTTPException) as refused:
            await restore(version_id)
        assert refused.value.status_code == 409 and refused.value.code == 'restore_needs_index_removed'
        assert refused.value.body == {'field': 'code', 'count': count}
        assert 'idx_samples_meta_1_code' in refused.value.detail and 'index first' in refused.value.detail
        await untouched(database, 'code', before)

    registry_database(scenario)


def test_a_promoted_field_whose_restored_values_convert_keeps_its_index(registry_database):
    async def scenario(database):
        await ingest([{'size': 1}, {'size': 2}], prefix='s')
        version_id = await saved_with(database, {'s-1.jpg': {'size': '4'}})
        await promoted(database, 'size')
        answer = await restore(version_id)
        assert (await held(database, 'size'))['s-1.jpg'] == '4'
        assert answer['repaired'][0]['converted'] == 1
        assert await database.fetchval("SELECT count(*) FROM pg_indexes WHERE indexname = 'idx_samples_meta_1_size'")

    registry_database(scenario)
