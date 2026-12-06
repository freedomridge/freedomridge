"""Rule 2.1's answers in SQL (migration 0046's functions, the same in backend/db/schema.sql) against the write's own in
Python (backend/field_registry.py: value_type, fits, converted, validate_metadata's range), on one corpus of stored
values, as backend/tests/test_datetime_instants_postgres.py proves the datetime rule. A stored value converted is
compared by its text as the database stores it, never by JSON equality ('4'::jsonb = '4.0'::jsonb is true, and the SDK
reads one as a whole number and the other as a float)."""

import json
import math
import os
import random
from decimal import Decimal
from typing import Any

import pytest

from backend.field_registry import (
    FIELD_TYPES,
    NOT_CONVERTED,
    RESERVED_METADATA_KEYS,
    SYSTEM_FIELDS,
    converted,
    fits,
    infer_fields,
    value_type,
)
from backend.tests import test_field_registry_postgres
from backend.tests.datetime_corpus import CASES, corpus

registry_database = test_field_registry_postgres.registry_database
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)

# The float's edge: validate_metadata takes a number that rounds to a finite float, so the first number refused is
# 2^1024 - 2^970 (the halfway point above the largest float, which rounds to even, past it), not the largest float.
EDGE = 2**1024 - 2**970
CHUNK = 20_000  # rows a statement, well inside the fixture's statement timeout


def finite(value):
    """validate_metadata's range for a number (math.isfinite, an int too large for a float included)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return True
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def write_kind(value):
    """The kind a write reads a stored value as (value_type), and a number no write takes for what it is."""
    if value is None:
        return None
    return value_type(value) if finite(value) else 'number_out_of_range'


def number_texts():
    """Texts into a number field: rule 1.2's own cases, the bands of the stored form, both sides of the float's edge,
    and a generated set across magnitudes and digit counts."""
    texts = ['4', '4.0', '4.50', '-0', '-0.0', '0', '0.0', '00', '-3.5', '-4', '10', '123456789012345678901234567890']
    texts += ['07', ' 4', '4 ', '+4', '4.', '.5', '-.5', '1e3', '1E3', '1.5e-05', 'NaN', 'nan', 'Infinity', '-Infinity']
    texts += ['', '-', '4\n', '\n4', '٤', '٤٢', '4,5', '1_000', '0x10', '4.5.6', '--4']
    # Whole floats: below 1e16 Python writes ".0", from 1e16 on an exponent, which the database writes out in full.
    texts += ['1000000000000000.0', '9999999999999998.0', '10000000000000000.0', '123456789012345680000.0']
    texts += ['0.12345678901234567890', '123.12345678901234567890', '-0.00001', '0.0001', '0.00009999999999999999']
    texts += ['1' * 400, '1.' + '1' * 400, '9' * 308, '9' * 309, '0.' + '0' * 400 + '1', '-0.' + '0' * 400 + '1']
    texts += ['0.' + '0' * 323 + '5', '0.' + '0' * 323 + '2', '0.' + '0' * 323 + '25', '0.' + '0' * 322 + '1']
    for edge in (EDGE, -EDGE):
        texts += [str(edge - 1), str(edge), str(edge + 1), f'{edge - 1}.0', f'{edge}.0', f'{edge - 1}.9999999']
        texts += [str(abs(edge) - 2**969) + ('.0' if edge > 0 else '')]
    rng = random.Random(20261202)
    for _ in range(12_000):
        whole = str(rng.randint(0, 10 ** rng.randint(0, 25)))
        fraction = ''.join(rng.choice('0123456789') for _ in range(rng.choice([0, 0, 1, 2, 5, 10, 17, 20, 25])))
        text = whole + ('.' + fraction if fraction else '')
        texts.append(('-' if rng.random() < 0.3 else '') + text)
    for exponent in range(-330, 312, 3):
        digits = ''.join(rng.choice('0123456789') for _ in range(rng.randint(1, 20)))
        texts.append(format(Decimal(f'{digits}e{exponent}'), 'f'))
        texts.append(format(Decimal(f'1e{exponent}'), 'f'))
    # (review 10, N3) Texts with a point across [1e17, 1e308], where PostgreSQL's shortest float output and Python's
    # repr part: the stored form is found exactly there too.
    large = random.Random(20261203)
    for _ in range(4_000):
        whole = str(int(10 ** large.uniform(17, 308)))
        texts.append(whole + '.' + ''.join(large.choice('0123456789') for _ in range(large.randint(1, 20))))
    return texts


def json_corpus():
    """Every stored value the proof reads, as JSON text: numbers of every size (1e400 and 1e-400 too, which a JSON
    document can hold and a float cannot), true and false, null, lists and objects, and texts: the number texts, the
    yes/no ones, and the datetime rule's corpus with its instants past Python's years."""
    values = ['0', '4', '4.0', '-0', '-0.0', '4.5', '1e400', '-1e400', '1e-400', '1.7976931348623157e308']
    values += [
        '1.7976931348623158e308',
        '1.7976931348623159e308',
        str(EDGE - 1),
        str(EDGE),
        '123456789012345678901234567890',
    ]
    values += ['true', 'false', 'null', '[]', '[1, "a"]', '[[1]]', '{}', '{"a": 1}', '{"a": [1e400]}']
    texts = number_texts() + ['true', 'false', 'True', 'TRUE', ' true', 'false ', 'yes', 'no', '1', '0', 't']
    texts += [text for text, _ in CASES] + corpus(size=6_000)
    texts += ['0001-01-01T00:00+01:00', '0001-01-01T00:00+15:59', '9999-12-31T23:59-00:01', '0001-01-01', '9999-12-31']
    return values + [json.dumps(text) for text in texts]


async def stored_texts(database, json_texts):
    """Each JSON text as the database stores it, as jsonb's text."""
    stored = []
    for start in range(0, len(json_texts), CHUNK):
        stored += await database.fetch(
            'SELECT v::jsonb::text AS v FROM unnest($1::text[]) WITH ORDINALITY AS t(v, n) ORDER BY n',
            json_texts[start : start + CHUNK],
        )
    return [row['v'] for row in stored]


