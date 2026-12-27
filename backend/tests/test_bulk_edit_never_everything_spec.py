"""A bulk edit is never a silent everything (contract g51a): what a bulk edit by a filter is refused for.

Written from the contract and from what the release before does, not from the change. A condition without a value is
read as no condition, so a bulk tag by a threshold that came out empty tagged every sample and said it had succeeded.
The rules here, by their numbers there:

1. For every write by a filter the filter must be complete, by the rule a delete has: a tag, a set, the deleting of a
   field's vectors, and each of them on a mirror's own (`@local.`) fields. Refused with 400, nothing changed, no job
   queued. `{}`, and a view without a filter, mean every sample; `in []` by itself means none; a filter that is true
   of every sample by its data is complete.
6. The refusal names what is incomplete, says that nothing is changed (for vectors: deleted) and what to write instead.
0. Three ordinary scripts are refused by this, by decision: an empty exclusion, `F('farm') != None` for "has a value",
   and a saved view with a card that was never filled in. Each is written here with the SDK's own filter objects.

(A mirror's tag edit to its primary: test_bulk_edit_to_a_primary_spec.py. The keys beside a filter:
test_bulk_edit_known_keys_spec.py. A job an earlier release queued: test_bulk_edit_older_jobs_spec.py. Select-All
tokens, the page's requests and the list of every route that takes a filter: test_bulk_edit_routes_spec.py.)

Every case is a request over HTTP to the app, its job run to its end in a runner's slot, and the samples compared with
what they were. A request that is to be refused and isn't fails its test with what its job then changed.
"""

import asyncio
import json
import os
import re
from typing import Any, NamedTuple

import httpx
import pytest
import requests
from fridge import Dataset, F
from fridge.core import client as client_module
from fridge.core.client import Client

from backend import bulk_jobs, main
from backend import database as database_module
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_access_rule_spec import ADMIN, World
from backend.tests.test_bulk_delete_by_rows_spec import CORN, IMAGES, both, insert
from backend.tests.test_bulk_never_silent_everything_spec import (
    ACCEPTED,
    COMPLETE,
    EVERY,
    INCOMPLETE,
    NO_IDS,
    NO_VALUES,
    NOT_FINITE,
    NOTE,
    ON_IMAGES,
    ON_OBJECTS,
    TAKE_NO_VALUE,
    UNFINISHED,
    VECTORS,
    WITHOUT_A_DISTANCE,
    everything_a_condition_names,
    leaf,
    negated,
    on_this_layout,
    run_to_the_end,
    score,
    select,
    selection,
)
from backend.tests.test_protected_metadata_keys_spec import AsgiAdapter

registry_database = registry_helpers.registry_database
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
CEILING_SECONDS = 120  # a ceiling on a test, to fail clearly

# --- The app, asked over HTTP ---


class Answer(NamedTuple):
    status: int
    body: Any

    @property
    def said(self) -> str:
        """The refusal's words: one sentence for a person, never a list of errors."""
        detail = self.body.get('detail') if isinstance(self.body, dict) else None
        assert isinstance(detail, str), f'the refusal has no sentence: {self}'
        return detail


class Stored(NamedTuple):
    samples: dict[int, tuple]  # id: (tags, metadata, a mirror's own tags, its own metadata)
    vectors: set[int]
    fields: set[str]


class Change(NamedTuple):
    """What a request changed: the samples that are gone or not what they were, and those whose vector alone went."""

    samples: set[int]
    vectors: set[int]


# The route of each bulk write, after /datasets/{id}, and what it asks for beside its target. The marks are what a
# test's edits leave on a sample. `own ...`: a mirror's own fields, which its primary never sees.
def edit(operation: str, mark: str) -> tuple[str, dict[str, Any]]:
    asked: dict[str, tuple[str, dict[str, Any]]] = {
        'tag': ('/samples/bulk-tag', {'add_tags': [mark]}),
        'set': ('/samples/bulk-set', {'metadata': {mark: True}}),
        'delete': ('/samples/bulk-delete', {}),
        'vectors': (f'/embeddings/{VECTORS}/delete', {}),
        'own tag': ('/samples/bulk-tag', {'add_tags': [mark], 'field_name': '@local.tags'}),
        'own set': ('/samples/bulk-set', {'metadata': {f'@local.{mark}': True}}),
        'own vectors': (f'/embeddings/{VECTORS}/delete', {}),
    }
    return asked[operation]


