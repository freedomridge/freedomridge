"""A bulk write keeps to every key it is sent (contract g51a, rules 4 and 4b).

Written from the contract and from what the release before does, not from the change. The rules here, by their numbers
there:

4. A key the server knows is honoured, in the request and as a job alike, for a tag, a set, a delete and the deleting
   of a field's vectors: `excluded_ids` beside ids, beside a selection's token and beside a filter; `sample_ids` beside
   a token narrow it; and `updates` for two samples with one of them excluded changes the other only. A token that is
   the empty text is never "no token": it is refused with 400 beside a filter, beside ids and by itself. `null` is "no
   token": the SDK writes the key into its bodies whether or not a token was given.
4b. These four routes refuse a key they do not take, with 400 and a sentence that names the key and the keys the
   request does take: `excluded_id`, one letter away from the key that spares a sample, deleted it. So is a key of the
   script's own inside an item of `updates`.

Not tested here: `sample_ids`, `metadata` or `remove_metadata_keys` beside `updates`, which this piece leaves as they
are; and what a key that isn't taken is answered where the request is refused for something else too.

Every case is a request over HTTP to the app, its job run to its end where it has one, and the samples compared with
what they were (the samples are test_bulk_edit_never_everything_spec.py's).
"""

import asyncio
import json
import os
import re
from typing import Any

import pytest

from backend.tests import test_bulk_edit_never_everything_spec as edits
from backend.tests.test_bulk_delete_by_rows_spec import CORN
from backend.tests.test_bulk_edit_never_everything_spec import (
    COUNTS,
    OWN,
    SHOWN_BY_THE_SDK,
    change,
    dataset_of,
    done,
    due,
    refused,
    words,
)
from backend.tests.test_bulk_never_silent_everything_spec import EVERY, TOKEN, VECTORS, leaf, select
from backend.tests.test_protected_metadata_keys_spec import AsgiAdapter

registry_database = edits.registry_database
served = edits.served
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
CHOSEN = {1, 2, 21}  # the live selection's: two images of corn and an object of the second
WRITES = ('tag', 'set', 'delete', 'vectors')

# --- Rule 4: the keys it knows ---

# Each target, and the samples that are left of it when every key counts. No excluded id is an object of a sample that
# stays in the target: a deleted image takes its objects with it.
TARGETS: dict[str, tuple[dict[str, Any], set[int]]] = {
    'excluded beside ids': ({'sample_ids': [1, 2, 4], 'excluded_ids': [2]}, {1, 4}),
    'every id excluded': ({'sample_ids': [1, 2], 'excluded_ids': [2, 1]}, set()),
    'excluded beside a token': ({'selection_token': TOKEN, 'excluded_ids': [1]}, {2, 21}),
    'excluded beside a filter': ({'filters': CORN, 'excluded_ids': [2]}, {1, 3}),
    'excluded beside {}': ({'filters': {}, 'excluded_ids': [4]}, EVERY - {4}),
    'excluded beside a filter of ids': ({'filters': leaf('id', 'in', [1, 4]), 'excluded_ids': [4]}, {1}),
    'ids beside a token': ({'sample_ids': [1, 4], 'selection_token': TOKEN}, {1}),
    'ids beside a token, none of them its own': ({'sample_ids': [3, 4], 'selection_token': TOKEN}, set()),
    'ids beside a token, one excluded': (
        {'sample_ids': [1, 2, 4], 'selection_token': TOKEN, 'excluded_ids': [2]},
        {1},
    ),
    'ids beside a filter': ({'sample_ids': [1, 4], 'filters': CORN}, {1}),
    'a token beside a filter': ({'selection_token': TOKEN, 'filters': CORN}, {1, 2}),
    'all of them': (
        {'sample_ids': [1, 2, 3, 4], 'selection_token': TOKEN, 'filters': CORN, 'excluded_ids': [2]},
        {1},
    ),
}
WAYS = [
    *[(operation, way) for operation in ('tag', 'set') for way in ('in the request', 'as a job')],
    *[(operation, 'as a job') for operation in ('delete', 'vectors')],
    *[(operation, way) for operation in ('own tag', 'own set') for way in ('in the request', 'as a job')],
]