def test_the_lists_of_keys_that_are_no_field_are_pythons(registry_database):
    async def scenario(database):
        assert await database.fetchval('SELECT stored_value_skipped_keys()') == sorted(
            SYSTEM_FIELDS | RESERVED_METADATA_KEYS,
        )

    registry_database(scenario)


def test_kind_fits_converts_and_the_stored_form_are_the_writes_on_the_corpus(registry_database):
    async def scenario(database):
        values = await stored_texts(database, json_corpus())
        decoded = [json.loads(value) for value in values]
        kinds = []
        for start in range(0, len(values), CHUNK):
            kinds += await database.fetch(
                'SELECT stored_value_kind(v::jsonb) AS kind FROM unnest($1::text[]) WITH ORDINALITY AS t(v, n) '
                'ORDER BY n',
                values[start : start + CHUNK],
            )
        kinds_differ = [
            (v, row['kind'], write_kind(d)) for v, d, row in zip(values, decoded, kinds) if row['kind'] != write_kind(d)
        ]
        assert not kinds_differ, kinds_differ[:20]

        pairs = [(value, field_type) for value in values for field_type in sorted(FIELD_TYPES)]
        answers = []
        for start in range(0, len(pairs), CHUNK):
            chunk = pairs[start : start + CHUNK]
            answers += await database.fetch(
                """SELECT stored_value_fits(t, v::jsonb) AS fits, stored_value_converts(t, v::jsonb) AS converts,
                          stored_value_converted(t, v::jsonb)::text AS stored
                   FROM unnest($1::text[], $2::text[]) WITH ORDINALITY AS c(v, t, n) ORDER BY n""",
                [value for value, _ in chunk],
                [field_type for _, field_type in chunk],
            )
        by_value = dict(zip(values, decoded))
        written = []  # (row, what the write stores, as JSON text)
        pairs_differ = []
        for (value, field_type), row in zip(pairs, answers):
            item = by_value[value]
            write_fits = fits(field_type, item) and finite(item)
            stored = NOT_CONVERTED if write_fits else converted(field_type, item)
            write_converts = stored is not NOT_CONVERTED
            if (row['fits'], row['converts'] and not row['fits']) != (write_fits, write_converts):
                pairs_differ.append((value, field_type, row['fits'], row['converts'], write_fits, write_converts))
            elif write_converts:
                written.append((value, field_type, row['stored'], json.dumps(stored)))
        assert not pairs_differ, pairs_differ[:20]
        assert len(written) > 10_000, 'the corpus holds texts that convert across its bands'
        expected = await stored_texts(database, [stored for *_, stored in written])
        stored_differ = [(v, t, sql, py) for (v, t, sql, _), py in zip(written, expected) if sql != py]
        assert not stored_differ, stored_differ[:20]

    registry_database(scenario)


