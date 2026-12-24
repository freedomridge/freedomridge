"""A bulk delete is never a silent "every sample" (backend/bulk_jobs.py): a delete by a filter with a condition that has
no value where its operator needs one is refused when it is asked for, and so is a bulk job by a selection that has
expired, wherever its filter names it."""

import ast
import asyncio
import inspect
import itertools
import math
import os
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from backend import bulk_jobs, negation, stale_lassos, unlinked_objects
from backend.api_errors import CodedHTTPException
from backend.assistant import guard
from backend.routers import datasets, embeddings
from backend.tests import test_field_registry_postgres, test_stale_lasso_bulk
from backend.tests.test_bulk_jobs import finish, submitted
from backend.tests.test_bulk_rereview import run_cleanup

registry_database = test_field_registry_postgres.registry_database
USER = test_field_registry_postgres.USER
postgres = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')

ARRAYS = {'tags'}
OUTLINE = [[0, 0], [1, 0], [1, 1]]
CUT = {'matrix': [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1], 'polygon': OUTLINE}
CONCEPT = {'concept_id': 1, 'op': '>', 'threshold': 0.5}


def leaf(field, operator, *value):
    """A condition; without a third argument it has no `value` key."""
    return {'field': field, 'operator': operator, **({'value': value[0]} if value else {})}


def group(logic, *filters):
    return {'logic': logic, 'filters': list(filters)}


def none(node):
    return group('NOT', node)


def has(node):
    return leaf('_cg', 'has_matching_object', node)


def parent(node):
    return leaf('_cg', 'parent_matches', node)


def element(node):
    return leaf('detections', 'match_elements', node)


WEED = leaf('label', '=', 'weed')
CONFIDENT = leaf('confidence', '>', 0.5)
NOTHING_LISTED = leaf('label', 'in', [])
IMAGES_ONLY = leaf('media_type', '!=', 'object')


def refusal(filters):
    """The words a delete by the filter is refused with, or None."""
    try:
        bulk_jobs._require_complete(filters, 1, ARRAYS)
    except HTTPException as refused:
        assert refused.status_code == 400
        assert '{}' in refused.detail  # how to ask for every sample
        return refused.detail
    return None


# ---------------------------------------------------------------- every operator the compiler knows

COMPLETE = {
    **{operator: leaf('label', operator, 'x') for operator in ('=', '!=', 'contains')},
    **{operator: leaf('score', operator, 0) for operator in ('<', '<=', '>', '>=')},
    **{operator: leaf('label', operator, ['x']) for operator in ('in', 'not in')},
    **{operator: leaf('detections.label', operator, 'x') for operator in ('==', '<>')},
    **{operator: leaf('detections.label', operator, ['x']) for operator in ('not_in', 'nin')},
    **{operator: leaf('label', operator) for operator in ('exists', 'not_exists', 'is_null', 'is_not_null')},
    **{operator: leaf('label', operator) for operator in ('is_empty', 'is_not_empty')},
    **{operator: leaf('location', operator, OUTLINE) for operator in ('geo_polygon', 'geo_polygon_exclude')},
    **{operator: leaf('location', operator, 'US-KS') for operator in ('geo_region', 'geo_region_exclude')},
    'geo_near': leaf('location', 'geo_near', {'point': [0, 0], 'max_distance': 5}),
    **{operator: leaf('clip', operator, OUTLINE) for operator in ('embedding_polygon', 'embedding_polygon_exclude')},
    'embedding_region_3d': leaf('clip', 'embedding_region_3d', [CUT]),
    'in_selection': leaf('id', 'in_selection', 'a-token'),
    **{operator: leaf('_c', operator, CONCEPT) for operator in ('concept_select', 'concept_exclude')},
    'concept_present': leaf('_c', 'concept_present', CONCEPT),
    'collapse_duplicates': leaf('_d', 'collapse_duplicates', '_all'),
    'unlinked_object': leaf('parent_id', 'unlinked_object', ['image_gone']),
    **{operator: leaf('_cg', operator, WEED) for operator in ('cg_self', 'has_matching_object', 'parent_matches')},
    **{operator: leaf('detections', operator, CONFIDENT) for operator in ('match_elements', 'elem_match')},
}
# What the compiler of a condition on a list's elements takes, of the same names.
ELEMENT_OPERATORS = {'=', '==', '!=', '<>', '<', '<=', '>', '>=', 'in', 'not in', 'not_in', 'nin', 'contains'} | {
    'exists',
    'not_exists',
    'is_null',
    'is_not_null',
}


