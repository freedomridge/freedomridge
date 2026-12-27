"""Every route that takes a filter is a read or a checked write; making a Select-All token; and what stays as it was
(contract g51a, section 0 and rules 5 and 7).

Written from the contract and from what the release before does, not from the change.

0. From the app's own description: every route whose body has `filters` or `selection_token` is named here, as a read or
   as a write whose filter must be complete. A route that is in neither list fails the test, so that a new one is not
   forgotten. What the description does not show, the test can not see: `POST /api/datasets/{id}/samples`, which adds
   samples, takes any body and answers one with `filters` and no `samples` as the query route does (a read).
5. Making a Select-All token finds the selections inside its filter alive (410 where one is dead or unknown) and
   refuses a `filters` in it that is null or no list (400). It does not ask that the filter is complete: the page
   sends the cards of a view as they are, one that was never filled in among them, and shows the count of what is
   selected. A token that is the empty text inside the filter is such a card too.
7. What stays: every body the page sends; the delete's refusals and their words; a job that decides once; a job's
   counts.

The page's bodies are written out from its code: a tag edit's from frontend/components/TagManagementModal.tsx
(selectionPayload, applyChanges), a token's from frontend/lib/api.ts (createSelectionToken) around the filter of a grid.
The filters are the page's own function's: withGrain of frontend/contexts/FilterContext.tsx, whose results
frontend/tests/fixtures/image-grain-cases.json holds and the frontend's tests compare with it; `page_filter` of
test_objects_filter_reading_spec.py is the same function written again, checked against that file.

Not tested, the contract leaving it open: a token asked for with `filters: null` for the whole filter.
"""

import json
import os
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from pydantic import BaseModel

from backend import bulk_jobs, main
from backend.tests import test_bulk_edit_never_everything_spec as edits
from backend.tests.test_bulk_delete_by_rows_spec import CORN, IMAGES, both
from backend.tests.test_bulk_edit_never_everything_spec import (
    UNFILLED,
    Answer,
    Server,
    change,
    done,
    due,
    lacks,
    refused,
)
from backend.tests.test_bulk_never_silent_everything_spec import (
    CASES,
    EVERY,
    EXPIRED,
    MALFORMED,
    NO_IDS,
    ON_IMAGES,
    ON_OBJECTS,
    TOKEN,
    UNFINISHED,
    clean_up_selections,
    leaf,
    negated,
    score,
    select,
    selection,
    three_hours_pass,
)
from backend.tests.test_objects_filter_reading_spec import page_filter

registry_database = edits.registry_database
served = edits.served
postgres = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)

# --- Section 0: every route that takes a filter ---

TARGET = {'filters', 'selection_token'}
READS = {
    # Listed, counted, measured or drawn: a card that is not filled in yet narrows nothing.
    'POST /api/datasets/{id}/samples/query',
    'POST /api/datasets/{id}/samples/tag-counts',
    'POST /api/datasets/{id}/aggregate',
    'POST /api/datasets/{id}/field-stats',
    'POST /api/datasets/{id}/fields/{field_name}/autocomplete',
    'POST /api/datasets/{id}/histogram',
    'POST /api/datasets/{id}/histogram/preview',
    'POST /api/datasets/{id}/map_points',
    'POST /api/datasets/{id}/map_extent',
    'POST /api/datasets/{id}/embeddings/query',
    'POST /api/datasets/{id}/hashes/stats',
    'POST /api/datasets/{id}/hashes/duplicates',
    'POST /api/datasets/{id}/versions/{version_id}/aggregate',
    'POST /api/datasets/{id}/versions/{version_id}/samples/query',
    # Searched, and sampled: the ids of what was found are the answer.
    'POST /api/search',
    'POST /api/search/by-image',
    'POST /api/search/patches',
    'POST /api/search/object-to-patches',
    'POST /api/datasets/{dataset_id}/sparse-sample',
    # Selected: a token of the samples found, which the person sees the count of (rule 5).
    'POST /api/datasets/{id}/selection_token',
    'POST /api/datasets/{id}/embeddings/select-region',
    # Filters written as text: no sample is read.
    'POST /api/datasets/{id}/filter_query/format',
}
# The four bulk routes: a filter that is not complete is refused (test_0_a_checked_write_refuses_...).
CHECKED_WRITES = {
    'POST /api/datasets/{id}/samples/bulk-tag': 'tag',
    'POST /api/datasets/{id}/samples/bulk-set': 'set',
    'POST /api/datasets/{id}/samples/bulk-delete': 'delete',
    'POST /api/datasets/{id}/embeddings/{field_name}/delete': 'vectors',
}


