"""Random filters that read other rows, each run as a bulk job with no other writer (contract g47, rules 1 and 3).

Written from the contract and from what the release before does, not from the change. A job by such a filter finds its
samples first, and asks each again in its unit for what the filter says of the sample's own row. That rests on one
property: every sample the filter selects also meets what is asked again. If it broke, samples would be left out
without a word. So here the job must change exactly what the filter found before it, for 150 filters made with a fixed
seed: the four tests of other rows at any depth and inside each other, the page's own pairs, and NOTs around all of
them, over images and objects whose ids are mixed, some without a value for a field, some objects without an image, and
some copies of one picture.

Each filter's job runs twice: writing a field that no filter reads, which shows the property alone, and writing fields
the filters do read, so that the job's own earlier units change what the filter would find later.
"""

import json
import os
import random
from typing import Any

import pytest

from backend.tests import test_bulk_decided_once_spec, test_duplicate_jobs
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_bulk_decided_once_spec import (
    COLLAPSE,
    HASH,
    NOBODY,
    Row,
    an_image,
    an_object,
    assign,
    matching,
    plant,
    to_the_end,
    upkeep,
)
from backend.tests.test_bulk_delete_by_rows_spec import both, setup

registry_database = registry_helpers.registry_database
spec = test_bulk_decided_once_spec.spec
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
SEED, FILTERS = 47, 150
IMAGES_PLANTED, OBJECTS_PLANTED = 16, 34
OTHER_ROWS = ('has_matching_object', 'parent_matches', 'collapse_duplicates', 'unlinked_object')
TEXTS = {'crop': ['corn', 'soy'], 'label': ['weed', 'plant'], 'source': ['a', 'b']}
NUMBERS = ['n', 'score']  # 0 to 4


# --- The rows ---


def some_values(pick: random.Random, *fields: str) -> dict[str, Any]:
    """A value for each of the fields, but for one in four, which the row does not have."""
    held = [field for field in fields if pick.random() < 0.75]
    return {field: pick.choice(TEXTS[field]) if field in TEXTS else pick.randrange(5) for field in held}


def the_rows(pick: random.Random) -> list[Row]:
    """Images and objects with their ids mixed. Of the objects, one in five has no image: it names nobody, another
    object, or nothing."""
    ids = list(range(1, IMAGES_PLANTED + OBJECTS_PLANTED + 1))
    pick.shuffle(ids)
    images, objects = ids[:IMAGES_PLANTED], ids[IMAGES_PLANTED:]

    def tags() -> list[str]:
        return [name for name in ('x', 'y') if pick.random() < 0.4]

    rows = [an_image(key, tags(), **some_values(pick, 'crop', 'n', 'source')) for key in images]
    for key in objects:
        values = some_values(pick, 'label', 'score', 'source', *(['crop'] if pick.random() < 0.2 else []))
        if pick.random() < 0.8:
            rows.append(an_object(key, pick.choice(images), tags(), **values))
        else:
            named = pick.choice([NOBODY, pick.choice(objects), None])
            rows.append(an_object(key, None, tags(), **values, **({'parent_id': named} if named else {})))
    return rows


# --- The filters ---


def own_test(pick: random.Random) -> dict[str, Any]:
    """A test of the row itself."""
    kind = pick.choice(['text', 'text', 'number', 'absence', 'tags', 'media_type', 'id'])
    if kind == 'text':
        field = pick.choice(list(TEXTS))
        if pick.random() < 0.7:
            return {'field': field, 'operator': pick.choice(['=', '!=']), 'value': pick.choice(TEXTS[field])}
        return {'field': field, 'operator': pick.choice(['in', 'not in']), 'value': [pick.choice(TEXTS[field])]}
    if kind == 'number':
        operator = pick.choice(['>', '<=', '=', '!='])
        return {'field': pick.choice(NUMBERS), 'operator': operator, 'value': pick.randrange(4)}
    if kind == 'absence':
        operator = pick.choice(['is_null', 'is_not_null', 'exists', 'not_exists'])
        return {'field': pick.choice([*TEXTS, *NUMBERS]), 'operator': operator}
    if kind == 'tags':
        if pick.random() < 0.3:
            return {'field': 'tags', 'operator': pick.choice(['is_null', 'is_not_null'])}
        return {'field': 'tags', 'operator': pick.choice(['in', 'not in']), 'value': [pick.choice(['x', 'y'])]}
    if kind == 'media_type':
        return {'field': 'media_type', 'operator': pick.choice(['=', '!=']), 'value': 'object'}
    ids = sorted(pick.sample(range(1, IMAGES_PLANTED + OBJECTS_PLANTED + 1), 20))
    return {'field': 'id', 'operator': pick.choice(['in', 'not in']), 'value': ids}


def across(operator: str, node: dict[str, Any]) -> dict[str, Any]:
    return {'field': '_crossgrain', 'operator': operator, 'value': node}


def pair(operator: str, node: dict[str, Any], *beside: dict[str, Any]) -> dict[str, Any]:
    """The page's wrapping of a filter: the row itself, or its objects (or its image)."""
    own = {'field': '_cgself', 'operator': 'cg_self', 'value': node}
    return both(own, across(operator, node), *beside, logic='OR')


