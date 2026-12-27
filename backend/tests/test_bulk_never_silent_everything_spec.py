"""A bulk delete is never a silent everything (contract g49): what a bulk request is refused for when it is asked.

Written from the contract and from what the release before does, not from the change. The rules, by their numbers there:

1. A selection anywhere in a bulk request's filter is checked and pinned as one at the top of the filter is, inside the
   filter an operator holds as its value too (`has_matching_object`, `parent_matches`, `cg_self`), negated or not and
   however its operator is written. Expired or never made, the request is refused with the 410 the top gets. Live, it is
   pinned with the job, so the job changes what the filter selects also when it runs after the selection's two hours.
   A `filters` that isn't a list, null included, is refused with 400 for every operation.
2. A delete of samples takes a complete filter: `{}`, or one whose every condition, at any depth, has the value its
   operator needs. Any other is refused with 400, in words that name the condition and say how to ask for all. Null is
   no value, the empty text is none for a range, `contains` and a selection, and is one for `=`, `!=` and in a list.
   An empty list is accepted where it selects nothing (`in []`) and refused where that is turned around (`not in []`,
   an odd number of NOTs). Near a point needs its distance, and a range a finite number: NaN and infinity are no value.
   A complete filter is accepted whatever it selects, every sample included.
3. The other bulk writes by a filter take a complete one too, by the same rule and in words of their own: a tag, a set
   and the deleting of a field's vectors (contract g51a; test_bulk_edit_never_everything_spec.py says the rest).

Every test asks through the endpoint's own function. Where a request that is to be refused is accepted, the test lets
the selections' time pass, runs the job in a runner's slot, and fails with what the job did. Time passes by the stored
time of the selections and the runner's own cleanup of them, never by waiting.
"""

import ast
import asyncio
import dataclasses
import json
import os
import re
from pathlib import Path
from typing import Any, NamedTuple

import httpx
import pytest
from fastapi import HTTPException

from backend import bulk_jobs, job_queue, job_service, main
from backend import database as database_module
from backend.routers import datasets
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_access_rule_spec import ADMIN, World
from backend.tests.test_bulk_delete_by_rows_spec import IMAGES, OBJECTS, WEED, both, insert
from backend.tests.test_job_runner import make_worker

registry_database = registry_helpers.registry_database
USER = registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
CEILING_SECONDS = 120  # a ceiling on a test, to fail clearly
NO_WAITS = dataclasses.replace(bulk_jobs.POLICY, retry_seconds=0.001)  # no test here is about the waits between tries
VECTORS = 'embeddings_model_a'
TOKEN = 'g49-selection'

# Four images and the objects on them (id: its image and its metadata). Every sample has a score, a note and a vector.
# One image's farm is the text a null was compared as, and one's is the empty text.
ON_IMAGES: dict[int, dict[str, Any]] = {
    1: {'crop': 'corn', 'score': 1, 'farm': 'north'},
    2: {'crop': 'corn', 'score': 2, 'farm': 'north'},
    3: {'crop': 'corn', 'score': 3, 'farm': 'None'},
    4: {'crop': 'soy', 'score': 4, 'farm': ''},
}
ON_OBJECTS: dict[int, tuple[int, dict[str, Any]]] = {
    11: (1, {'label': 'weed', 'score': 5}),
    12: (1, {'label': 'leaf', 'score': 6}),
    21: (2, {'label': 'leaf', 'score': 7}),
    31: (3, {'label': 'weed', 'score': 8}),
}
NOTE = {'note': 'TRUE OR TRUE'}
EVERY = {*ON_IMAGES, *ON_OBJECTS}


class Answer(NamedTuple):
    status: int
    said: Any


class Stored(NamedTuple):
    samples: dict[int, tuple]  # id: (tags, metadata)
    vectors: set[int]
    fields: set[str]


EXPIRED = Answer(410, 'This selection has expired (selections last 2 hours). Select the samples again.')


@pytest.fixture
def spec(registry_database):
    """spec(scenario) runs `scenario(database)` on the samples above, under a ceiling."""

    def run(scenario):
        async def bounded(database):
            await insert(
                database,
                {key: {**metadata, **NOTE} for key, metadata in ON_IMAGES.items()},
                {key: (image, {**metadata, **NOTE}) for key, (image, metadata) in ON_OBJECTS.items()},
            )
            await database.execute(
                'INSERT INTO embeddings (dataset_id, sample_id, field_name, vector) '
                "SELECT dataset_id, id, $1, '[1,2,3]'::vector FROM samples",
                VECTORS,
            )
            await asyncio.wait_for(scenario(database), CEILING_SECONDS)

        registry_database(bounded)

    return run


async def ask(operation: str, filters: Any = None, **more: Any) -> Answer:
    """The endpoint's answer to a bulk request on dataset 1. An error it has no answer for is the server's 500."""
    target = {'filters': filters, **more}
    try:
        if operation == 'delete':
            response = await datasets.bulk_delete_samples(1, datasets.BulkTargetRequest(**target), USER)
        elif operation == 'tag':
            request = datasets.BulkTagRequest(**target, add_tags=['done'])
            response = await datasets.bulk_tag_samples(1, request, USER)
        elif operation == 'set':
            response = await datasets.bulk_set_metadata(
                1,
                datasets.BulkSetRequest(**target, metadata={'seen': True}),
                USER,
            )
        else:
            assert operation == 'delete_embeddings'
            response = await datasets.bulk_delete_embeddings(1, VECTORS, datasets.BulkTargetRequest(**target), USER)
    except HTTPException as refusal:
        return Answer(refusal.status_code, refusal.detail)
    except Exception as error:
        return Answer(500, f'{type(error).__name__}: {error}')
    return Answer(response.status_code, json.loads(response.body))