def operators_of(function):
    """Every operator the compiler's function tests for, read from its own source: what `op` is compared with."""
    known = set()
    for node in ast.walk(ast.parse(inspect.getsource(function))):
        if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name) and node.left.id == 'op':
            code = compile(ast.Expression(node.comparators[0]), function.__name__, 'eval')
            named = eval(code, {**vars(datasets), 'labels': True})
            known |= {named} if isinstance(named, str) else set(named)
    return known


def compiled(node):
    """What the compiler makes of a condition alone: its SQL and parameters, or its refusal."""
    args: list = []
    try:
        sql, _ = datasets._compile_filter_node(node, args, 1, dataset_id=1, array_columns=ARRAYS, concepts=set())
    except HTTPException as refused:
        return refused.status_code, refused.detail
    return sql, args


def test_the_table_above_holds_every_operator_the_compiler_knows():
    """An operator added to the compiler fails here until this file says what a complete condition of it is."""
    assert operators_of(datasets._compile_filter_node) == {*COMPLETE, guard.NOTHING}
    assert operators_of(datasets._element_predicate_sql) == ELEMENT_OPERATORS


@pytest.mark.parametrize('operator', COMPLETE)
def test_a_condition_of_every_operator_is_accepted_when_complete_and_refused_without_its_value(operator):
    whole = COMPLETE[operator]
    for spelled in (operator, operator.upper()):
        node = {**whole, 'operator': spelled}
        for filters in (node, none(node), group('OR', WEED, node), has(node)):
            assert refusal(filters) is None, filters
        for lacking in ({**node, 'value': None}, {key: node[key] for key in ('field', 'operator')}):
            for filters in (lacking, none(lacking), group('OR', WEED, lacking), has(lacking)):
                said = refusal(filters)
                if operator in datasets.COMPLETE_WITHOUT_VALUE:
                    assert said is None, filters
                else:
                    assert f"'{whole['field']} {spelled}'" in said, filters


@pytest.mark.parametrize('operator', COMPLETE)
def test_which_operators_need_no_value_is_what_the_compiler_does_with_one(operator):
    """The set the check reads (COMPLETE_WITHOUT_VALUE) against the compiler itself: an operator takes no value when the
    compiler makes the same of its condition whatever the value is."""
    whole = COMPLETE[operator]
    made = [compiled({**whole, 'value': value}) for value in (whole.get('value'), None, 'x', ['x'], 3)]
    reads_no_value = all(each == made[0] for each in made)
    if operator == unlinked_objects.OPERATOR:  # reads one, and none means every kind of object with no image
        assert not reads_no_value
        assert compiled(leaf('parent_id', operator))[1] == [list(unlinked_objects.KINDS)]
        assert operator in datasets.COMPLETE_WITHOUT_VALUE
    else:
        assert reads_no_value == (operator in datasets.COMPLETE_WITHOUT_VALUE)


@pytest.mark.parametrize('operator', COMPLETE)
def test_the_check_goes_into_the_value_of_every_operator_that_holds_a_filter(operator):
    """Which operators hold a filter, against the compiler itself: it refuses an operator it doesn't know in there."""
    status, said = compiled({**COMPLETE[operator], 'value': leaf('x', 'no such operator', 1)})
    holds_a_filter = status == 400 and 'Unknown filter operator' in said
    assert holds_a_filter == (operator in guard.SUB_FILTERS | negation.ELEMENT_MATCHES)


@pytest.mark.parametrize('operator', sorted(ELEMENT_OPERATORS))
def test_a_condition_on_a_lists_elements_must_be_complete_too(operator):
    many = operator in ('in', 'not in', 'not_in', 'nin')
    node = leaf('confidence', operator, [1] if many else 1)
    assert refusal(element(node)) is None
    lacking = refusal(element(group('AND', CONFIDENT, leaf('confidence', operator))))
    if operator in datasets.COMPLETE_WITHOUT_VALUE:
        assert lacking is None
    else:
        assert f"'confidence {operator}'" in lacking