def with_a_filter(app: FastAPI) -> set[str]:
    """The routes of the app whose body has `filters` or `selection_token`, at any depth, by the app's own description
    of itself."""
    description = app.openapi()
    schemas = description.get('components', {}).get('schemas', {})

    def holds(node: Any, seen: frozenset[str] = frozenset()) -> bool:
        if isinstance(node, list):
            return any(holds(item, seen) for item in node)
        if not isinstance(node, dict):
            return False
        named = str(node.get('$ref', '')).rpartition('/')[2]
        if named and named not in seen and holds(schemas[named], seen | {named}):
            return True
        properties = node.get('properties')
        if isinstance(properties, dict) and TARGET & properties.keys():
            return True
        return any(holds(value, seen) for value in node.values())

    return {
        f'{method.upper()} {path}'
        for path, methods in description['paths'].items()
        for method, route in methods.items()
        if holds(route.get('requestBody'))
    }


def test_0_every_route_that_takes_a_filter_is_named_as_a_read_or_a_checked_write():
    """One that is missing here is new. If it changes samples by its filter, its filter must be complete
    (backend/bulk_jobs.py): name it in CHECKED_WRITES. If it only reads, name it in READS."""
    found = with_a_filter(main.app)
    assert found - READS - CHECKED_WRITES.keys() == set(), 'in neither list'
    assert (READS | CHECKED_WRITES.keys()) - found == set(), 'no longer there, or without a filter'
    assert not READS & CHECKED_WRITES.keys()


def test_0_a_new_route_with_a_filter_is_found():
    """The finder itself, on an app of its own: in the body, inside a list of items, and none where there is none."""

    class Target(BaseModel):
        filters: dict[str, Any] | None = None

    class ByToken(BaseModel):
        selection_token: str | None = None

    class Items(BaseModel):
        items: list[Target] = []

    class Plain(BaseModel):
        filter_name: str = ''

    app = FastAPI()
    for path, model in {'/filter': Target, '/token': ByToken, '/items': Items, '/plain': Plain}.items():

        def endpoint(request: model) -> None:  # type: ignore[valid-type]
            """Nothing: only what it takes counts."""

        app.post(path)(endpoint)
    assert with_a_filter(app) == {'POST /filter', 'POST /token', 'POST /items'}


@postgres
@pytest.mark.parametrize('route', CHECKED_WRITES)
def test_0_a_checked_write_refuses_a_filter_that_is_not_complete(served, route):
    async def scenario(server):
        answer = await refused(server, CHECKED_WRITES[route], {'filters': both(CORN, UNFINISHED)})
        assert answer.status == 400 and lacks(answer.said, CHECKED_WRITES[route], ('score', '<')) == [], answer

    served(scenario)


# --- Rule 5: making a Select-All token ---


async def make_token(server: Server, body: dict[str, Any]) -> Answer:
    return await server.post('/datasets/1/selection_token', body)


async def members(server: Server, token: str) -> set[int]:
    rows = await server.database.fetch('SELECT sample_id FROM region_selections WHERE token = $1', token)
    return {row['sample_id'] for row in rows}


async def tokens(server: Server) -> int:
    return await server.database.fetchval('SELECT count(DISTINCT token) FROM region_selections')


DEAD = {
    'at the top': selection(),
    'turned around': negated(selection()),
    'beside a condition': both(CORN, negated(selection())),
    **{where: case.filters for where, case in CASES.items()},
}


@postgres
@pytest.mark.parametrize('token', ['expired', 'expired and cleaned up', 'never made'])
def test_5_a_token_of_a_filter_with_a_dead_selection_is_refused(served, token):
    """Read as none, a dead selection turned around by a NOT selected every sample."""

    async def scenario(server):
        if token != 'never made':
            await select(server.database, {1, 11})
            await three_hours_pass(server.database)
        if token == 'expired and cleaned up':
            await clean_up_selections(server.database)
        there, otherwise = await tokens(server), {}
        for where, filters in DEAD.items():
            answer = await make_token(server, {'filters': filters})
            if (answer.status, answer.body.get('detail')) != EXPIRED:
                otherwise[where] = f'{answer.status} {answer.body}'
        assert otherwise == {}
        assert await tokens(server) == there, 'a refused request made a selection'

    served(scenario)


@postgres
@pytest.mark.parametrize('where', CASES)
def test_5_a_token_of_a_filter_with_a_live_selection_is_made(served, where):
    async def scenario(server):
        case = CASES[where]
        await select(server.database, case.members)
        answer = await make_token(server, {'filters': case.filters})
        assert (answer.status, answer.body.get('count')) == (200, len(case.selected)), answer
        assert await members(server, answer.body['token']) == case.selected

    served(scenario)