async def select(database, members, token=TOKEN):
    """A selection of these samples, made just now."""
    await database.execute(
        'INSERT INTO region_selections (token, sample_id) SELECT $1, unnest($2::int[])',
        token,
        sorted(members),
    )


async def three_hours_pass(database, token=TOKEN):
    await database.execute(
        "UPDATE region_selections SET created_at = created_at - interval '3 hours' WHERE token = $1",
        token,
    )


async def run_to_the_end(database, kind, handler) -> dict[str, Any]:
    """The newest job of this kind run to its end in a runner's slot."""
    worker = await make_worker(database, {kind: handler(database.pool)}, policies={kind: NO_WAITS})
    for _ in range(200):
        newest = 'SELECT * FROM jobs WHERE kind = $1 ORDER BY created_at DESC, id LIMIT 1'
        job = dict(await database.fetchrow(newest, kind))
        if job['state'] not in ('queued', 'running'):
            return job
        await database.execute(
            "UPDATE jobs SET available_at = clock_timestamp() WHERE id = $1 AND state = 'queued'",
            job['id'],
        )
        await worker.run_once()
    pytest.fail(f'The {kind} job did not end in 200 slots')


async def clean_up_selections(database):
    """The runner's cleanup of the selections whose two hours are over."""
    await job_queue.enqueue_job(database.pool, job_service.SELECTION_CLEANUP, lane='maintenance')
    job = await run_to_the_end(database, job_service.SELECTION_CLEANUP, job_service.selection_cleanup)
    assert job['state'] == 'succeeded', job['error']


async def stored(database) -> Stored:
    rows = await database.fetch('SELECT id, tags, metadata FROM samples WHERE dataset_id = 1')
    vectors = await database.fetch('SELECT sample_id FROM embeddings WHERE dataset_id = 1')
    fields = await database.fetch('SELECT field_name FROM dataset_fields WHERE dataset_id = 1')
    return Stored(
        {row['id']: (row['tags'], row['metadata']) for row in rows},
        {row['sample_id'] for row in vectors},
        {row['field_name'] for row in fields},
    )


async def pins(database) -> set[tuple[str, str]]:
    return {(str(row['job_id']), row['token']) for row in await database.fetch('SELECT * FROM bulk_selection_pins')}


async def bulk_jobs_queued(database) -> int:
    return await database.fetchval('SELECT count(*) FROM jobs WHERE kind = $1', bulk_jobs.KIND)


def difference(before: Stored, after: Stored) -> str:
    gone = sorted(before.samples.keys() - after.samples.keys())
    changed = sorted(key for key, row in after.samples.items() if row != before.samples[key])
    without = sorted((before.vectors - after.vectors) - set(gone))
    return f'of samples {sorted(before.samples)}, deleted {gone}, changed {changed}, vectors alone deleted {without}'


async def refused(database, operation, filters, **more) -> Answer:
    """The answer to a request that is to be refused, and nothing left behind by it: no job, no pin, no change. One
    that is accepted fails the test with what its job then does."""
    before = await stored(database)
    answer = await ask(operation, filters, **more)
    if answer.status < 400:
        await clean_up_selections(database)
        job = await run_to_the_end(database, bulk_jobs.KIND, bulk_jobs.handler)
        did = difference(before, await stored(database))
        pytest.fail(
            f'the {operation} was accepted ({answer.status}); its job is {job["state"]} with {job["result"]}: {did}',
        )
    assert await bulk_jobs_queued(database) == 0, 'a refused request left a job'
    assert await pins(database) == set(), 'a refused request left a pin'
    assert await stored(database) == before, 'a refused request changed something'
    return answer


# --- Rule 1: a selection anywhere in the filter ---


def selection(token: Any = TOKEN, operator='in_selection') -> dict[str, Any]:
    return {'field': 'id', 'operator': operator, 'value': token}


def across(operator: str, value: Any) -> dict[str, Any]:
    """An operator that reads its value, a filter, on the samples linked to a sample (or, `cg_self`, on itself)."""
    return {'field': 'id', 'operator': operator, 'value': value}


def negated(*filters: Any) -> dict[str, Any]:
    return both(*filters, logic='NOT')


class Case(NamedTuple):
    filters: dict[str, Any]
    members: set[int]  # the selection's
    selected: set[int]  # the samples the filter selects while the selection is there


INSIDE = {
    'has_matching_object': Case(across('has_matching_object', selection()), {11}, {1}),
    'NOT has_matching_object': Case(
        negated(across('has_matching_object', both(selection()))),
        {11},
        EVERY - {1},
    ),
    'parent_matches': Case(across('parent_matches', both(selection())), {1}, {11, 12}),
    'NOT parent_matches': Case(both(OBJECTS, negated(across('parent_matches', selection()))), {1}, {21, 31}),
}
DEEPER = {
    # As the page sends its objects' grid: the filter read on the object or on its image.
    "the page's grid": Case(
        both(OBJECTS, both(across('cg_self', selection()), across('parent_matches', selection()), logic='OR')),
        {2, 11},
        {11, 21},
    ),
    'an operator in an operator': Case(
        across(
            'has_matching_object',
            both(WEED, across('parent_matches', both(selection()))),
        ),
        {1, 2, 3},
        {1, 3},
    ),
}
SPELLED = {
    'IN_SELECTION at the top': Case(selection(operator='IN_SELECTION'), {2, 31}, {2, 31}),
    'NOT In_Selection at the top': Case(negated(selection(operator='In_Selection')), {1, 2}, EVERY - {1, 2}),
    'In_Selection in has_matching_object': Case(
        across('has_matching_object', selection(operator='In_Selection')),
        {11},
        {1},
    ),
    'IN_SELECTION in NOT PARENT_MATCHES': Case(
        both(OBJECTS, negated(across('PARENT_MATCHES', both(selection(operator='IN_SELECTION'))))),
        {1},
        {21, 31},
    ),
}
CASES = {**INSIDE, **DEEPER, **SPELLED}
ASKED = [
    *[(operation, where) for operation in ('delete', 'tag') for where in INSIDE],
    *[('delete', where) for where in (*DEEPER, *SPELLED)],
    ('set', 'parent_matches'),
    ('delete_embeddings', 'NOT has_matching_object'),
]