def sent(target: dict[str, Any], way: str) -> dict[str, Any]:
    """`in the request`: as it is sent without asking for a job (a token or a filter may make one all the same)."""
    return {**target, 'background': True} if way == 'as a job' else target


@pytest.mark.parametrize('form', TARGETS)
@pytest.mark.parametrize(('operation', 'way'), WAYS)
def test_4_every_key_of_a_target_counts(served, operation, way, form):
    """The samples that stay in the target change, no other, and the answer (or the job) counts them."""

    async def scenario(server):
        await select(server.database, CHOSEN)
        target, left = TARGETS[form]
        changed, result = await done(server, operation, sent(target, way))
        assert changed == due(operation, left), f'it says {result}'
        assert result[COUNTS.get(operation, 'updated_count')] == len(left), result

    served(scenario, mirror=operation in OWN)


BESIDE: dict[str, dict[str, Any]] = {
    'a filter': {'filters': CORN},
    '{}': {'filters': {}},
    'ids': {'sample_ids': [1, 2]},
    'nothing': {},
}


@pytest.mark.parametrize('beside', BESIDE)
@pytest.mark.parametrize('operation', [*WRITES, *OWN])
def test_4_an_empty_token_is_refused_beside_anything(served, operation, beside):
    """A script whose Select-All came back without a token: what else is in the request would be another target."""

    async def scenario(server):
        answer = await refused(server, operation, {**BESIDE[beside], 'selection_token': ''})
        assert answer.status == 400, answer
        assert 'selection' in answer.said, answer

    served(scenario, mirror=operation in OWN)


@pytest.mark.parametrize('operation', ['set', 'own set'])
def test_4_an_empty_token_beside_each_samples_own_values_is_refused(served, operation):
    async def scenario(server):
        name = 'uniqueness' if operation == 'set' else '@local.uniqueness'
        updates = [{'sample_id': 1, 'metadata': {name: 0.1}}]
        answer = await refused(server, operation, {'updates': updates, 'selection_token': ''})
        assert answer.status == 400 and 'selection' in answer.said, answer

    served(scenario, mirror=operation in OWN)


NO_TOKEN: dict[str, tuple[dict[str, Any], set[int]]] = {
    'ids': ({'sample_ids': [1, 21], 'filters': None}, {1, 21}),
    'a filter': ({'sample_ids': [], 'filters': CORN}, {1, 2, 3}),
    '{}': ({'sample_ids': [], 'filters': {}}, EVERY),
    'a filter of no ids': ({'sample_ids': [], 'filters': leaf('id', 'in', [])}, set()),
}


@pytest.mark.parametrize('beside', NO_TOKEN)
@pytest.mark.parametrize('operation', [*WRITES, *OWN])
def test_4_a_null_token_is_no_token(served, operation, beside):
    """As the SDK sends it with every call that has none."""

    async def scenario(server):
        target, selected = NO_TOKEN[beside]
        changed, result = await done(server, operation, {**target, 'selection_token': None, 'excluded_ids': []})
        assert changed == due(operation, selected), f'it says {result}'
        assert result[COUNTS.get(operation, 'updated_count')] == len(selected), result

    served(scenario, mirror=operation in OWN)


@pytest.mark.parametrize('operation', [*WRITES, *OWN])
def test_4_a_null_token_by_itself_is_answered_as_a_request_without_one(served, operation):
    """A request that names no sample at all: whatever it is answered, nothing is changed."""

    async def scenario(server):
        before = await server.stored()
        without, with_null = await server.ask(operation, {}), await server.ask(operation, {'selection_token': None})
        assert with_null == without
        assert await server.stored() == before and await server.queued() == (0, 0)

    served(scenario, mirror=operation in OWN)