# ---------------------------------------------------------------- where a value ends and no value begins

INCOMPLETE = {
    "'score <'": [leaf('score', '<', None), none(leaf('score', '<', '')), leaf('score', '<', '  ')],
    "'score >='": [leaf('score', '>=', ''), group('AND', IMAGES_ONLY, leaf('score', '>=', None))],
    "'created_at >'": [leaf('created_at', '>', ''), leaf('created_at', '>', None)],
    "'filepath contains'": [leaf('filepath', 'contains', ''), leaf('filepath', 'contains', None)],
    "'id !='": [leaf('id', '!=', None)],
    "'id in'": [leaf('id', 'in', None), leaf('id', 'in', [1, None]), none(leaf('id', 'in', []))],
    "'id not in'": [leaf('id', 'not in', []), leaf('id', 'not in', [None])],
    "'label ='": [leaf('label', '=', None), {'field': 'label', 'operator': '='}],
    "'label in'": [
        leaf('label', 'in', ['a', None]),
        none(has(NOTHING_LISTED)),
        none(parent(NOTHING_LISTED)),
        has(none(NOTHING_LISTED)),
        none(element(NOTHING_LISTED)),
    ],
    "'label not in'": [wrapped(leaf('label', 'not in', [])) for wrapped in (none, has, parent, element)],
    "'detections.label nin'": [leaf('detections.label', 'nin', [])],
    "'_cg has_matching_object'": [has({}), has(None), has('weed'), leaf('_cg', 'has_matching_object')],
    "'_cg parent_matches'": [none(parent({})), parent([])],
    "'detections match_elements'": [element({}), element('weed'), element(None)],
    'group': [
        group('AND'),
        group('OR'),
        none(group('AND')),
        {'logic': 'NOT', 'filters': []},
        {'logic': 'AND'},
        {'filters': []},
        group('AND', WEED, group('OR')),
        has({'filters': []}),
        element(group('AND')),
        # As the compiler reads it: any node with `filters` is a group, whatever else it carries.
        {**WEED, 'filters': []},
        has({**WEED, 'filters': []}),
    ],
    'no condition': [group('AND', WEED, None), group('AND', 'weed'), element(group('AND', 'weed'))],
    # A condition the compiler, alone, makes TRUE or FALSE of: it compares nothing.
    "'location geo_polygon'": [leaf('location', 'geo_polygon', OUTLINE[:2]), leaf('location', 'geo_polygon', [])],
    "'location geo_near'": [
        leaf('location', 'geo_near', {'max_distance': 5}),
        leaf('location', 'geo_near', {'point': None, 'max_distance': 5}),
    ],
    "'location geo_near' has no distance (max_distance": [
        leaf('location', 'geo_near', {'point': [0, 0], 'max_distance': None}),
        none(leaf('location', 'geo_near', {'point': [0, 0]})),
        has(leaf('location', 'geo_near', {'point': [0, 0]})),
    ],
    "'clip embedding_polygon'": [leaf('clip', 'embedding_polygon', OUTLINE[:2])],
    "'clip embedding_polygon_exclude'": [leaf('clip', 'embedding_polygon_exclude', OUTLINE[:2])],
    "'clip embedding_region_3d'": [leaf('clip', 'embedding_region_3d', [])],
    "'_c concept_select'": [leaf('_c', 'concept_select', {'op': '>', 'threshold': 0.5})],
    "'_d collapse_duplicates'": [leaf('_d', 'collapse_duplicates', '')],
    "'id in_selection'": [
        *(none(leaf('id', 'in_selection', value)) for value in ('', 123, None, ['a-token'])),
        has(leaf('id', 'in_selection', '')),
        parent(none(leaf('id', 'in_selection', 123))),
    ],
    # The compiler of an element's condition reads a node with `filters` and no `logic` as TRUE.
    "'None ='": [element({'filters': [CONFIDENT]}), has({'label': 'weed'})],
}
WHOLE = {
    'the empty text is compared': [
        leaf('label', '=', ''),
        leaf('label', '!=', ''),
        leaf('label', 'in', ['']),
        leaf('label', 'not in', ['', 'x']),
        element(leaf('label', '=', '')),
    ],
    'a value that is false or zero': [leaf('score', '<', 0), leaf('flag', '=', False), leaf('score', 'in', [0])],
    'a space in a path': [leaf('filepath', 'contains', ' ')],
    'a distance that is given, whatever its size': [
        leaf('location', 'geo_near', {'point': [0, 0], 'max_distance': metres}) for metres in (0, 5, 1_000_000, 3e7)
    ],
    'an empty list by itself': [
        leaf('id', 'in', []),
        NOTHING_LISTED,
        has(NOTHING_LISTED),
        parent(NOTHING_LISTED),
        element(NOTHING_LISTED),
        group('OR', WEED, NOTHING_LISTED),
        leaf('tags', 'in', []),
    ],
    'the objects with no image, of every kind': [
        leaf('parent_id', 'unlinked_object'),
        leaf('parent_id', 'unlinked_object', []),
    ],
    'true of every row by its data': [leaf('id', '!=', 999999), none(leaf('label', '=', 'nothing has it'))],
    "the page's wrapping": [group('OR', leaf('_cgself', 'cg_self', WEED), has(WEED))],
}