def taken(operation: str, before: Stored, after: Stored) -> set[int]:
    """The samples a job deleted, tagged, set or took the vector of."""
    if operation == 'delete':
        return before.samples.keys() - after.samples.keys()
    if operation == 'delete_embeddings':
        return before.vectors - after.vectors
    return {key for key, (tags, metadata) in after.samples.items() if 'done' in (tags or []) or 'seen' in metadata}


def takes(operation: str, selected: set[int]) -> set[int]:
    """What it is to take: a deleted image takes its objects with it."""
    objects = {key for key, (image, _) in ON_OBJECTS.items() if image in selected}
    return selected | objects if operation == 'delete' else selected


@pytest.mark.parametrize('token', ['expired', 'never made'])
@pytest.mark.parametrize(('operation', 'where'), ASKED)
def test_1_a_dead_selection_anywhere_in_the_filter_is_refused_as_at_the_top(spec, operation, where, token):
    """An expired selection whose rows are still there (its two hours are over, the cleanup has not run), and a token
    no selection ever had: the answer the same token gets at the top of the filter."""

    async def scenario(database):
        case = CASES[where]
        if token == 'expired':
            await select(database, case.members)
            await three_hours_pass(database)
        assert await refused(database, operation, selection()) == EXPIRED
        assert await refused(database, operation, case.filters) == EXPIRED

    spec(scenario)


@pytest.mark.parametrize(('operation', 'where'), ASKED)
def test_1_a_live_selection_anywhere_in_the_filter_lasts_until_the_job_is_done(spec, operation, where):
    """The job runs after the selection's two hours and the runner's cleanup: it changes exactly the samples the filter
    selected when it was asked for. The pin goes with the job's end."""

    async def scenario(database):
        case = CASES[where]
        await select(database, case.members)
        before = await stored(database)
        answer = await ask(operation, case.filters)
        assert answer.status == 202, answer
        pinned = await pins(database)
        await three_hours_pass(database)
        await clean_up_selections(database)
        kept = await database.fetchval('SELECT count(*) FROM region_selections')
        job = await run_to_the_end(database, bulk_jobs.KIND, bulk_jobs.handler)
        after = await stored(database)
        expected = takes(operation, case.selected)
        assert (job['state'], taken(operation, before, after)) == ('succeeded', expected), (
            f'pinned with the job: {pinned or "nothing"}; {kept} of its {len(case.members)} rows left when the '
            f'job ran; {job["result"]}: {difference(before, after)}'
        )
        others = before.samples.keys() - (expected if operation != 'delete_embeddings' else set())
        assert {key: after.samples[key] for key in others} == {key: before.samples[key] for key in others}
        assert pinned == {(answer.said['job_id'], TOKEN)}
        assert await pins(database) == set()

    spec(scenario)


def test_1_every_selection_of_a_filter_is_pinned(spec):
    """One at the top and one inside an operator: both outlast their two hours. Images 1, 2 and 3 are selected, and an
    object of 1 and of 3."""

    async def scenario(database):
        await select(database, {1, 2, 3}, 'g49-images')
        await select(database, {11, 31}, 'g49-objects')
        before = await stored(database)
        filters = both(selection('g49-images'), negated(across('has_matching_object', selection('g49-objects'))))
        answer = await ask('delete', filters)
        assert answer.status == 202, answer
        pinned = {token for _, token in await pins(database)}
        await three_hours_pass(database, 'g49-images')
        await three_hours_pass(database, 'g49-objects')
        await clean_up_selections(database)
        job = await run_to_the_end(database, bulk_jobs.KIND, bulk_jobs.handler)
        after = await stored(database)
        assert (job['state'], taken('delete', before, after)) == ('succeeded', {2, 21}), (
            f'pinned with the job: {pinned}; {job["result"]}: {difference(before, after)}'
        )
        assert pinned == {'g49-images', 'g49-objects'}

    spec(scenario)


def test_1_a_dead_selection_inside_beside_a_live_one_leaves_no_pin_of_either(spec):
    async def scenario(database):
        await select(database, {1, 2, 3}, 'g49-live')
        await select(database, {11, 31})
        await three_hours_pass(database)
        filters = both(selection('g49-live'), negated(across('has_matching_object', selection())))
        assert await refused(database, 'delete', filters) == EXPIRED

    spec(scenario)


CORN = {'field': 'crop', 'operator': '=', 'value': 'corn'}
MALFORMED: dict[str, dict[str, Any]] = {
    'null': {'logic': 'AND', 'filters': None},
    'null beside a condition': both(CORN, {'logic': 'AND', 'filters': None}),
    'null on a condition': {**CORN, 'filters': None},
    "null in an operator's value": across('has_matching_object', {'filters': None}),
    'an object': {'logic': 'AND', 'filters': {}},
    'a text': {'logic': 'OR', 'filters': ''},
}


@pytest.mark.parametrize(
    ('operation', 'form'),
    [
        *[(operation, form) for operation in ('delete', 'tag') for form in MALFORMED],
        ('set', 'null on a condition'),
        ('delete_embeddings', 'null'),
    ],
)
def test_1_a_filters_that_is_no_list_is_refused_for_every_operation(spec, operation, form):
    """A node that carries `filters` is a group, whatever else it carries, and one that is empty is every sample: so
    null is not read as none."""

    async def scenario(database):
        answer = await refused(database, operation, MALFORMED[form])
        assert answer.status == 400, answer

    spec(scenario)