@pytest.mark.parametrize('way', ['in the request', 'as a job'])
@pytest.mark.parametrize('operation', ['set', 'own set'])
def test_4_each_samples_own_values_leave_an_excluded_sample_as_it_is(served, operation, way):
    async def scenario(server):
        name = 'uniqueness' if operation == 'set' else '@local.uniqueness'
        updates = [{'sample_id': key, 'metadata': {name: key / 10}} for key in (1, 2)]
        before = await server.stored()
        changed, result = await done(server, operation, sent({'updates': updates, 'excluded_ids': [2]}, way))
        assert changed == due(operation, {1}), f'it says {result}'
        assert result['updated_count'] == 1, result
        values = (await server.stored()).samples[1][1 if operation == 'set' else 3]
        assert values == {**(before.samples[1][1 if operation == 'set' else 3] or {}), 'uniqueness': 0.1}

    served(scenario, mirror=operation in OWN)


# --- Rule 4b: a key it does not take ---

TARGET_KEYS = ('sample_ids', 'selection_token', 'excluded_ids', 'filters', 'background')
KEYS = {
    'tag': (*TARGET_KEYS, 'add_tags', 'remove_tags', 'field_name'),
    'set': (*TARGET_KEYS, 'metadata', 'remove_metadata_keys', 'updates'),
    'delete': TARGET_KEYS,
    'vectors': TARGET_KEYS,
}
NOT_TAKEN: dict[str, tuple[dict[str, Any], str]] = {
    'excluded_id beside a filter': ({'filters': {}, 'excluded_id': [1]}, 'excluded_id'),
    'excluded_id beside ids': ({'sample_ids': [1, 2], 'excluded_id': [1]}, 'excluded_id'),
    'excluded_id beside a token': ({'selection_token': TOKEN, 'excluded_id': [1]}, 'excluded_id'),
    'dry_run': ({'filters': CORN, 'dry_run': True}, 'dry_run'),
}


def names_the_keys(said: str, key: str, taken: tuple[str, ...]) -> list[str]:
    """What the refusal does not name, of the key it refuses and the keys the request takes, in the 500 characters the
    SDK shows of a refusal."""
    named = zip((key, *taken), words(key, *taken), strict=True)
    return [name for name, pattern in named if not re.search(pattern, said[:SHOWN_BY_THE_SDK])]


@pytest.mark.parametrize('form', NOT_TAKEN)
@pytest.mark.parametrize('operation', [*WRITES, *OWN])
def test_4b_a_key_the_request_does_not_take_is_refused(served, operation, form):
    """400 with one sentence, which the page's tag dialog can show, not a list of errors."""

    async def scenario(server):
        await select(server.database, CHOSEN)
        request, key = NOT_TAKEN[form]
        answer = await refused(server, operation, request)
        assert answer.status == 400, answer
        assert names_the_keys(answer.said, key, KEYS[operation.removeprefix('own ')]) == [], answer

    served(scenario, mirror=operation in OWN)


@pytest.mark.parametrize('way', ['in the request', 'as a job'])
@pytest.mark.parametrize('operation', ['set', 'own set'])
def test_4b_a_key_of_the_scripts_own_inside_an_item_of_updates_is_refused(served, operation, way):
    """In the second item, after one that is as it should be: neither is written."""

    async def scenario(server):
        name = 'uniqueness' if operation == 'set' else '@local.uniqueness'
        updates = [
            {'sample_id': 1, 'metadata': {name: 0.1}},
            {'sample_id': 2, 'metadata': {name: 0.2}, 'weight': 3},
        ]
        answer = await refused(server, operation, sent({'updates': updates}, way))
        assert answer.status == 400, answer
        assert names_the_keys(answer.said, 'weight', ('sample_id', 'metadata')) == [], answer

    served(scenario, mirror=operation in OWN)


@pytest.mark.parametrize('operation', WRITES)
def test_4b_every_key_the_request_takes_is_taken_together(served, operation):
    """The same keys with nothing in those that are not used, as the SDK sends them."""

    async def scenario(server):
        empty: dict[str, Any] = {'selection_token': None, 'filters': None, 'excluded_ids': [], 'background': False}
        own: dict[str, dict[str, Any]] = {
            'tag': {'remove_tags': [], 'field_name': 'tags'},
            'set': {'remove_metadata_keys': [], 'updates': None},
        }
        changed, _ = await done(server, operation, {'sample_ids': [2, 31], **empty, **own.get(operation, {})})
        assert changed == due(operation, {2, 31})

    served(scenario)