COUNTS = {'delete': 'deleted_count', 'vectors': 'deleted', 'own vectors': 'deleted'}  # else 'updated_count'
EDITS = ('tag', 'set', 'vectors')
OWN = ('own tag', 'own set', 'own vectors')


class Server:
    """The app on the test's database, its requests signed in as an administrator."""

    def __init__(self, world: World):
        self.world = world
        self.database, self.client, self.token = world.database, world.client, world.tokens[ADMIN]

    async def post(self, path: str, body: Any, **headers: str) -> Answer:
        """The body is written as Python writes it, NaN and Infinity included (the SDK's client refuses them)."""
        response = await self.client.post(
            f'/api{path}',
            content=json.dumps(body),
            headers={'Authorization': f'Bearer {self.token}', 'Content-Type': 'application/json', **headers},
        )
        return Answer(response.status_code, response.json())

    async def ask(self, operation: str, target: dict[str, Any], *, dataset: int = 1, mark: str = 'done') -> Answer:
        path, asked = edit(operation, mark)
        if target.get('updates') is not None:
            asked = {}  # each item brings its sample's own values
        return await self.post(f'/datasets/{dataset}{path}', {**asked, **target})

    async def stored(self, dataset: int = 1) -> Stored:
        rows = await self.database.fetch(
            'SELECT id, tags, metadata, local_tags, local_metadata FROM samples WHERE dataset_id = $1',
            dataset,
        )
        vectors = await self.database.fetch('SELECT sample_id FROM embeddings WHERE dataset_id = $1', dataset)
        fields = await self.database.fetch('SELECT field_name FROM dataset_fields WHERE dataset_id = $1', dataset)
        return Stored(
            {row['id']: (row['tags'], row['metadata'], row['local_tags'], row['local_metadata']) for row in rows},
            {row['sample_id'] for row in vectors},
            {row['field_name'] for row in fields},
        )

    async def queued(self) -> tuple[int, int]:
        """How many bulk jobs there are, and how many selections they pin."""
        return (
            await self.database.fetchval('SELECT count(*) FROM jobs WHERE kind = $1', bulk_jobs.KIND),
            await self.database.fetchval('SELECT count(*) FROM bulk_selection_pins'),
        )

    async def run_the_job(self) -> dict[str, Any]:
        return await run_to_the_end(self.database, bulk_jobs.KIND, bulk_jobs.handler)

    async def give_vectors(self) -> None:
        """Every sample of dataset 1 has a vector (again)."""
        await self.database.execute(
            'INSERT INTO embeddings (dataset_id, sample_id, field_name, vector) '
            "SELECT dataset_id, id, $1, '[1,2,3]'::vector FROM samples WHERE dataset_id = 1 ON CONFLICT DO NOTHING",
            VECTORS,
        )


def change(before: Stored, after: Stored) -> Change:
    samples = {key for key, row in before.samples.items() if after.samples.get(key) != row}
    return Change(samples, before.vectors - after.vectors - (before.samples.keys() - after.samples.keys()))


def due(operation: str, selected: set[int]) -> Change:
    """What a request changes when these samples are its target: a deleted image takes its objects with it."""
    if operation.endswith('vectors'):
        return Change(set(), selected)
    objects = {key for key, (image, _) in ON_OBJECTS.items() if image in selected} if operation == 'delete' else set()
    return Change(selected | objects, set())


async def done(server: Server, operation: str, target: dict[str, Any], **where: Any) -> tuple[Change, dict[str, Any]]:
    """A request that is to be accepted, carried out to its end: what it changed, and what it says it did."""
    dataset = where.get('dataset', 1)
    before = await server.stored(dataset)
    answer = await server.ask(operation, target, **where)
    assert answer.status in (200, 202), (operation, target, answer)
    result = answer.body
    if answer.status == 202:
        job = await server.run_the_job()
        assert job['state'] == 'succeeded', (operation, target, job['error'])
        result = job['result']
    return change(before, await server.stored(dataset)), result