# --- Rule 2: a delete's filter is complete ---


def leaf(field: str, operator: str, value: Any) -> dict[str, Any]:
    return {'field': field, 'operator': operator, 'value': value}


def score(operator: str, value: Any) -> dict[str, Any]:
    return leaf('score', operator, value)


NOTHING: dict[str, Any] = {}
NO_IDS = leaf('id', 'in', [])
UNFINISHED = score('<', None)  # what a script sends whose threshold came out empty


class Incomplete(NamedTuple):
    request: dict[str, Any]
    condition: tuple[str, str] | None = None  # the field and the operator the refusal names; a group has neither
    says_exists: bool = False  # it points to `exists`, the test for a value that is missing


def by(filters: dict[str, Any], *condition: str, **more: Any) -> Incomplete:
    return Incomplete({'filters': filters, **more}, (condition[0], condition[1]) if condition else None)


def null_in(node: dict[str, Any]) -> Incomplete:
    return Incomplete({'filters': node}, (node['field'], node['operator']), says_exists=True)


INCOMPLETE: dict[str, Incomplete] = {
    # A condition without a value: alone, and wherever it stands.
    'less than null': by(UNFINISHED, 'score', '<'),
    'at least the empty text': by(score('>=', ''), 'score', '>='),
    'more than blanks': by(score('>', '  '), 'score', '>'),
    'one in an OR': by(both(UNFINISHED, CORN, logic='OR'), 'score', '<'),
    'one beside a condition': by(both(CORN, UNFINISHED), 'score', '<'),
    'one beside the kind': by(both(IMAGES, UNFINISHED), 'score', '<'),
    "one in the page's images": by(
        both(IMAGES, both(across('cg_self', UNFINISHED), across('has_matching_object', UNFINISHED), logic='OR')),
        'score',
        '<',
    ),
    'one inside an operator': by(across('has_matching_object', both(WEED, UNFINISHED)), 'score', '<'),
    'one inside an element match': by(
        leaf('detections', 'match_elements', leaf('confidence', '>', None)),
        'confidence',
        '>',
    ),
    'NOT one': by(negated(UNFINISHED), 'score', '<'),
    'equal to null': null_in(leaf('farm', '=', None)),
    'unequal to null': null_in(leaf('farm', '!=', None)),
    'id unequal to null': null_in(leaf('id', '!=', None)),
    'filepath unequal to null': null_in(leaf('filepath', '!=', None)),
    'in a list with a null': null_in(leaf('farm', 'in', ['north', None])),
    'contains the empty text': by(leaf('filepath', 'contains', ''), 'filepath', 'contains'),
    'CONTAINS null': by(leaf('filepath', 'CONTAINS', None), 'filepath', 'CONTAINS'),
    # A selection without a token, a sub-filter or a group that is empty.
    'in a selection of null': by(selection(None), 'id', 'in_selection'),
    'NOT in a selection of null': by(negated(selection(None)), 'id', 'in_selection'),
    'NOT in a selection of the empty text': by(negated(selection('')), 'id', 'in_selection'),
    'the images and NOT in a selection of null': by(both(IMAGES, negated(selection(None))), 'id', 'in_selection'),
    'NOT has_matching_object in a selection of null': by(
        negated(across('has_matching_object', selection(None))),
        'id',
        'in_selection',
    ),
    'has_matching_object of null': by(across('has_matching_object', None), 'id', 'has_matching_object'),
    'NOT has_matching_object of nothing': by(
        negated(across('has_matching_object', NOTHING)),
        'id',
        'has_matching_object',
    ),
    'NOT parent_matches of an empty group': by(negated(across('parent_matches', both()))),
    'an empty group': by(both()),
    'an empty NOT': by(negated()),
    'an empty group deep down': by(both(CORN, both(CORN, both(logic='OR')))),
    # An empty list that is turned around.
    'not in no list': by(score('not in', []), 'score', 'not in'),
    'id Not In no ids': by(leaf('id', 'Not In', []), 'id', 'Not In'),
    'NOT in no list': by(negated(score('in', [])), 'score', 'in'),
    'NOT id in no ids': by(negated(NO_IDS), 'id', 'in'),
    'not, in lower case, id in no ids': by(both(NO_IDS, logic='not'), 'id', 'in'),
    'NOT a condition and id in no ids': by(negated(both(CORN, NO_IDS)), 'id', 'in'),
    'NOT NOT NOT id in no ids': by(negated(negated(negated(NO_IDS))), 'id', 'in'),
    'NOT has_matching_object in no list': by(
        negated(across('has_matching_object', leaf('label', 'in', []))),
        'label',
        'in',
    ),
    'parent_matches NOT in no list': by(across('parent_matches', negated(leaf('crop', 'in', []))), 'crop', 'in'),
    # A value of the wrong shape, which the compiler reads as true or as false of every sample.
    'a polygon of two points': by(leaf('location', 'geo_polygon', [[0, 0], [5, 5]]), 'location', 'geo_polygon'),
    'outside no polygon': by(leaf('location', 'geo_polygon_exclude', []), 'location', 'geo_polygon_exclude'),
    'near no point': by(leaf('location', 'geo_near', {'point': None, 'max_distance': 100}), 'location', 'geo_near'),
    'NOT in a lasso of two points': by(
        negated(leaf(VECTORS, 'embedding_polygon', [[0, 0], [5, 5]])),
        VECTORS,
        'embedding_polygon',
    ),
    'a concept without an id': by(
        leaf('_concept', 'concept_select', {'op': '>', 'threshold': 0.5}),
        '_concept',
        'concept_select',
    ),
    # Together with a list of ids, a selection or excluded ids.
    'a list of ids and one': by(UNFINISHED, 'score', '<', sample_ids=[4]),
    'a list of ids and an empty group': by(both(), sample_ids=[4]),
    'a selection and one': by(UNFINISHED, 'score', '<', selection_token=TOKEN),
    'all but some ids and one': by(UNFINISHED, 'score', '<', excluded_ids=[4]),
}