@postgres
def test_5_a_token_of_a_filters_that_is_no_list_is_refused(served):
    async def scenario(server):
        otherwise = {}
        for form, filters in MALFORMED.items():
            answer = await make_token(server, {'filters': filters})
            if answer.status != 400 or not isinstance(answer.body.get('detail'), str):
                otherwise[form] = f'{answer.status} {answer.body}'
        assert otherwise == {}
        assert await tokens(server) == 0, 'a refused request made a selection'

    served(scenario)


# The page's filters: a view's cards, in the grid of images and the one of objects, on a dataset with objects and one
# without. What an unfilled card narrows is nothing.
INCOMPLETE_TOKENS: dict[str, tuple[dict[str, Any], set[int]]] = {
    'a condition without a value': (UNFINISHED, EVERY),
    'one beside a complete one': (both(CORN, UNFINISHED), {1, 2, 3}),
    'an empty group': (both(), EVERY),
    'an empty exclusion': (negated(NO_IDS), EVERY),
    'in a selection with an empty token': (selection(''), set()),
    'NOT in a selection with an empty token': (negated(selection('')), EVERY),
    'a condition and NOT in a selection with an empty token': (both(CORN, negated(selection(''))), {1, 2, 3}),
    'the images of a view with an unfilled card': (page_filter([UNFILLED], 'image'), {*ON_IMAGES}),
    'the objects of a view with an unfilled card': (page_filter([UNFILLED], 'object'), {*ON_OBJECTS}),
    'a view with an unfilled card, no objects': (page_filter([UNFILLED], 'image', has_objects=False), {*ON_IMAGES}),
    'a view with a card and an unfilled one': (page_filter([both(CORN), UNFILLED], 'image'), {1, 2, 3}),
}


@postgres
@pytest.mark.parametrize('form', INCOMPLETE_TOKENS)
def test_5_a_token_of_an_incomplete_filter_is_made_and_can_be_edited_by(served, form):
    """The person has seen the count: a tag edit by the token then tags what it holds. (Of a selection of none the page
    keeps no token: nothing is selected.)"""

    async def scenario(server):
        filters, selected = INCOMPLETE_TOKENS[form]
        answer = await make_token(server, {'filters': filters})
        assert (answer.status, answer.body.get('count')) == (200, len(selected)), answer
        token = answer.body['token']
        assert await members(server, token) == selected
        if not selected:
            return
        changed, result = await done(server, 'tag', {'selection_token': token, 'excluded_ids': []})
        assert (changed, result['updated_count']) == (due('tag', selected), len(selected))

    served(scenario)


# --- Rule 7: the page's bodies ---

GRAIN_CASES = json.loads(
    (Path(__file__).resolve().parents[2] / 'frontend/tests/fixtures/image-grain-cases.json').read_text(),
)


def test_7_the_pages_filters_here_are_its_own_functions():
    """`page_filter` against what the page's withGrain makes of the same cards."""
    for case in GRAIN_CASES:
        assert page_filter(case['stages'], 'image', case['has_objects']) == case['filter'], case['name']


@postgres
def test_7_a_select_all_is_made_of_every_filter_the_page_builds(served):
    """Select All in the grid of images and in that of objects, with no card (`{}`, or the kind alone) and with one."""

    async def scenario(server):
        for body, selected in (
            ({}, EVERY),
            ({'filters': {}}, EVERY),
            ({'filters': page_filter([], 'image')}, {*ON_IMAGES}),
            ({'filters': page_filter([], 'object')}, {*ON_OBJECTS}),
            ({'filters': page_filter([CORN], 'image')}, {1, 2, 3}),
            ({'filters': page_filter([CORN], 'object')}, {*ON_OBJECTS}),
            ({'filters': page_filter([both(score('>=', 7))], 'image')}, {2, 3}),
        ):
            answer = await make_token(server, body)
            assert (answer.status, answer.body.get('count')) == (200, len(selected)), (body, answer)
            assert await members(server, answer.body['token']) == selected, body

    served(scenario)


@postgres
@pytest.mark.parametrize('field', ['tags', '@local.tags'])
def test_7_every_body_the_pages_tag_dialog_sends_is_taken(served, field):
    """The chosen samples by their ids, or a Select All by its token with the few that were taken out of it again."""

    async def scenario(server):
        await select(server.database, {1, 2, 21, 31})
        payloads: list[tuple[dict[str, Any], set[int]]] = [
            ({'sample_ids': [1, 31]}, {1, 31}),
            ({'selection_token': TOKEN, 'excluded_ids': []}, {1, 2, 21, 31}),
            ({'selection_token': TOKEN, 'excluded_ids': [2, 31]}, {1, 21}),
        ]
        for number, (payload, selected) in enumerate(payloads):
            before, tag = await server.stored(), f'tag {number}'
            body = {**payload, 'add_tags': [tag], 'remove_tags': [], 'field_name': field}
            answer = await server.post('/datasets/1/samples/bulk-tag', body)
            assert answer.status in (200, 202), (body, answer)
            result = answer.body if answer.status == 200 else (await server.run_the_job())['result']
            assert result['updated_count'] == len(selected), (body, result)
            assert change(before, await server.stored()).samples == selected, body

    served(scenario, mirror=field != 'tags')