async def refused(server: Server, operation: str, target: dict[str, Any], *, dataset: int = 1) -> Answer:
    """The answer to a request that is to be refused, and nothing left behind by it: no job, no pin, no new field, no
    change. One that is accepted fails the test with what it changed."""
    before, queued = await server.stored(dataset), await server.queued()
    answer = await server.ask(operation, target, dataset=dataset)
    if answer.status < 400:
        job = await server.run_the_job() if answer.status == 202 else None
        changed = change(before, await server.stored(dataset))
        ran = f'its job is {job["state"]} with {job["result"]}' if job else f'it says {answer.body}'
        pytest.fail(
            f'the {operation} was accepted ({answer.status}); {ran}: of {len(before.samples)} samples it changed '
            f'{sorted(changed.samples)}, and took the vectors alone of {sorted(changed.vectors)}',
        )
    assert await server.queued() == queued, 'a refused request left a job or a pin'
    assert await server.stored(dataset) == before, 'a refused request changed something'
    return answer


@pytest.fixture
def served(registry_database, monkeypatch):
    """served(scenario) runs `scenario(server)` on eight samples of dataset 1, each with a vector: images 1 to 4 (three
    of corn) and the objects 11, 12, 21 and 31 on them. With `mirror` the dataset is a mirror that follows its primary,
    and the vectors are its own."""

    def run(scenario, *, mirror: bool = False, ceiling: float = CEILING_SECONDS):
        async def with_app(database):
            await insert(
                database,
                {key: {**metadata, **NOTE} for key, metadata in ON_IMAGES.items()},
                {key: (image, {**metadata, **NOTE}) for key, (image, metadata) in ON_OBJECTS.items()},
            )
            monkeypatch.setattr(database_module.db, 'pool', database.pool)
            transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
                world = World(database, client)
                await world.user(ADMIN, 'admin')
                server = Server(world)
                await server.give_vectors()
                if mirror:
                    await database.execute(
                        'INSERT INTO mirrors (dataset_id, origin_dataset_id, feed_cursor, state) '
                        "VALUES (1, 7, 0, 'following')",
                    )
                    await database.execute("UPDATE dataset_fields SET owner = 'primary' WHERE dataset_id = 1")
                await asyncio.wait_for(scenario(server), ceiling)

        registry_database(with_app)

    return run


# --- What a refusal says (rule 6) ---


def words(*condition: str) -> list[str]:
    """Patterns for the parts of a condition: `id` and `in` are parts of words, so a name stands by itself."""
    return [rf'(?<!\w){re.escape(name)}(?!\w)' if name[0].isalpha() else re.escape(name) for name in condition]


NOTHING_CHANGED, NOTHING_DELETED = (rf'nothing (is|was|has been) {done}' for done in ('changed', 'deleted'))
HAS_A_VALUE = r'(?<!\w)exists(?!\w).*not_exists|not_exists.*(?<!\w)exists(?!\w)'
SHOWN_BY_THE_SDK = 500  # the characters of a refusal a script sees (python/fridge/core/client.py, _raise_for_status)
LEFT_OUT = r'exclu.*(?<!\w)out(?!\w)|(?<!\w)(leave|take|drop) .*exclu|without .*exclu'


def lacks(said: str, operation: str, condition: tuple[str, ...], *more: str) -> list[str]:
    """What the refusal of an incomplete filter does not say: the condition's name, that nothing is done, how to ask for
    every sample, and `more`, all of it in the 500 characters the SDK shows of a refusal."""
    nothing = NOTHING_DELETED if operation in COUNTS else NOTHING_CHANGED
    wanted = [*words(*condition), nothing, re.escape('{}'), *more]
    return [
        *(pattern for pattern in wanted if not re.search(pattern, said, re.IGNORECASE | re.DOTALL)),
        *([f'it in {SHOWN_BY_THE_SDK} characters but in {len(said)}'] if len(said) > SHOWN_BY_THE_SDK else []),
    ]


# --- Rule 1: an incomplete filter is refused ---


class Shape(NamedTuple):
    filters: dict[str, Any]
    condition: tuple[str, ...]  # what the refusal names it by: the field and the operator, or that it is a group
    instead: tuple[str, ...] = ()  # what else it says for an edit