@pytest.mark.parametrize('form', INCOMPLETE)
def test_2_a_delete_by_an_incomplete_filter_is_refused(spec, form):
    """400, in words that name the condition and say how to ask for all, not those of deleting a field's vectors."""

    async def scenario(database):
        incomplete = INCOMPLETE[form]
        await select(database, {4, 11})
        answer = await refused(database, 'delete', **incomplete.request)
        assert answer.status == 400, answer
        said = str(answer.said)
        assert '{}' in said and 'delete_embedding_field' not in said, answer
        for name in incomplete.condition or ():
            bounds = (r'(?<!\w)', r'(?!\w)') if name[0].isalpha() else ('', '')  # `id` and `in` are parts of words
            assert re.search(bounds[0] + re.escape(name) + bounds[1], said, re.IGNORECASE), (name, answer)
        assert 'exists' in said or not incomplete.says_exists, answer

    spec(scenario)


ACCEPTED: dict[str, tuple[dict[str, Any], set[int]]] = {
    'filters {}': ({'filters': {}}, EVERY),
    'an ordinary filter': ({'filters': CORN}, {1, 2, 3}),
    'an ordinary range': ({'filters': both(score('>', 6))}, {21, 31}),
    # True of every sample by its data.
    'a range every score is in': ({'filters': score('>=', 0)}, EVERY),
    'a NOT of a score none has': ({'filters': negated(score('=', 99))}, EVERY),
    'a NOT of a label no object has': (
        {'filters': negated(across('has_matching_object', leaf('label', '=', 'rust')))},
        EVERY,
    ),
    'a text that says TRUE': ({'filters': leaf('note', '=', NOTE['note'])}, EVERY),
    # The empty text is a value here.
    'equal to the empty text': ({'filters': leaf('farm', '=', '')}, {4}),
    'unequal to the empty text': ({'filters': leaf('farm', '!=', '')}, {1, 2, 3}),
    'in a list of the empty text': ({'filters': leaf('farm', 'in', [''])}, {4}),
    'not in a list of the empty text': ({'filters': leaf('farm', 'not in', [''])}, {1, 2, 3}),
    # An empty list that selects nothing: a script with nothing to delete tonight.
    'id in no ids': ({'filters': NO_IDS}, set()),
    'a view of no ids': ({'sample_ids': [], 'filters': NO_IDS}, set()),
    'in no list': ({'filters': score('in', [])}, set()),
    'a condition and id in no ids': ({'filters': both(IMAGES, NO_IDS)}, set()),
    'a condition or id in no ids': ({'filters': both(CORN, NO_IDS, logic='OR')}, {1, 2, 3}),
    'has_matching_object in no list': ({'filters': across('has_matching_object', leaf('label', 'in', []))}, set()),
    'NOT NOT id in no ids': ({'filters': negated(negated(NO_IDS))}, set()),
    # An even number of NOTs through an operator: every sample but the images with a labelled object.
    'NOT has_matching_object NOT in no list': (
        {'filters': negated(across('has_matching_object', negated(leaf('label', 'in', []))))},
        {4, *ON_OBJECTS},
    ),
    'a test that takes no value': ({'filters': {'field': 'crop', 'operator': 'not_exists'}}, {*ON_OBJECTS}),
    # A list of ids and a selection, alone and with a complete filter.
    'a list of ids': ({'sample_ids': [2, 31]}, {2, 31}),
    'a list of every id': ({'sample_ids': sorted(EVERY)}, EVERY),
    'a filter of every id': ({'filters': leaf('id', 'in', sorted(EVERY))}, EVERY),
    'a list of ids and filters {}': ({'sample_ids': [2], 'filters': {}}, {2}),
    'a list of ids and a filter': ({'sample_ids': [1, 4], 'filters': CORN}, {1}),
    'a selection': ({'selection_token': TOKEN}, {4, 11}),
    'a selection and a filter': ({'selection_token': TOKEN, 'filters': score('>', 4)}, {11}),
    'all but some ids': ({'excluded_ids': [4], 'filters': {}}, EVERY - {4}),
}


@pytest.mark.parametrize('form', ACCEPTED)
def test_2_a_delete_by_a_complete_filter_is_accepted_and_takes_what_it_selects(spec, form):
    async def scenario(database):
        await select(database, {4, 11})
        before = await stored(database)
        request, selected = ACCEPTED[form]
        answer = await ask('delete', **request)
        assert answer.status == 202, answer
        job = await run_to_the_end(database, bulk_jobs.KIND, bulk_jobs.handler)
        after = await stored(database)
        assert (job['state'], taken('delete', before, after)) == ('succeeded', takes('delete', selected)), (
            f'{job["result"]}: {difference(before, after)}'
        )

    spec(scenario)


def test_2_the_unlinked_objects_own_delete_is_as_it_was(spec):
    """An object whose image is gone goes; one that names no image, the images and the linked objects stay."""

    async def scenario(database):
        await insert(database, {}, {41: (None, {'parent_id': 999_999}), 42: (None, {})})
        before = await stored(database)
        response = await datasets.delete_unlinked_objects(1, datasets.UnlinkedObjectsDelete(), USER)
        assert (response.status_code, json.loads(response.body)['expected']) == (202, 1)
        job = await run_to_the_end(database, bulk_jobs.KIND, bulk_jobs.handler)
        assert (job['state'], taken('delete', before, await stored(database))) == ('succeeded', {41})

    spec(scenario)