def test_the_bands_are_stored_as_the_write_stores_them(registry_database):
    """The cases the contract names, each with the text the write stores for it."""
    cases = {
        '4': '4',
        '4.0': '4.0',
        '4.50': '4.5',
        '-0': '0',
        '-0.0': '0.0',
        '1000000000000000.0': '1000000000000000.0',
        '10000000000000000.0': '10000000000000000',
        '0.12345678901234567890': '0.12345678901234568',
        '0.00001': '0.00001',
        str(EDGE - 1): str(EDGE - 1),
    }

    async def scenario(database):
        rows = await database.fetch(
            "SELECT t, stored_value_converted('number', to_jsonb(t))::text AS stored "
            'FROM unnest($1::text[]) AS t ORDER BY t',
            list(cases),
        )
        assert {row['t']: row['stored'] for row in rows} == cases
        refused = [str(EDGE), f'{EDGE}.0', '1' * 400, '07', '1e3', '4\n', '٤', '+4', '4.', '.5', 'NaN', '']
        assert (
            await database.fetchval(
                'SELECT array_agg(t ORDER BY t) FROM unnest($1::text[]) AS t '
                "WHERE stored_value_converts('number', to_jsonb(t))",
                refused,
            )
            is None
        )
        for gap in ('0001-01-01T00:00+01:00', '9999-12-31T23:59-00:01'):
            assert await database.fetchval('SELECT stored_value_kind(to_jsonb($1::text))', gap) == 'string'
            assert await database.fetchval('SELECT metadata_instant_v1($1) IS NOT NULL', gap)
        assert await database.fetchval("SELECT stored_value_kind('1e400'::jsonb)") == 'number_out_of_range'

    registry_database(scenario)


def groups():
    """Fields' values as an older release could store them under no type: single values of one kind and of several,
    lists, objects, and mixes no one type takes."""
    rng = random.Random(1202)
    singles: list[Any] = [
        4,
        4.5,
        -1,
        True,
        False,
        'text',
        '4',
        '07',
        '',
        '2026-01-01',
        '2026-01-01T10:00:00Z',
        '0001-01-01T00:00+01:00',
    ]
    shapes: list[list[Any]] = [[[1, 2], [], ['a']], [{'a': 1}, {}]]
    made = []
    for _ in range(60):
        pools: list[list[Any]] = [singles, singles[:3], singles[3:5], singles[5:9], singles[9:11], *shapes]
        pool = rng.choice(pools)
        values = [rng.choice(pool) for _ in range(rng.randint(1, 6))]
        if rng.random() < 0.25:
            values.append(rng.choice([rng.choice(singles), rng.choice(shapes[0]), rng.choice(shapes[1])]))
        made.append(values)
    return made


def test_the_type_the_repair_gives_a_field_is_the_one_a_first_write_of_its_values_would_give(registry_database):
    """A record that says unknown over stored values: the repair gives it the type infer_fields gives those values (rule
    1.4), or leaves it where they mix a list or an object with another sort."""

    async def scenario(database):
        made = groups()
        names = [f'f{index:02d}' for index in range(len(made))]
        rows = max(len(values) for values in made)
        for row in range(rows):
            metadata = {name: values[row] for name, values in zip(names, made) if row < len(values)}
            await database.execute(
                "INSERT INTO samples (dataset_id, filepath, media_type, metadata) VALUES (1, $1, 'image', $2)",
                f'g{row}.jpg',
                metadata,
            )
        await database.execute(
            "INSERT INTO dataset_fields (dataset_id, field_name, field_type, origin) "
            "SELECT 1, name, 'unknown', 'metadata' FROM unnest($1::text[]) AS name",
            names,
        )
        answer = await database.fetchval('SELECT repair_stored_values(1, TRUE)')
        types = dict(await database.fetch('SELECT field_name, field_type FROM dataset_fields WHERE dataset_id = 1'))
        left = {entry['field'] for entry in answer['left']}
        for name, values in zip(names, made):
            shapes = {'list' if isinstance(v, list) else 'object' if isinstance(v, dict) else 'single' for v in values}
            if len(shapes) > 1:
                assert name in left and types[name] == 'unknown', (name, values)
            else:
                assert types[name] == infer_fields([{name: v} for v in values])[name], (name, values)

    registry_database(scenario)