SHAPES = {
    'a condition without a value': Shape(UNFINISHED, ('score', '<')),
    'a range of the empty text': Shape(score('>=', ''), ('score', '>=')),
    'one AND a complete one': Shape(both(CORN, UNFINISHED), ('score', '<')),
    'one OR a complete one': Shape(both(CORN, UNFINISHED, logic='OR'), ('score', '<')),
    'unequal to null': Shape(leaf('farm', '!=', None), ('farm', '!='), (HAS_A_VALUE,)),
    'an empty group': Shape(both(), ('group',)),
    'an empty exclusion': Shape(negated(NO_IDS), ('id', 'in'), (LEFT_OUT,)),
    'not in an empty list': Shape(leaf('id', 'not in', []), ('id', 'not in'), (LEFT_OUT,)),
    'a NOT of a selection with an empty token': Shape(negated(selection('')), ('id', 'in_selection')),
}


@pytest.mark.parametrize('form', SHAPES)
@pytest.mark.parametrize('operation', [*EDITS, *OWN])
def test_1_an_edit_by_an_incomplete_filter_is_refused(served, operation, form):
    """400, in words that name what is incomplete, say that nothing is changed and what to write instead."""

    async def scenario(server):
        shape = SHAPES[form]
        answer = await refused(server, operation, {'filters': shape.filters})
        assert answer.status == 400, answer
        instead = () if operation.endswith('vectors') and LEFT_OUT in shape.instead else shape.instead
        assert lacks(answer.said, operation, shape.condition, *instead) == [], answer

    served(scenario, mirror=operation in OWN)


def every_incomplete_request() -> dict[str, tuple[dict[str, Any], tuple[str, ...]]]:
    """Every request a delete is refused for because its filter is not complete, and the names in its refusal: the
    ones written out for the delete's rule, and each operator of the filter compiler without its value."""
    found: dict[str, tuple[dict[str, Any], tuple[str, ...]]] = {
        form: (incomplete.request, incomplete.condition or ()) for form, incomplete in INCOMPLETE.items()
    }
    found |= {form: ({'filters': node}, condition) for form, (node, condition) in NOT_FINITE.items()}
    found |= {
        f'near a point, its distance {form}': ({'filters': node}, ('location', 'geo_near'))
        for form, node in WITHOUT_A_DISTANCE.items()
    }
    for operator in sorted(COMPLETE.keys() - TAKE_NO_VALUE.keys()):
        missing = {'field': COMPLETE[operator][0]['field'], 'operator': operator}
        nodes = [missing, *({**missing, 'value': value} for value in (None, *NO_VALUES.get(operator, [])))]
        found |= {json.dumps(node): ({'filters': on_this_layout(node)}, ()) for node in nodes}
    return found


@pytest.mark.parametrize('operation', ['delete', *EDITS, *OWN])
def test_1_an_edit_is_refused_for_every_filter_a_delete_is_refused_for(served, operation):
    """One rule for all. The delete itself is asked too: it is what the others are measured by."""

    async def scenario(server):
        await everything_a_condition_names(server.database)
        await select(server.database, {4, 11})
        before = await server.stored()
        asked = every_incomplete_request()
        otherwise = {}
        for form, (request, condition) in asked.items():
            answer = await server.ask(operation, request)
            if answer.status != 400:
                otherwise[form] = f'answered {answer.status}'
            elif missing := lacks(answer.said, operation, condition):
                otherwise[form] = f'does not say {missing}: {answer.said}'
        assert not otherwise, f'{len(otherwise)} of {len(asked)}: {dict(list(otherwise.items())[:6])}'
        assert await server.queued() == (0, 0)
        assert await server.stored() == before

    served(scenario, mirror=operation in OWN)


# --- Rule 1: what still works ---