@pytest.mark.parametrize('node', [leaf('parent_id', 'unlinked_object', None), {'operator': 'unlinked_object'}])
def test_2_a_delete_of_the_unlinked_objects_of_every_kind_takes_them_and_nothing_else(spec, node):
    """`unlinked_object` without a value means every kind: a complete condition. One object's image is gone, one names
    no image."""

    async def scenario(database):
        await insert(database, {}, {41: (None, {'parent_id': 999_999}), 42: (None, {})})
        before = await stored(database)
        answer = await ask('delete', {'field': 'parent_id', **node})
        assert answer.status == 202, answer
        job = await run_to_the_end(database, bulk_jobs.KIND, bulk_jobs.handler)
        assert (job['state'], taken('delete', before, await stored(database))) == ('succeeded', {41, 42})

    spec(scenario)


# --- Rule 2, for every operator the compiler knows ---

SQUARE = [[0, 0], [5, 0], [5, 5], [0, 5]]
CUT = {'matrix': [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1], 'polygon': SQUARE}
CONCEPT, REGION, LAYOUT_3D = 49, 'XA-NM', '00000000-0000-0000-0000-000000000049'

# Every operator of the filter compiler with complete conditions of it, 0 and false among their values.
COMPLETE: dict[str, list[dict[str, Any]]] = {
    '=': [score('=', 0), leaf('checked', '=', False), {'field': 'score', 'value': 3}],
    '==': [leaf('detections.label', '==', 'car')],
    '!=': [score('!=', 0), leaf('id', '!=', 1)],
    '<>': [leaf('detections.label', '<>', 'car')],
    'in': [score('in', [0]), leaf('id', 'in', [1, 2]), leaf('tags', 'in', ['done'])],
    'not in': [score('not in', [0]), leaf('id', 'not in', [1, 2])],
    'not_in': [leaf('detections.label', 'not_in', ['car'])],
    'nin': [leaf('detections.label', 'nin', ['car'])],
    '<': [score('<', 0), leaf('created_at', '<', '2026-01-01')],
    '<=': [score('<=', '0')],
    '>': [score('>', 0)],
    '>=': [score('>=', 0), leaf('captured', '>=', '2026-01-01T00:00:00Z')],
    'contains': [leaf('filepath', 'contains', '0'), leaf('tags', 'contains', 'done')],
    'match_elements': [leaf('detections', 'match_elements', leaf('confidence', '>', 0))],
    'elem_match': [leaf('detections', 'elem_match', both(leaf('label', '=', 'car'), leaf('box', 'exists', None)))],
    'geo_polygon': [leaf('location', 'geo_polygon', SQUARE)],
    'geo_polygon_exclude': [leaf('location', 'geo_polygon_exclude', SQUARE)],
    'geo_near': [leaf('location', 'geo_near', {'point': [0, 0], 'max_distance': 0})],
    'geo_region': [leaf('location', 'geo_region', REGION)],
    'geo_region_exclude': [leaf('location', 'geo_region_exclude', REGION)],
    'in_selection': [selection()],
    'embedding_polygon': [leaf(VECTORS, 'embedding_polygon', SQUARE)],
    'embedding_polygon_exclude': [leaf(VECTORS, 'embedding_polygon_exclude', SQUARE)],
    'embedding_region_3d': [leaf(VECTORS, 'embedding_region_3d', [CUT])],
    'collapse_duplicates': [leaf('_dup', 'collapse_duplicates', '_all')],
    'concept_select': [leaf('_concept', 'concept_select', {'concept_id': CONCEPT, 'op': '>', 'threshold': 0})],
    'concept_exclude': [leaf('_concept', 'concept_exclude', {'concept_id': CONCEPT, 'op': '<', 'threshold': 1})],
    'concept_present': [leaf('_cpresent', 'concept_present', {'concept_id': CONCEPT})],
    'cg_self': [across('cg_self', CORN)],
    'has_matching_object': [across('has_matching_object', both(WEED))],
    'parent_matches': [across('parent_matches', CORN)],
    'unlinked_object': [leaf('parent_id', 'unlinked_object', ['image_gone'])],
}
# Those that take no value, or need none (`unlinked_object`: every kind): sent with null, as the SDK does, and with no
# value at all.
TAKE_NO_VALUE = {
    **dict.fromkeys(('exists', 'not_exists', 'is_null', 'is_not_null'), 'score'),
    **dict.fromkeys(('is_empty', 'is_not_empty'), 'detections'),
    'unlinked_object': 'parent_id',
}
INTERNAL = {'assistant_unreadable'}  # what a test the assistant may not read becomes: no request holds it
# What is no value for an operator that needs one, besides null and no value at all. `in []` is the tests' above.
NO_VALUES: dict[str, list[Any]] = {
    **dict.fromkeys(('<', '<=', '>', '>=', 'contains', 'in_selection'), ['']),
    'in': [[None], ['car', None]],
    **dict.fromkeys(('not in', 'not_in', 'nin'), [[], [None], ['car', None]]),
    **dict.fromkeys(('geo_polygon', 'geo_polygon_exclude'), [[], [[0, 0], [5, 5]], [[0, 0], [5, 5], [0, 0]]]),
    **dict.fromkeys(('embedding_polygon', 'embedding_polygon_exclude'), [[], [[0, 0], [5, 5]]]),
    'embedding_region_3d': [[]],
    **dict.fromkeys(('match_elements', 'elem_match', 'cg_self', 'has_matching_object', 'parent_matches'), [{}, both()]),
    **dict.fromkeys(('concept_select', 'concept_exclude', 'concept_present'), [{}, {'concept_id': None}]),
    'geo_near': [{}, {'point': None}],
}