@pytest.mark.parametrize('named', INCOMPLETE)
def test_an_incomplete_filter_is_refused_in_words_that_name_the_condition(named):
    for filters in INCOMPLETE[named]:
        said = refusal(filters)
        assert said is not None and named in said, filters
        # Beside a complete condition, and with nothing else to stop it: the same.
        assert named in refusal(group('AND', WEED, filters)), filters


def test_a_comparison_with_null_says_what_to_use_instead():
    for filters in (leaf('label', '=', None), leaf('label', 'in', ['a', None])):
        assert 'use exists or not_exists' in refusal(filters)


@pytest.mark.parametrize('operator', ['<', '<=', '>', '>='])
def test_a_range_needs_a_finite_number(operator):
    """NaN, what a mean over nothing gives, and infinity are no value for a range: as a number on any field, and as a
    text wherever the compiler compares the text as that number, as it does on every metadata key and an element's."""
    lacks = 'has a value that is not a finite number'
    for number in (math.nan, math.inf, -math.inf):
        for field in ('score', 'id', 'created_at', 'filepath'):
            assert f"'{field} {operator}' {lacks}" in refusal(leaf(field, operator, number))
    for text in ('nan', 'NaN', ' -nan ', 'inf', '-Infinity', '1e999'):
        assert not math.isfinite(compiled(leaf('score', operator, text))[1][0])
        for wrapped in (lambda node: node, none, has, element):
            assert f"'score {operator}' {lacks}" in refusal(wrapped(leaf('score', operator, text)))
        for field in ('filepath', 'media_type'):  # a column of text compares the text
            assert compiled(leaf(field, operator, text))[1] == [text]
            assert refusal(leaf(field, operator, text)) is None
    for value in ('nano', 'infinite', 0.0, -1.5, '1e308'):
        assert refusal(leaf('score', operator, value)) is None


@pytest.mark.parametrize('what', WHOLE)
def test_a_complete_filter_is_never_refused(what):
    for filters in WHOLE[what]:
        assert refusal(filters) is None, filters


LAYERS = {
    'NOT': none,
    'AND': lambda node: group('AND', WEED, node),
    'has_matching_object': has,
    'parent_matches': parent,
}


@pytest.mark.parametrize('depth', [1, 2, 3])
def test_an_empty_list_is_refused_exactly_under_an_odd_number_of_nots(depth):
    for layers in itertools.product(LAYERS, repeat=depth):
        for held in (NOTHING_LISTED, element(NOTHING_LISTED)):
            filters = held
            for layer in layers:
                filters = LAYERS[layer](filters)
            said = refusal(filters)
            assert (said is not None) == (layers.count('NOT') % 2 == 1), layers
        # A comparison without a value is refused under any number of them.
        filters = leaf('score', '<', None)
        for layer in layers:
            filters = LAYERS[layer](filters)
        assert "'score <'" in refusal(filters), layers


