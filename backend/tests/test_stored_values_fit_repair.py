"""The repair of rule 2.1 (repair_stored_values, made by migration 0046 and called by it for every dataset), on datasets
planted by SQL as the release before left them, asked for by what the surface shows afterwards: the field records,
the stored values (as text), the NOTICE lines and the answer. Each case of 2.1 a, the record that says unknown, the
two gaps, a promoted field, a mirror's dataset, a field that needs nothing, and every one run twice."""

import os

import asyncpg
import pytest

from backend.tests import test_field_registry_postgres

registry_database = test_field_registry_postgres.registry_database
ingest = test_field_registry_postgres.ingest
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)


async def plant(database, field, field_type, values, *, dataset_id=1, promoted=False, column='metadata'):
    """One sample per value (None: a sample without the key), and the field's record, as an older release stored
    them: nothing judged. Returns the samples' ids."""
    ids = []
    for index, value in enumerate(values):
        stored = {} if value is None else {field: value}
        ids.append(
            await database.fetchval(
                f"INSERT INTO samples (dataset_id, filepath, media_type, {column}) VALUES ($1, $2, 'image', $3) "
                'RETURNING id',
                dataset_id,
                f's3://planted/{dataset_id}/{field}/{index}.jpg',
                stored,
            ),
        )
    name = f'@local.{field}' if column == 'local_metadata' else field
    origin = 'local' if column == 'local_metadata' else 'metadata'
    await database.execute(
        'INSERT INTO dataset_fields (dataset_id, field_name, field_type, origin, is_promoted, display_type) '
        "VALUES ($1, $2, $3, $4, $5, 'enum')",
        dataset_id,
        name,
        field_type,
        origin,
        promoted,
    )
    await database.execute(
        "INSERT INTO dataset_field_stats (dataset_id, field_name, field_type) VALUES ($1, $2, 'string') "
        'ON CONFLICT DO NOTHING',
        dataset_id,
        name,
    )
    return ids


async def held(database, field, dataset_id=1, column='metadata'):
    """The field's stored values, as text, by sample id."""
    rows = await database.fetch(
        f'SELECT id, ({column} -> $2)::text AS value FROM samples WHERE dataset_id = $1 AND {column} ? $2 ORDER BY id',
        dataset_id,
        field,
    )
    return [row['value'] for row in rows]


async def record(database, field, dataset_id=1):
    return await database.fetchrow(
        'SELECT field_type, display_type, is_promoted FROM dataset_fields WHERE dataset_id = $1 AND field_name = $2',
        dataset_id,
        field,
    )


async def repair(database, dataset_id=1, *args):
    """The repair of one dataset as the migration runs it, and the NOTICE lines it said."""
    said = []

    def listen(_, message):
        said.append(message.message)

    async with database.pool.acquire() as connection:
        connection.add_log_listener(listen)
        try:
            placeholders = ''.join(f', ${index + 2}' for index in range(len(args)))
            answer = await connection.fetchval(f'SELECT repair_stored_values($1{placeholders})', dataset_id, *args)
        finally:
            connection.remove_log_listener(listen)
    return answer, said


async def requests(database, dataset_id=1):
    return await database.fetchval('SELECT stats_full_requests FROM datasets WHERE id = $1', dataset_id)


def test_texts_that_all_convert_are_converted_where_they_lie_and_the_type_stays(registry_database):
    async def scenario(database):
        await plant(database, 'n', 'number', [1, '4', '4.50', '-0.0', 2.5, None, '1000000000000000.0'])
        await plant(database, 'yes', 'boolean', [True, 'true', 'false'])
        before = await requests(database)
        answer, said = await repair(database)
        assert await held(database, 'n') == ['1', '4', '4.5', '0.0', '2.5', '1000000000000000.0']
        assert await held(database, 'yes') == ['true', 'true', 'false']
        assert (await record(database, 'n'))['field_type'] == 'number'
        assert (await record(database, 'n'))['display_type'] == 'enum', 'a field that keeps its type keeps the rest'
        assert answer['repaired'] == [
            {'field': 'n', 'type_before': 'number', 'type_after': 'number', 'converted': 4},
            {'field': 'yes', 'type_before': 'boolean', 'type_after': 'boolean', 'converted': 2},
        ]
        assert answer['left'] == [] and answer['rows'] == 6
        assert '0046: dataset 1 (training), field n: stays number; values converted: 4' in said
        assert '0046: dataset 1 (training), field yes: stays boolean; values converted: 2' in said
        assert await requests(database) == before + 1

    registry_database(scenario)


def test_texts_that_do_not_convert_among_numbers_make_a_text_field_and_no_value_is_touched(registry_database):
    async def scenario(database):
        await plant(database, 'license', 'number', [1, 2, '4', 'CC BY 2.0', 'N/A', ''])
        answer, said = await repair(database)
        assert await held(database, 'license') == ['1', '2', '"4"', '"CC BY 2.0"', '"N/A"', '""']
        changed = await record(database, 'license')
        assert (changed['field_type'], changed['display_type']) == ('string', None)
        assert await database.fetchval("SELECT count(*) FROM dataset_field_stats WHERE field_name = 'license'") == 0
        assert answer['repaired'] == [
            {'field': 'license', 'type_before': 'number', 'type_after': 'string', 'converted': 0},
        ]
        assert '0046: dataset 1 (training), field license: number becomes string, no value converted' in said

    registry_database(scenario)