def known_operators() -> set[str]:
    """Every operator the filter compiler takes, found by asking it: it is given each short text the server's code holds
    as the operator of a test on each sort of field, and says of one it doesn't know that it is unknown. So an operator
    added to it is found here, wherever it is written."""

    def known(field: str, operator: str) -> bool:
        try:
            datasets.parse_filter_node(leaf(field, operator, 1), [], 1, None, None, 1, array_columns={'tags'})
        except HTTPException as refusal:
            return not str(refusal.detail).startswith('Unknown filter operator')
        except Exception:
            return True  # an operator it knows, and a value it doesn't
        return True

    assert not known('score', 'g49_no_such_operator')
    root = Path(datasets.__file__).parents[1]
    texts = {
        node.value.lower()
        for path in root.rglob('*.py')
        if 'tests' not in path.relative_to(root).parts
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.strip()
        and len(node.value) < 40
    }
    fields = ('score', 'id', 'tags', 'location', 'detections.label')
    return {text for text in texts if any(known(field, text) for field in fields)}


def test_2_every_operator_of_the_compiler_is_in_the_lists_here():
    """An operator missing here is new: say above what a complete condition of it is, and what is no value for it."""
    assert known_operators() == {*COMPLETE, *TAKE_NO_VALUE, *INTERNAL}
    assert NO_VALUES.keys() < COMPLETE.keys()


async def everything_a_condition_names(database):
    """The selection, the region, the concept and the 3D layout the conditions above name."""
    await select(database, {1})
    await database.execute(
        "INSERT INTO region_sets (name, version, sha256, verified, loaded_from) VALUES ('g49', '1', '0', TRUE, 'file')",
    )
    await database.execute(
        """INSERT INTO regions (set_name, kind, key, name, country_key, country_name, west, south, east, north, geom)
           VALUES ('g49', 'state', $1, 'Northmarch', 'XA', 'Aldoria', 0, 0, 5, 5,
                   ST_Multi(ST_MakeEnvelope(0, 0, 5, 5, 4326)))""",
        REGION,
    )
    await database.execute(
        """INSERT INTO embedding_concepts (id, dataset_id, name, embedding_field, kind, weight)
           VALUES ($1, 1, 'weedy', $2, 'text', '[1,0,0]')""",
        CONCEPT,
        VECTORS,
    )
    await database.execute(
        'INSERT INTO embedding_layouts (dataset_id, field_name, layout3_id) VALUES (1, $1, $2::text::uuid)',
        VECTORS,
        LAYOUT_3D,
    )


def on_this_layout(node: dict[str, Any]) -> dict[str, Any]:
    return {**node, 'layout3_id': LAYOUT_3D} if node.get('operator') == 'embedding_region_3d' else node


def test_2_a_complete_condition_of_every_operator_is_accepted(spec):
    """By itself, under a NOT, and read on the linked samples. Nothing is said here of what it deletes."""

    async def scenario(database):
        await everything_a_condition_names(database)
        nodes = [on_this_layout(node) for conditions in COMPLETE.values() for node in conditions]
        for operator, field in TAKE_NO_VALUE.items():
            nodes += [leaf(field, operator, None), {'field': field, 'operator': operator}]
        turned_down = {}
        for node in nodes:
            for asked in (node, negated(node), across('has_matching_object', node)):
                answer = await ask('delete', asked)
                if answer.status != 202:
                    turned_down[json.dumps(asked)] = answer
        assert turned_down == {}

    spec(scenario)


def test_2_a_condition_of_every_operator_without_its_value_is_refused(spec):
    """Null, no value at all, and what else is none for the operator."""

    async def scenario(database):
        await everything_a_condition_names(database)
        before = await stored(database)
        not_refused = {}
        for operator in sorted(COMPLETE.keys() - TAKE_NO_VALUE.keys()):
            field = COMPLETE[operator][0]['field']
            missing = {'field': field, 'operator': operator}
            for node in [missing, *({**missing, 'value': value} for value in (None, *NO_VALUES.get(operator, [])))]:
                answer = await ask('delete', on_this_layout(node))
                if answer.status != 400:
                    not_refused[json.dumps(node)] = answer.status
        assert not_refused == {}, f'answered otherwise than with 400: {not_refused}'
        assert await bulk_jobs_queued(database) == 0
        assert await stored(database) == before

    spec(scenario)


# --- Rule 2, a distance and a finite number ---


def names(said: str, *condition: str) -> bool:
    """The refusal names the field and the operator (as words of their own) and says how to ask for all."""
    words = [rf'(?<!\w){re.escape(name)}(?!\w)' if name[0].isalpha() else re.escape(name) for name in condition]
    return '{}' in said and all(re.search(word, said, re.IGNORECASE) for word in words)


def near(**distance: Any) -> dict[str, Any]:
    return leaf('location', 'geo_near', {'point': [0, 0], **distance})


WITHOUT_A_DISTANCE = {'null': near(max_distance=None), 'missing': near()}


async def images_on_the_equator(database):
    """At the point, 111 m, 557 km and 2,226 km from it."""
    for image, longitude in {1: 0.0, 2: 0.001, 3: 5.0, 4: 20.0}.items():
        await database.execute(
            'UPDATE samples SET location = ST_SetSRID(ST_MakePoint($2, 0), 4326) WHERE id = $1',
            image,
            longitude,
        )


@pytest.mark.parametrize('distance', WITHOUT_A_DISTANCE)
def test_2_a_delete_near_a_point_without_a_distance_is_refused(spec, distance):
    async def scenario(database):
        await images_on_the_equator(database)
        answer = await refused(database, 'delete', WITHOUT_A_DISTANCE[distance])
        assert answer.status == 400, answer
        assert names(answer.said, 'location', 'geo_near') and 'distance' in answer.said, answer

    spec(scenario)


@pytest.mark.parametrize(('metres', 'within'), [(0, {1}), (200, {1, 2}), (3_000_000, {1, 2, 3, 4})])
def test_2_a_delete_near_a_point_takes_what_lies_within_the_distance_given(spec, metres, within):
    async def scenario(database):
        await images_on_the_equator(database)
        before = await stored(database)
        answer = await ask('delete', near(max_distance=metres))
        assert answer.status == 202, answer
        job = await run_to_the_end(database, bulk_jobs.KIND, bulk_jobs.handler)
        after = await stored(database)
        assert (job['state'], taken('delete', before, after)) == ('succeeded', takes('delete', within))

    spec(scenario)