def test_the_selections_a_filter_names_are_found_at_any_depth_and_in_any_case():
    def chosen(token, operator='in_selection'):
        return leaf('id', operator, token)

    node = group(
        'AND',
        chosen('top'),
        none(has(chosen('in objects', 'IN_SELECTION'))),
        parent(group('OR', WEED, has(chosen('deeper', 'In_Selection')))),
        leaf('id', 'in', [1, 2]),
        leaf('_c', 'concept_select', CONCEPT),
    )
    assert bulk_jobs.selection_tokens(node) == {'top', 'in objects', 'deeper'}
    for nothing in (None, {}, WEED, {'field': 'label'}, chosen(123), chosen(None), leaf('label', '=', 'in_selection')):
        assert bulk_jobs.selection_tokens(nothing) == set()


# ---------------------------------------------------------------- the requests


def bounded(scenario, seconds=300):
    """The scenario, stopped after `seconds`: a ceiling for a job that would never end."""

    async def run(database):
        await asyncio.wait_for(scenario(database), seconds)

    return run


IMAGES = {1, 2, 3, 4}
OBJECT_OF = {5: 1, 6: 2, 7: 3, 8: 4}
NO_IMAGE = {9}
EVERYTHING = IMAGES | set(OBJECT_OF) | NO_IMAGE


async def fill(database):
    """Images 1 to 4, an object of each (weeds 5 and 6, a plant 7, one labelled '' 8) and an object with no image, 9."""
    for table in ('jobs', 'samples', 'region_selections'):
        await database.execute(f'DELETE FROM {table}')
    await database.execute(
        """INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
           SELECT g, 1, 'image ' || g, 'image', '{"score": 1}' FROM generate_series(1, 4) g""",
    )
    await database.execute(
        """INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
           SELECT id, 1, 'object ' || id, 'object', jsonb_build_object('parent_id', parent, 'label', label)
           FROM (VALUES (5, 1, 'weed'), (6, 2, 'weed'), (7, 3, 'plant'), (8, 4, ''), (9, 999, 'lost'))
                v (id, parent, label)""",
    )
    linked = await database.fetch('SELECT id, parent_id FROM samples WHERE parent_id IS NOT NULL')
    assert {row['id']: row['parent_id'] for row in linked} == OBJECT_OF


async def token_of(ids):
    request = datasets.SelectionTokenRequest(filters=leaf('id', 'in', sorted(ids)))
    return (await datasets.create_selection_token(1, request, USER))['token']


async def time_over(database):
    """The selections' two hours pass, and the maintenance job takes their rows."""
    await database.execute("UPDATE region_selections SET created_at = now() - interval '3 hours'")
    await run_cleanup(database)


async def ask(operation, **target):
    if operation == 'delete':
        return await datasets.bulk_delete_samples(1, datasets.BulkTargetRequest(**target), USER)
    if operation == 'delete_embeddings':
        return await datasets.bulk_delete_embeddings(1, 'clip', datasets.BulkTargetRequest(**target), USER)
    if operation == 'tag':
        return await datasets.bulk_tag_samples(1, datasets.BulkTagRequest(**target, add_tags=['done']), USER)
    return await datasets.bulk_set_metadata(1, datasets.BulkSetRequest(**target, metadata={'done': True}), USER)


OPERATIONS = ('delete', 'delete_embeddings', 'tag', 'set')


async def refused(database, status, operation, **target):
    """The request is refused with the status, and leaves no job, no pin and every sample as it was."""
    before = await database.fetch('SELECT id, tags, metadata FROM samples ORDER BY id')
    with pytest.raises(HTTPException) as refusal:
        await ask(operation, **target)
    assert refusal.value.status_code == status, (operation, target, refusal.value.detail)
    assert await database.fetchval('SELECT count(*) FROM jobs') == 0
    assert await database.fetchval('SELECT count(*) FROM bulk_selection_pins') == 0
    assert await database.fetch('SELECT id, tags, metadata FROM samples ORDER BY id') == before
    return refusal.value.detail


async def left(database):
    return {row['id'] for row in await database.fetch('SELECT id FROM samples')}