# Every call of the SDK that sends one of the four requests, and what it changes: the operation and the samples.
SDK_CALLS: dict[str, tuple[Any, str, set[int]]] = {
    'tag_samples, ids': (lambda ds: ds.tag_samples([1, 21], ['a']), 'tag', {1, 21}),
    'untag_samples, ids': (lambda ds: ds.untag_samples([1, 21], ['a']), 'tag', {1, 21}),
    'tag_samples of a view': (lambda ds: ds.filter(crop='corn').tag_samples(['b'], wait=False), 'tag', {1, 2, 3}),
    'untag_samples of a view': (lambda ds: ds.filter(crop='corn').untag_samples(['b'], wait=False), 'tag', {1, 2, 3}),
    'tag_samples of a limited view': (lambda ds: ds.filter(crop='corn').limit(2).tag_samples(['c']), 'tag', {1, 2}),
    'bulk_tag_samples, a token': (
        lambda ds: ds.client.bulk_tag_samples(1, add_tags=['d'], selection_token=TOKEN, excluded_ids=[1], wait=False),
        'tag',
        {2, 21},
    ),
    'set_values, ids': (lambda ds: ds.set_values([4], 'seen', True), 'set', {4}),
    'set_values of a view': (lambda ds: ds.filter(crop='soy').set_values('again', True, wait=False), 'set', {4}),
    'set_values_per_sample': (lambda ds: ds.set_values_per_sample('rank', {1: 0.5, 31: 0.25}), 'set', {1, 31}),
    'delete_embeddings, ids': (lambda ds: ds.delete_embeddings(VECTORS, [2], wait=False), 'vectors', {2}),
    'delete_embeddings of a view': (
        lambda ds: ds.filter(crop='soy').delete_embeddings(VECTORS, wait=False),
        'vectors',
        {4},
    ),
    'delete_embedding_field': (
        lambda ds: ds.delete_embedding_field(VECTORS, wait=False),
        'vectors',
        {1, 3, 11, 12, 21, 31},
    ),
    'delete_samples, ids': (lambda ds: ds.delete_samples([4], wait=False), 'delete', {4}),
    'delete_samples of a view': (
        lambda ds: ds.filter(label='weed').delete_samples(wait=False),
        'delete',
        {11, 31},
    ),
}


class Recorder(AsgiAdapter):
    """The app answering the SDK, and the body of each bulk write the SDK sent."""

    def __init__(self, *args: Any):
        super().__init__(*args)
        self.bodies: list[dict[str, Any]] = []

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):  # type: ignore[override]
        if request.method == 'POST' and re.search(r'/samples/bulk-\w+$|/embeddings/\w+/delete$', request.url):
            self.bodies.append(json.loads(request.body))
        return super().send(request, stream=stream, timeout=timeout, verify=verify, cert=cert, proxies=proxies)


def test_4b_every_bulk_call_of_the_sdk_is_taken(served, monkeypatch):
    """One after another, on the same samples. Each body has the token's key, with null but for the one call that has a
    token."""

    async def scenario(server):
        await select(server.database, CHOSEN)
        dataset, jobs = await dataset_of(server, monkeypatch), 0
        recorder = Recorder(asyncio.get_running_loop(), server.client)
        dataset.client.session.mount('http://test', recorder)
        for call, (ask, operation, selected) in SDK_CALLS.items():
            before = await server.stored()
            await asyncio.to_thread(ask, dataset)
            queued, _ = await server.queued()
            if queued > jobs:
                job = await server.run_the_job()
                assert job['state'] == 'succeeded', (call, job['error'])
            jobs = queued
            assert change(before, await server.stored()) == due(operation, selected), call
        assert [body['selection_token'] for body in recorder.bodies] == [
            TOKEN if call == 'bulk_tag_samples, a token' else None for call in SDK_CALLS
        ]

    served(scenario)