@pytest.mark.parametrize('operation', EDITS)
def test_1_a_complete_condition_of_every_operator_is_accepted(served, operation):
    """By itself and under a NOT. Nothing is said here of what it changes."""

    async def scenario(server):
        await everything_a_condition_names(server.database)
        nodes = [on_this_layout(node) for conditions in COMPLETE.values() for node in conditions]
        for operator, field in TAKE_NO_VALUE.items():
            nodes += [leaf(field, operator, None), {'field': field, 'operator': operator}]
        turned_down = {}
        for node in nodes:
            for filters in (node, negated(node)):
                answer = await server.ask(operation, {'filters': filters})
                if answer.status != 202:
                    turned_down[json.dumps(filters)] = answer
        assert turned_down == {}

    served(scenario)


WORKS: dict[str, tuple[dict[str, Any], set[int]]] = {
    **ACCEPTED,
    'in a live selection': ({'filters': selection()}, {4, 11}),
    'NOT in a live selection': ({'filters': both(IMAGES, negated(selection()))}, {1, 2, 3}),
}


@pytest.mark.parametrize('operation', [*EDITS, *OWN])
def test_1_a_complete_filter_changes_exactly_what_it_selects(served, operation):
    """`{}` is every sample, `in []` none, a filter true of every sample by its data every one; and a live selection,
    lists of ids, and the empty text where it is a value. Each request leaves a mark of its own."""

    async def scenario(server):
        await select(server.database, {4, 11})
        wrong = {}
        for number, (form, (target, selected)) in enumerate(WORKS.items()):
            changed, result = await done(server, operation, target, mark=f'mark_{number}')
            expected, count = due(operation, selected), result.get(COUNTS.get(operation, 'updated_count'))
            if (changed, count) != (expected, len(selected)):
                wrong[form] = f'changed {changed}, not {expected}; it says {count}'
            await server.give_vectors()
        assert wrong == {}

    served(scenario, mirror=operation in OWN)


# --- Section 0: the three ordinary scripts, by the SDK ---


async def dataset_of(server: Server, monkeypatch) -> Dataset:
    """Dataset 1 as a script opens it, signed in as the administrator, its requests served by the app. Every call of the
    SDK runs in a thread of its own: the app answers it from this one."""
    client = Client('http://test/api', api_token=server.token)
    client.session.mount('http://test', AsgiAdapter(asyncio.get_running_loop(), server.client))
    monkeypatch.setattr(client_module, '_client', client)
    return await asyncio.to_thread(Dataset.from_id, 1)


# A card of the page for a number field, chosen but never filled in (frontend/components/filter-stage-editor.tsx: a new
# rule's value is '', and choosing an operator keeps it), and the view saved with it (ViewManager.tsx: the stages, and
# their filters as one AND).
UNFILLED = both(score('>=', ''))
FILLED = both(score('>=', 3))


async def save_view(server: Server, name: str, *cards: dict[str, Any]) -> None:
    stages = [{'type': 'filter', 'description': 'score ≥ ', 'filter': card} for card in cards]
    content = {'filters': both(*cards), 'viewStages': stages}
    saved = await server.post('/datasets/1/views', {'name': name, 'content': content})
    assert saved.status in (200, 201), saved


class Script(NamedTuple):
    view: Any  # of a dataset, the samples the script edits
    condition: tuple[str, ...]
    instead: tuple[str, ...]
    corrected: Any  # as the refusal's sentence says to write it
    selected: set[int]  # and what that selects


SCRIPTS = {
    'a threshold that came out empty': Script(
        lambda ds: ds.filter(score__lt=None),
        ('score', '<'),
        (),
        lambda ds: ds.filter(score__lt=3),
        {1, 2},
    ),
    'an empty exclusion': Script(
        lambda ds: ds.samples.all().exclude(F('id').is_in([])),
        ('id', 'in'),
        (LEFT_OUT,),
        lambda ds: ds.samples.all(),
        EVERY,
    ),
    'an empty exclusion from a filtered view': Script(
        lambda ds: ds.filter(crop='corn').exclude(F('id').is_in([])),
        ('id', 'in'),
        (LEFT_OUT,),
        lambda ds: ds.filter(crop='corn'),
        {1, 2, 3},
    ),
    '!= None for "has a value"': Script(
        lambda ds: ds.filter(F('farm') != None),  # noqa: E711  # the script as people write it
        ('farm', '!='),
        (HAS_A_VALUE,),
        lambda ds: ds.filter(F('farm').exists()),
        {1, 2, 3, 4},
    ),
    'a saved view with an unfilled card': Script(
        lambda ds: ds.load_view('unfilled'),
        ('score', '>='),
        (),
        lambda ds: ds.load_view('filled'),
        {3, 4, *ON_OBJECTS},
    ),
    'a saved view with a card and an unfilled one': Script(
        lambda ds: ds.load_view('corn and unfilled'),
        ('score', '>='),
        (),
        lambda ds: ds.load_view('corn and filled'),
        {3},
    ),
}
VIEW_EDITS = {
    'tag_samples': ('tag', lambda view: view.tag_samples(['done'], wait=False)),
    'untag_samples': ('tag', lambda view: view.untag_samples(['old'], wait=False)),
    'set_values': ('set', lambda view: view.set_values('done', True, wait=False)),
    'delete_embeddings': ('vectors', lambda view: view.delete_embeddings(VECTORS, wait=False)),
}