@postgres
def test_a_delete_by_an_incomplete_filter_is_refused_and_leaves_nothing_behind(registry_database):
    async def scenario(database):
        await fill(database)
        token = await token_of({5})
        for named, filters in (
            ("'score <'", leaf('score', '<', None)),
            ("'score <'", leaf('score', '<', math.nan)),
            ("'score >='", none(leaf('score', '>=', 'nan'))),
            ("'score <='", leaf('score', '<=', math.inf)),
            ("'score >'", none(leaf('score', '>', '-Infinity'))),
            ("'score >'", group('AND', IMAGES_ONLY, leaf('score', '>', ''))),
            ("'id !='", leaf('id', '!=', None)),
            ("'id in'", none(leaf('id', 'in', []))),
            ("'id in'", leaf('id', 'in', [1, None])),
            ("'id not in'", leaf('id', 'not in', [])),
            ("'filepath contains'", leaf('filepath', 'contains', '')),
            ("'id in_selection'", none(leaf('id', 'in_selection', ''))),
            ("'location geo_polygon'", leaf('location', 'geo_polygon', OUTLINE[:2])),
            ('max_distance', leaf('location', 'geo_near', {'point': [0, 0], 'max_distance': None})),
            ('group', group('AND')),
        ):
            # Alone, and beside ids or a selection that would by themselves be a target.
            for beside in ({}, {'sample_ids': [1]}, {'selection_token': token}):
                assert named in await refused(database, 400, 'delete', filters=filters, **beside)

    registry_database(bounded(scenario))


@postgres
def test_what_a_complete_target_names_is_deleted_as_before(registry_database):
    async def scenario(database):
        for target, gone in (
            ({'filters': {}}, EVERYTHING),
            ({'filters': leaf('id', '!=', 999999)}, EVERYTHING),
            ({'sample_ids': [1, 7]}, {1, 5, 7}),
            ({'sample_ids': [1, 7], 'filters': {}}, {1, 5, 7}),
            ({'filters': leaf('id', 'in', [])}, set()),
            ({'filters': NOTHING_LISTED}, set()),
            ({'filters': has(NOTHING_LISTED)}, set()),
            ({'filters': leaf('label', '=', '')}, {8}),
            ({'filters': leaf('label', 'in', ['', 'plant'])}, {7, 8}),
            ({'filters': has(WEED)}, {1, 2, 5, 6}),
            ({'filters': leaf('parent_id', 'unlinked_object')}, NO_IMAGE),
            ({'filters': leaf('parent_id', 'unlinked_object', [])}, NO_IMAGE),
        ):
            await fill(database)
            submitted(await ask('delete', **target))
            await finish(database)
            assert await left(database) == EVERYTHING - gone, target
        # The objects with no image, by their own endpoint: the filter the server builds for it is complete.
        await fill(database)
        submitted(await datasets.delete_unlinked_objects(1, datasets.UnlinkedObjectsDelete(), USER))
        await finish(database)
        assert await left(database) == EVERYTHING - NO_IMAGE

    registry_database(bounded(scenario))


@postgres
def test_only_a_delete_of_samples_asks_for_a_complete_filter(registry_database):
    """The other operations are as they were: vectors have a refusal of their own, and an edit goes ahead."""

    async def scenario(database):
        await fill(database)
        filters = leaf('score', '<', None)
        assert 'delete_embedding_field' in await refused(database, 400, 'delete_embeddings', filters=filters)
        for operation in ('tag', 'set'):
            submitted(await ask(operation, filters=filters))
            assert (await finish(database))['result']['updated_count'] == len(EVERYTHING)

    registry_database(bounded(scenario))


@postgres
def test_a_group_that_is_no_list_is_refused_for_every_operation(registry_database):
    async def scenario(database):
        await fill(database)
        no_lists: tuple = (None, {}, WEED, 'weed', 5)
        for bad in no_lists:
            for node in ({'logic': 'AND', 'filters': bad}, {'filters': bad}, {**WEED, 'filters': bad}):
                for filters in (node, none(node), has(node)):
                    for operation in OPERATIONS:
                        assert "'filters' must be a list" in await refused(database, 400, operation, filters=filters)

    registry_database(bounded(scenario))