def test_a_list_field_that_holds_only_text_becomes_a_text_field(registry_database):
    async def scenario(database):
        await plant(database, 'captions', 'list', ['a dog', 'two cats', None])
        answer, _ = await repair(database)
        assert (await record(database, 'captions'))['field_type'] == 'string'
        assert await held(database, 'captions') == ['"a dog"', '"two cats"']
        assert answer['repaired'][0]['type_after'] == 'string'

    registry_database(scenario)


def test_empty_text_among_dates_makes_a_text_field(registry_database):
    async def scenario(database):
        await plant(database, 'taken', 'datetime', ['2026-01-01', '2026-01-02T10:00:00Z', ''])
        await repair(database)
        assert (await record(database, 'taken'))['field_type'] == 'string'
        assert await held(database, 'taken') == ['"2026-01-01"', '"2026-01-02T10:00:00Z"', '""']

    registry_database(scenario)


def test_a_list_among_texts_and_a_text_among_lists_are_left_and_named(registry_database):
    async def scenario(database):
        await plant(database, 'note', 'string', ['a', 'b', ['x', 'y']])
        await plant(database, 'labels', 'list', [['a'], [], 'b'])
        answer, said = await repair(database)
        assert answer['repaired'] == [] and answer['rows'] == 0
        assert answer['left'] == [
            {'field': 'labels', 'type': 'list', 'kinds': ['list', 'string']},
            {'field': 'note', 'type': 'string', 'kinds': ['list', 'string']},
        ]
        assert (await record(database, 'note'))['field_type'] == 'string'
        assert (await record(database, 'labels'))['field_type'] == 'list'
        assert await held(database, 'note') == ['"a"', '"b"', '["x", "y"]']
        named = '0046: dataset 1 (training), field labels: left as list (no one type takes its values), holds'
        assert f'{named} list 2, string 1' in said

    registry_database(scenario)


def test_a_record_that_says_unknown_over_stored_values_is_typed_by_them_or_left(registry_database):
    """(review 7, review 9 E3) Typed by a's second case, or left by the third with its record still unknown, which the
    next write alone types, as register_fields does: no worse than the third case."""

    async def scenario(database):
        await plant(database, 'score', 'unknown', [1, 2.5, None])
        await plant(database, 'mixed', 'unknown', ['a', ['b']])
        answer, _ = await repair(database)
        assert (await record(database, 'score'))['field_type'] == 'number'
        assert (await record(database, 'mixed'))['field_type'] == 'unknown'
        assert answer['left'] == [{'field': 'mixed', 'type': 'unknown', 'kinds': ['list', 'string']}]
        await ingest([{'mixed': 4}], prefix='after')
        assert (await record(database, 'mixed'))['field_type'] == 'number'

    registry_database(scenario)


def test_a_reserved_key_in_a_samples_metadata_is_no_field_and_is_left_alone(registry_database):
    async def scenario(database):
        await database.execute(
            "INSERT INTO samples (dataset_id, filepath, media_type, metadata) VALUES "
            "(1, 'kept.jpg', 'image', '{\"created_at\": \"whenever\", \"tags\": [\"x\"]}')",
        )
        await database.execute(
            "INSERT INTO dataset_fields (dataset_id, field_name, field_type, origin) VALUES "
            "(1, 'created_at', 'number', 'metadata')",
        )
        answer, _ = await repair(database)
        assert answer == {'repaired': [], 'left': [], 'rows': 0}
        assert await database.fetchval("SELECT metadata::text FROM samples WHERE filepath = 'kept.jpg'") == (
            '{"tags": ["x"], "created_at": "whenever"}'
        )
        assert (await record(database, 'created_at'))['field_type'] == 'number'

    registry_database(scenario)


def test_the_two_gaps_take_the_writes_answer(registry_database):
    """An instant Python's datetime cannot hold is no datetime (parse_instant), and a number no float holds is no
    number a write takes (validate_metadata)."""

    async def scenario(database):
        await plant(database, 'taken', 'datetime', ['2026-01-01', '0001-01-01T00:00+01:00'])
        await database.execute(
            "INSERT INTO samples (dataset_id, filepath, media_type, metadata) VALUES "
            "(1, 'big.jpg', 'image', '{\"n\": 1e400}'), (1, 'small.jpg', 'image', '{\"n\": 4}')",
        )
        await database.execute(
            'INSERT INTO dataset_fields (dataset_id, field_name, field_type, origin) '
            "VALUES (1, 'n', 'number', 'metadata')",
        )
        answer, _ = await repair(database)
        assert (await record(database, 'taken'))['field_type'] == 'string'
        assert answer['left'] == [{'field': 'n', 'type': 'number', 'kinds': ['number']}]
        assert (await record(database, 'n'))['field_type'] == 'number'

    registry_database(scenario)