# --- Rule 7: the delete's words, and what a job does and counts ---

LACKS = 'The filter is not complete, so nothing is deleted. '
COMPLETE_IT = '. Complete the condition or take it out; to delete every sample of the dataset, send the filter {}'
DELETE_SAYS: dict[str, tuple[dict[str, Any], int, str]] = {
    'a condition without a value': (
        {'filters': UNFINISHED},
        400,
        f"{LACKS}The condition 'score <' has no value. To ask whether a sample has a value for a field, use exists or "
        f'not_exists{COMPLETE_IT}',
    ),
    'an empty text': (
        {'filters': both(IMAGES, score('>=', ''))},
        400,
        f"{LACKS}The condition 'score >=' has an empty text for its value{COMPLETE_IT}",
    ),
    'an empty group': ({'filters': both()}, 400, f'{LACKS}A group of conditions (AND) is empty{COMPLETE_IT}'),
    'an empty exclusion': (
        {'filters': negated(NO_IDS)},
        400,
        f"{LACKS}The condition 'id in' has an empty list, turned around by a NOT: it leaves nothing out{COMPLETE_IT}",
    ),
    'a null in a list': (
        {'filters': leaf('farm', 'in', ['north', None])},
        400,
        f"{LACKS}The condition 'farm in' has an empty value (null) in its list. To ask whether a sample has a value "
        f'for a field, use exists or not_exists{COMPLETE_IT}',
    ),
    'a filters that is no list': (
        {'filters': {'logic': 'AND', 'filters': None}},
        400,
        "Invalid filter node: 'filters' must be a list of conditions",
    ),
    'a dead selection': ({'filters': negated(selection('never-made'))}, *EXPIRED),
    'no target': ({}, 400, 'Provide sample_ids, selection_token, or filters ({} for all samples)'),
}


@postgres
@pytest.mark.parametrize('form', DELETE_SAYS)
def test_7_a_delete_is_refused_in_the_words_it_was(served, form):
    async def scenario(server):
        request, status, said = DELETE_SAYS[form]
        answer = await refused(server, 'delete', request)
        assert (answer.status, answer.said) == (status, said)

    served(scenario)


@postgres
def test_7_a_job_that_decides_once_changes_what_matched_when_it_decided(served, monkeypatch):
    """Take the tag from the images that have it and from the objects whose image has it, one sample a unit: an image
    that has lost its tag still counts for its objects."""

    async def scenario(server):
        monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 1)
        await server.database.execute("UPDATE samples SET tags = '{x}' WHERE id IN (1, 3, 11, 12, 21, 31)")
        tagged = leaf('tags', 'in', ['x'])
        whose_image = leaf('_crossgrain', 'parent_matches', both(tagged))
        before = await server.stored()
        body = {'filters': both(both(IMAGES, tagged), whose_image, logic='OR'), 'remove_tags': ['x'], 'add_tags': []}
        answer = await server.post('/datasets/1/samples/bulk-tag', body)
        assert answer.status == 202, answer
        job = await server.run_the_job()
        assert (job['state'], job['result']['updated_count']) == ('succeeded', 5), job
        assert change(before, await server.stored()) == due('tag', {1, 3, 11, 12, 31})

    served(scenario)


@postgres
def test_7_a_job_counts_what_it_changed(served):
    """A sample that has the tag already isn't counted; a set counts every sample it wrote; a delete counts the samples
    it was asked for, and apart from them the objects that went with their images; and the vectors that were there."""

    async def scenario(server):
        database = server.database
        await database.execute("UPDATE samples SET tags = '{done}' WHERE id = 1")
        await database.execute('DELETE FROM embeddings WHERE sample_id = 2')
        for operation, counted in (
            ('tag', {'updated_count': 2, 'message': 'Updated tags for 2 samples'}),
            ('set', {'updated_count': 3, 'message': 'Updated metadata for 3 samples'}),
            ('vectors', {'deleted': 2}),
            ('delete', {'deleted_count': 3, 'objects_deleted': 4}),
        ):
            _, result = await done(server, operation, {'filters': CORN})
            assert result == counted, operation

    served(scenario)