def other_rows_test(pick: random.Random, depth: int) -> dict[str, Any]:
    """A test of other rows, or the page's pair, alone or under a NOT as the page writes an excluded region."""
    kind = pick.choice(['has', 'parent', 'has', 'parent', 'pair', 'pair', 'excluded pair', 'collapse', 'unlinked'])
    if kind == 'collapse':
        return COLLAPSE
    if kind == 'unlinked':
        kinds = pick.choice([['image_gone'], ['object'], ['image_gone', 'object'], ['no_parent_id'], []])
        return {'field': 'parent_id', 'operator': 'unlinked_object', 'value': kinds}
    if kind in ('has', 'parent'):
        return across('has_matching_object' if kind == 'has' else 'parent_matches', both(a_filter(pick, depth - 1)))
    wrapped = both(*(a_filter(pick, depth - 1) for _ in range(pick.choice([1, 2]))))
    operator = pick.choice(['has_matching_object', 'parent_matches'])
    if kind == 'excluded pair':
        return both(pair(operator, wrapped), logic='NOT')
    return pair(operator, wrapped, *([own_test(pick)] if pick.random() < 0.2 else []))


def a_filter(pick: random.Random, depth: int) -> dict[str, Any]:
    if depth <= 0:
        return own_test(pick)
    shape = pick.choice(['own', 'other', 'other', 'AND', 'AND', 'OR', 'OR', 'NOT', 'NOT'])
    if shape == 'own':
        return own_test(pick)
    if shape == 'other':
        return other_rows_test(pick, depth)
    count = pick.choice([1, 1, 2]) if shape == 'NOT' else pick.choice([2, 2, 3])
    return both(*(a_filter(pick, depth - 1) for _ in range(count)), logic=shape)


def reads_other_rows(node: Any) -> bool:
    """One of the four tests is in the filter, at any depth."""
    if not isinstance(node, dict):
        return False
    inside = [*(node.get('filters') or []), node.get('value')]
    return node.get('operator') in OTHER_ROWS or any(map(reads_other_rows, inside))


def the_filters(pick: random.Random) -> list[dict[str, Any]]:
    """So many different filters that each hold one of the four tests, up to four levels deep."""
    found: dict[str, dict[str, Any]] = {}
    while len(found) < FILTERS:
        node = both(a_filter(pick, pick.choice([2, 3, 4])))
        if reads_other_rows(node):
            found[json.dumps(node)] = node
    texts = list(found)
    for operator in (*OTHER_ROWS, 'cg_self', 'NOT'):
        holding = sum(f'"{operator}"' in text for text in texts)
        assert holding >= 15, f'only {holding} of the filters hold {operator}'
    return list(found.values())


# --- The jobs ---

WRITES = {
    'a field no filter reads': {},
    'fields the filters read': {'crop': 'soy', 'label': 'weed', 'source': 'a', 'n': 2, 'score': 2},
}


@pytest.mark.parametrize('writes', list(WRITES))
def test_1_and_3_each_job_changes_exactly_what_its_filter_found(spec, writes):
    """Units of 7 samples, over 50. After each job the rows are put back as they were."""
    pick = random.Random(SEED)
    rows, filters = the_rows(pick), the_filters(pick)

    async def scenario(database):
        await plant(database, rows)
        async with setup(database) as connection:
            copies = [(row.id, HASH, str(row.id % 9)) for row in rows if row.id % 5]
            await connection.executemany(
                'INSERT INTO sample_hashes (sample_id, field_name, hash_hex) VALUES ($1, $2, $3)',
                copies,
            )
        await test_duplicate_jobs.bootstrap(database, (HASH,))
        await upkeep(database)
        wrong, some_and_not_all = [], 0
        for number, node in enumerate(filters):
            matched = await matching(database, node)
            some_and_not_all += 0 < len(matched) < len(rows)
            await assign({**WRITES[writes], 'mark': number}, filters=node)
            job = await to_the_end(database)
            marked = await database.fetch("SELECT id FROM samples WHERE metadata -> 'mark' = to_jsonb($1::int)", number)
            changed = {row['id'] for row in marked}
            if changed != matched or job['result']['updated_count'] != len(matched):
                wrong.append(
                    f'filter {number}: {len(matched)} matched, left out {sorted(matched - changed)}, changed besides '
                    f'{sorted(changed - matched)}, counted {job["result"]["updated_count"]}: {json.dumps(node)}',
                )
            await database.execute(
                """UPDATE samples SET metadata = t.metadata FROM unnest($1::int[], $2::jsonb[]) t(id, metadata)
                    WHERE samples.id = t.id AND samples.metadata <> t.metadata""",
                [row.id for row in rows],
                [row.metadata for row in rows],
            )
        assert some_and_not_all >= FILTERS // 2, f'only {some_and_not_all} filters find some samples and not all'
        assert not wrong, f'{len(wrong)} of {FILTERS} filters:\n' + '\n'.join(wrong[:5])

    spec(scenario, 7)