def test_a_promoted_field_that_changes_type_loses_its_index_first(registry_database):
    async def scenario(database):
        await plant(database, 'code', 'number', [1, '07'], promoted=True)
        await plant(database, 'size', 'number', [1, '4'], promoted=True)
        for field in ('code', 'size'):
            await database.execute(
                f"CREATE INDEX idx_samples_meta_1_{field} ON samples (((metadata->>'{field}')::float)) "
                'WHERE dataset_id = 1',
            )
        answer, said = await repair(database)
        indexes = await database.fetchval(
            'SELECT array_agg(indexname ORDER BY indexname) FROM pg_indexes '
            "WHERE indexname LIKE 'idx_samples_meta_1_%'",
        )
        assert indexes == ['idx_samples_meta_1_size'], 'a field that keeps its type keeps its index'
        code, size = await record(database, 'code'), await record(database, 'size')
        assert (code['field_type'], code['is_promoted']) == ('string', False)
        assert (size['field_type'], size['is_promoted']) == ('number', True)
        assert await held(database, 'size') == ['1', '4']
        assert (
            '0046: dataset 1 (training), field code: number becomes string, no value converted, its index removed'
            in said
        )
        assert [entry['field'] for entry in answer['repaired']] == ['code', 'size']

    registry_database(scenario)


def test_where_an_index_must_stay_a_type_change_of_a_promoted_field_refuses_the_whole_repair(registry_database):
    """Inside a restore (drop_indexes false): SQLSTATE FR046, the field, and how many values do not fit; nothing
    changed, a value that converts in another field neither."""

    async def scenario(database):
        await plant(database, 'aaa', 'number', [1, '4'])
        await plant(database, 'code', 'number', [1, 'x', 'y'], promoted=True)
        with pytest.raises(asyncpg.PostgresError) as refused:
            await repair(database, 1, True, False)
        assert (refused.value.sqlstate, refused.value.message, refused.value.detail) == ('FR046', 'code', '2')
        assert await held(database, 'aaa') == ['1', '"4"']
        assert (await record(database, 'code'))['field_type'] == 'number'

    registry_database(scenario)


def test_a_field_that_needs_nothing_is_not_touched_and_a_second_run_changes_nothing(registry_database):
    async def scenario(database):
        await plant(database, 'crop', 'string', ['corn', 4, True])
        await plant(database, 'n', 'number', [1, '4'])
        await plant(database, 'license', 'number', [1, 'CC'])
        await plant(database, 'note', 'string', ['a', ['b']])
        first, _ = await repair(database)
        assert [entry['field'] for entry in first['repaired']] == ['license', 'n']
        stored = {field: await held(database, field) for field in ('crop', 'n', 'license', 'note')}
        records = {field: tuple(await record(database, field)) for field in ('crop', 'n', 'license', 'note')}
        assert records['crop'] == ('string', 'enum', False), 'nothing to do: not even its display type is forgotten'
        before = await requests(database)
        second, said = await repair(database)
        assert second == {'repaired': [], 'left': first['left'], 'rows': 0}
        assert {field: await held(database, field) for field in stored} == stored
        assert {field: tuple(await record(database, field)) for field in records} == records
        assert await requests(database) == before, 'nothing changed: no refresh asked'
        assert [line for line in said if 'note' in line], 'a field left is named again'

    registry_database(scenario)


def test_quiet_says_nothing_and_a_dataset_being_deleted_is_passed_over(registry_database):
    async def scenario(database):
        await plant(database, 'n', 'number', [1, '4'])
        await plant(database, 'm', 'number', [1, '4'], dataset_id=2)
        await database.execute('UPDATE datasets SET deleting = TRUE WHERE id = 2')
        answer, said = await repair(database, 1, True)
        assert said == [] and answer['repaired'][0]['converted'] == 1
        assert await repair(database, 2) == ({'repaired': [], 'left': [], 'rows': 0}, [])
        assert await held(database, 'm', 2) == ['1', '"4"']

    registry_database(scenario)


def test_on_a_mirror_only_its_own_fields_are_repaired(registry_database):
    """The primary's fields on a mirror are the primary's, whose repair reaches it by the sync; its own (@local.)
    fields are repaired in local_metadata, under fridge.mirror_local."""

    async def scenario(database):
        await plant(database, 'n', 'number', [1, '4'], dataset_id=2)
        await plant(database, 'weeds', 'number', [3, '5', '6.0'], dataset_id=2, column='local_metadata')
        await database.execute('INSERT INTO mirrors (dataset_id, origin_dataset_id, feed_cursor) VALUES (2, 9, 0)')
        answer, said = await repair(database, 2)
        assert await held(database, 'n', 2) == ['1', '"4"']
        assert await held(database, 'weeds', 2, 'local_metadata') == ['3', '5', '6.0']
        assert answer['repaired'] == [
            {'field': '@local.weeds', 'type_before': 'number', 'type_after': 'number', 'converted': 2},
        ]
        assert '0046: dataset 2 (other), field @local.weeds: stays number; values converted: 2' in said
        assert await database.fetchval("SELECT current_setting('fridge.mirror_local', TRUE)") in (None, '')

    registry_database(scenario)