NAN, INFINITY = float('nan'), float('inf')  # a script's mean over nothing, and its "no limit"
NOT_FINITE: dict[str, tuple[dict[str, Any], tuple[str, str]]] = {
    **{
        f'{operator} {value}': (score(operator, value), ('score', operator))
        for operator in ('<', '<=', '>', '>=')
        for value in (NAN, INFINITY, -INFINITY)
    },
    # The filter compiler reads such a text as the number whatever the field holds: `crop` holds texts.
    **{
        f'{field} {operator} the text {text}': (leaf(field, operator, text), (field, operator))
        for field, operator, text in (
            ('score', '>', 'nan'),
            ('score', '<', 'inf'),
            ('crop', '<', 'NaN'),
            ('crop', '>=', '-Infinity'),
            ('crop', '<=', '1e999'),
        )
    },
    'NaN inside an element match': (
        leaf('detections', 'match_elements', leaf('confidence', '>', NAN)),
        ('confidence', '>'),
    ),
}


@pytest.mark.parametrize('form', NOT_FINITE)
def test_2_a_delete_by_a_range_against_no_finite_number_is_refused(spec, monkeypatch, form):
    """Asked over HTTP as a direct call asks, with NaN and Infinity written into the JSON as Python writes them (the
    SDK's client refuses to send them)."""

    async def scenario(database):
        node, condition = NOT_FINITE[form]
        before = await stored(database)
        monkeypatch.setattr(database_module.db, 'pool', database.pool)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://test') as client:
            app = World(database, client)
            await app.user(ADMIN, 'admin')
            response = await client.post(
                '/api/datasets/1/samples/bulk-delete',
                content=json.dumps({'filters': node}),
                headers={'Authorization': f'Bearer {app.tokens[ADMIN]}', 'Content-Type': 'application/json'},
            )
        assert response.status_code == 400, response.text
        assert await bulk_jobs_queued(database) == 0
        assert await stored(database) == before
        assert names(response.json()['detail'], *condition), response.text

    spec(scenario)


@pytest.mark.parametrize(
    ('field', 'text', 'selected'),
    [('media_type', 'nan', {*ON_OBJECTS}), ('media_type', 'inf', {*ON_OBJECTS}), ('filepath', 'inf', EVERY)],
)
def test_2_a_delete_by_a_range_against_a_text_compared_as_text_is_accepted(spec, field, text, selected):
    """A sample's kind and its path are compared as texts, with 'nan' and 'inf' too: 'image' comes before both and
    'object' after them, and so does every path here ('s3://...')."""

    async def scenario(database):
        before = await stored(database)
        answer = await ask('delete', leaf(field, '>', text))
        assert answer.status == 202, answer
        job = await run_to_the_end(database, bulk_jobs.KIND, bulk_jobs.handler)
        assert (job['state'], taken('delete', before, await stored(database))) == ('succeeded', selected)

    spec(scenario)


# --- Rule 1, a live selection that holds nothing ---

AROUND = {
    'at the top': lambda chosen: negated(chosen),
    'in has_matching_object': lambda chosen: negated(across('has_matching_object', chosen)),
    'in parent_matches': lambda chosen: both(OBJECTS, negated(across('parent_matches', both(chosen)))),
}


@pytest.mark.parametrize('where', AROUND)
def test_1_a_not_around_a_live_selection_of_no_samples_is_refused_as_a_dead_one(spec, where):
    """Made as the page makes a Select All, of a filter that finds nothing: the token has no row, so it can't be told
    from one that never was."""

    async def scenario(database):
        request = datasets.SelectionTokenRequest(filters=score('>', 99))
        made = await datasets.create_selection_token(1, request, user=USER)
        assert made['count'] == 0
        assert await refused(database, 'delete', AROUND[where](selection(made['token']))) == EXPIRED

    spec(scenario)


# --- Rule 3: the other writes by a filter ---

NOT_COMPLETE: dict[str, tuple[dict[str, Any], tuple[str, ...]]] = {
    'a condition without a value': (UNFINISHED, ('score', '<')),
    'an empty group': (both(), ('group',)),
    'NOT in a selection of null': (negated(selection(None)), ('id', 'in_selection')),
    'NOT id in no ids': (negated(NO_IDS), ('id', 'in')),
    **{
        f'near a point, its distance {form}': (node, ('location', 'geo_near', 'distance'))
        for form, node in WITHOUT_A_DISTANCE.items()
    },
}


@pytest.mark.parametrize('form', NOT_COMPLETE)
@pytest.mark.parametrize('operation', ['tag', 'set'])
def test_3_an_edit_by_an_incomplete_filter_is_refused_as_a_delete_is(spec, operation, form):
    """400, in words that name the condition, say that nothing is changed and how to ask for all."""

    async def scenario(database):
        filters, condition = NOT_COMPLETE[form]
        answer = await refused(database, operation, filters)
        assert answer.status == 400 and names(answer.said, *condition), answer
        assert re.search('nothing (is|was|has been) changed', answer.said, re.IGNORECASE), answer

    spec(scenario)


def test_3_deleting_a_fields_vectors_by_an_incomplete_filter_is_refused_as_a_delete_is(spec):
    """The words name the condition, where they said only that the filter would select every sample."""

    async def scenario(database):
        answer = await refused(database, 'delete_embeddings', UNFINISHED)
        assert answer.status == 400 and names(answer.said, 'score', '<'), answer
        assert re.search('nothing (is|was|has been) deleted', answer.said, re.IGNORECASE), answer

    spec(scenario)