def naming(token):
    """Filters that name the selection where only its operator's own case, or the depth, tells them apart, and what
    each selects of the samples when the selection holds the weed 5 and its image 1."""
    chosen = leaf('id', 'in_selection', token)
    return [
        (group('AND', IMAGES_ONLY, none(has(chosen))), {2, 3, 4}),
        (has(chosen), {1}),
        (parent(chosen), {5}),
        (group('AND', leaf('media_type', '=', 'object'), none(parent(chosen))), {6, 7, 8, 9}),
        (none(chosen), EVERYTHING - {1, 5}),
        (leaf('id', 'IN_SELECTION', token), {1, 5}),
        (none(leaf('id', 'In_Selection', token)), EVERYTHING - {1, 5}),
        (none(has(leaf('id', 'IN_SELECTION', token))), EVERYTHING - {1}),
    ]


@postgres
@pytest.mark.parametrize('state', ['expired', 'expired and cleaned up', 'never made'])
def test_a_job_by_a_dead_selection_is_refused_wherever_the_filter_names_it(registry_database, state):
    async def scenario(database):
        await fill(database)
        token = await token_of({1, 5})
        if state == 'expired':
            await database.execute("UPDATE region_selections SET created_at = now() - interval '3 hours'")
        elif state == 'expired and cleaned up':
            await time_over(database)
        else:
            token = 'f' * 32
        top = await refused(database, 410, 'tag', filters=leaf('id', 'in_selection', token))
        assert 'This selection has expired' in top
        for filters, _ in naming(token):
            for operation in OPERATIONS:
                assert await refused(database, 410, operation, filters=filters) == top

    registry_database(bounded(scenario))


@postgres
@pytest.mark.parametrize('operation', ['delete', 'tag'])
def test_a_live_selection_is_kept_for_the_job_wherever_the_filter_names_it(registry_database, operation):
    async def scenario(database):
        for index in range(len(naming(''))):
            await fill(database)
            token = await token_of({1, 5})
            filters, selected = naming(token)[index]
            job_id = submitted(await ask(operation, filters=filters))
            pins = await database.fetch('SELECT token FROM bulk_selection_pins WHERE job_id = $1', job_id)
            assert [row['token'] for row in pins] == [token]
            await time_over(database)  # before the job runs
            await finish(database)
            if operation == 'delete':
                gone = selected | {key for key, image in OBJECT_OF.items() if image in selected}
                assert await left(database) == EVERYTHING - gone, filters
            else:
                tagged = await database.fetch("SELECT id FROM samples WHERE 'done' = ANY(tags)")
                assert {row['id'] for row in tagged} == selected, filters

    registry_database(bounded(scenario))


def test_a_lasso_is_found_in_any_case_of_its_operator():
    drawn = {**leaf('clip', 'Embedding_Polygon', OUTLINE), 'layout_id': 'x'}
    region = {**leaf('dino', 'EMBEDDING_REGION_3D', [CUT]), 'layout3_id': 'y'}
    assert stale_lassos.lassos(group('AND', none(drawn), has(region))) == [('clip', 'x')]
    assert stale_lassos.regions_3d(group('AND', none(drawn), has(region))) == [('dino', 'y')]


@postgres
def test_a_delete_by_a_stale_lasso_is_refused_in_any_case_of_its_operator(registry_database, monkeypatch):
    monkeypatch.setattr(embeddings, 'require_free_space', AsyncMock())

    async def scenario(database):
        now = await test_stale_lasso_bulk.mapped(database)
        samples = await left(database)
        drawn = test_stale_lasso_bulk.lasso(layout_id='an-earlier-layout')
        for operator in ('embedding_polygon', 'EMBEDDING_POLYGON', 'Embedding_Polygon_Exclude'):
            for filters in ({**drawn, 'operator': operator}, none({**drawn, 'operator': operator})):
                with pytest.raises(CodedHTTPException) as said:
                    await ask('delete', filters=filters)
                assert (said.value.status_code, said.value.code) == (409, 'stale_lasso')
        assert await left(database) == samples and await database.fetchval('SELECT count(*) FROM jobs') == 0
        current = {**test_stale_lasso_bulk.lasso(layout_id=now), 'operator': 'EMBEDDING_POLYGON'}
        submitted(await ask('delete', filters=current))
        assert (await finish(database))['result']['deleted_count'] == 4

    registry_database(bounded(scenario))