async def saved_views(server: Server) -> None:
    await save_view(server, 'unfilled', UNFILLED)
    await save_view(server, 'filled', FILLED)
    await save_view(server, 'corn and unfilled', both(CORN), UNFILLED)
    await save_view(server, 'corn and filled', both(CORN), FILLED)
    await server.database.execute("UPDATE samples SET tags = '{old}'")


@pytest.mark.parametrize('call', VIEW_EDITS)
@pytest.mark.parametrize('script', SCRIPTS)
def test_0_an_ordinary_script_by_an_incomplete_filter_is_refused(served, monkeypatch, script, call):
    """The error a script gets says what to write instead."""

    async def scenario(server):
        await saved_views(server)
        dataset, before = await dataset_of(server, monkeypatch), await server.stored()
        view, condition, instead, *_ = SCRIPTS[script]
        operation, edited = VIEW_EDITS[call]
        try:
            await asyncio.to_thread(lambda: edited(view(dataset)))
        except requests.HTTPError as error:
            refusal = error
        else:
            job = await server.run_the_job()
            changed = change(before, await server.stored())
            pytest.fail(f'{script}, {call}: accepted; its job is {job["state"]} with {job["result"]}: {changed}')
        assert refusal.response is not None and refusal.response.status_code == 400, refusal
        if operation == 'vectors':
            instead = tuple(pattern for pattern in instead if pattern != LEFT_OUT)
        said = str(refusal).split(': ', 1)[1]  # after the status and the address
        assert lacks(said, operation, condition, *instead) == [], refusal
        assert await server.queued() == (0, 0)
        assert await server.stored() == before

    served(scenario)


@pytest.mark.parametrize('call', ['tag_samples', 'set_values'])
@pytest.mark.parametrize('script', SCRIPTS)
def test_0_what_the_refusal_says_to_write_instead_does_what_was_meant(served, monkeypatch, script, call):
    async def scenario(server):
        await saved_views(server)
        dataset, before = await dataset_of(server, monkeypatch), await server.stored()
        operation, edited = VIEW_EDITS[call]
        await asyncio.to_thread(lambda: edited(SCRIPTS[script].corrected(dataset)))
        job = await server.run_the_job()
        assert job['state'] == 'succeeded', job['error']
        assert change(before, await server.stored()) == due(operation, SCRIPTS[script].selected)

    served(scenario)


NOTHING_TO_DO = {
    'every sample of a view without a filter': (lambda ds: ds.samples.all(), EVERY),
    'none of an empty list': (lambda ds: ds.filter(F('id').is_in([])), set()),
    'none of an empty list of values': (lambda ds: ds.filter(F('crop').is_in([])), set()),
}


@pytest.mark.parametrize('what', NOTHING_TO_DO)
def test_1_a_script_that_means_every_sample_or_none_works_as_it_did(served, monkeypatch, what):
    async def scenario(server):
        dataset, before = await dataset_of(server, monkeypatch), await server.stored()
        view, selected = NOTHING_TO_DO[what]
        await asyncio.to_thread(lambda: view(dataset).tag_samples(['done'], wait=False))
        job = await server.run_the_job()
        assert (job['state'], job['result']['updated_count']) == ('succeeded', len(selected)), job
        assert change(before, await server.stored()) == due('tag', selected)

    served(scenario)
