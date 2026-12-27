"""A mirror's tag edit to its primary changes what was asked for and nothing else (contract g51a, rules 1 and 3).

Written from the contract and from what the release before does, not from the change. On a mirror whose tags go both
ways a bulk tag edit is sent to the primary, for the same samples there. The rules here, by their numbers there:

1. By a filter it takes a complete one: 400 otherwise, and nothing is sent.
3. It keeps to every key sent: the ids, the token and the excluded ids beside a filter. A dead or unknown selection
   inside the filter is refused with 410 as everywhere, a `filters` in it that is null or no list with 400, and a token
   that is the empty text with 400, whatever is beside it. `{}` is every sample there, which is new: it takes the same
   access as any other tag edit. It is sent in pieces, and a failure part way says how many were sent.
4b. The mirror's route refuses a key it does not take; the primary's own route for a follower's tags stays open, since
   two releases may talk there.

One test database plays both parts, as in test_follower_sync.py: dataset 1 is the primary's, the sync copies it into a
mirror beside it through the real follower endpoints, and the edit is a request over HTTP to the mirror. What it
changed is read from the primary's samples, named by their ids there.
"""

import json
import os
import re
from typing import Any

import httpx
import pytest

from backend import follower_sync, main
from backend.crypto import decrypt_secret
from backend.routers import followers
from backend.tests import test_bulk_edit_never_everything_spec as edits
from backend.tests import test_follower_sync
from backend.tests.test_access_rule_spec import ADMIN, POWER
from backend.tests.test_bulk_delete_by_rows_spec import CORN, both
from backend.tests.test_bulk_edit_known_keys_spec import BESIDE, KEYS, names_the_keys
from backend.tests.test_bulk_edit_never_everything_spec import (
    SHAPES,
    Answer,
    Change,
    Server,
    change,
    every_incomplete_request,
    lacks,
)
from backend.tests.test_bulk_never_silent_everything_spec import (
    CASES,
    EVERY,
    EXPIRED,
    MALFORMED,
    NO_IDS,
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

registry_database = edits.registry_database
served = edits.served
USER = test_follower_sync.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
PRIMARY = 1


class ToThePrimary(httpx.ASGITransport):
    """What the mirror sends its primary, answered by the app, and how many samples each tag edit named. `fails_at`: the
    tag edit, counted from 1, that the primary answers 503."""

    def __init__(self) -> None:
        super().__init__(app=main.app, raise_app_exceptions=False)
        self.pieces: list[int] = []
        self.fails_at: int | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith('/tags'):
            self.pieces.append(len(json.loads(request.content)['sample_ids']))
            if len(self.pieces) == self.fails_at:
                return httpx.Response(503, json={'detail': 'The primary is restarting'}, request=request)
        return await super().handle_async_request(request)


class Mirror:
    """A mirror of dataset 1 whose tags go both ways, asked as `server` asks."""

    def __init__(self, server: Server, dataset: int, ids: dict[int, int], sent: ToThePrimary, follower: dict[str, str]):
        self.server, self.dataset, self.sent, self.follower = server, dataset, sent, follower
        self.here = ids  # each sample's id on the mirror, by its id on the primary

    def its(self, node: Any) -> Any:
        """A filter or a target with the samples' ids as the mirror has them."""
        if isinstance(node, dict):
            of_ids = node.get('field') == 'id' and node.get('operator') == 'in'
            return {
                key: [self.here[item] for item in value]
                if key in ('sample_ids', 'excluded_ids') or (key == 'value' and of_ids)
                else self.its(value)
                for key, value in node.items()
            }
        return [self.its(item) for item in node] if isinstance(node, list) else node

    async def tag(self, target: dict[str, Any]) -> tuple[Answer, Change, Change]:
        """The answer, and what changed on the primary and on the mirror itself. An edit the primary queued as a job
        would be more than these few samples: none is."""
        before = await self.server.stored(PRIMARY), await self.server.stored(self.dataset)
        answer = await self.server.ask('tag', self.its(target), dataset=self.dataset)
        after = await self.server.stored(PRIMARY), await self.server.stored(self.dataset)
        return answer, change(before[0], after[0]), change(before[1], after[1])

    async def refused(self, target: dict[str, Any]) -> Answer:
        """An edit that is to be refused: nothing is sent, changed or queued, on either side."""
        jobs = await self.server.database.fetchval('SELECT count(*) FROM jobs')
        answer, there, here = await self.tag(target)
        assert answer.status >= 400, f'accepted: {answer.body}; it changed {there.samples} on the primary'
        assert (there, here, self.sent.pieces) == (UNCHANGED, UNCHANGED, []), answer
        assert await self.server.database.fetchval('SELECT count(*) FROM jobs') == jobs, 'a refused edit queued a job'
        return answer


UNCHANGED = Change(set(), set())


@pytest.fixture
def mirrored(served, monkeypatch):
    """mirrored(scenario) runs `scenario(mirror)`: the eight samples of dataset 1, copied by a sync."""

    def run(scenario):
        async def with_mirror(server):
            database = server.database
            await database.execute("SELECT setval(pg_get_serial_sequence('samples', 'id'), 1000)")
            created, link_id = await test_follower_sync.setup(monkeypatch, database)
            follower = await database.fetchval('SELECT id FROM followers')
            await followers.follow_dataset(follower, PRIMARY, followers.FollowOptions(tags='both'), user=USER)
            await test_follower_sync.sync(database, link_id)
            dataset = (await test_follower_sync.mirror_of(database))['dataset_id']
            rows = await test_follower_sync.copied(database, {'dataset_id': dataset})
            assert rows.keys() == EVERY, 'the sync did not copy every sample'
            sent = ToThePrimary()

            def connect(link, instance=None):
                headers = {'Authorization': f"Bearer {decrypt_secret(link['token_encrypted'])}"}
                headers |= {'X-Fridge-Instance': instance} if instance else {}
                return httpx.AsyncClient(transport=sent, base_url=link['url'], headers=headers)

            monkeypatch.setattr(follower_sync, 'connect', connect)
            of_follower = await test_follower_sync.follower_headers(created)
            await scenario(Mirror(server, dataset, {key: row['id'] for key, row in rows.items()}, sent, of_follower))

        served(with_mirror)

    return run


# --- Rule 1: an incomplete filter ---


@pytest.mark.parametrize('form', SHAPES)
def test_1_an_edit_to_the_primary_by_an_incomplete_filter_is_refused(mirrored, form):
    async def scenario(mirror):
        shape = SHAPES[form]
        answer = await mirror.refused({'filters': shape.filters})
        assert answer.status == 400, answer
        assert lacks(answer.said, 'tag', shape.condition, *shape.instead) == [], answer

    mirrored(scenario)


def test_1_an_edit_to_the_primary_is_refused_for_every_filter_a_delete_is_refused_for(mirrored):
    async def scenario(mirror):
        await select(mirror.server.database, {mirror.here[4], mirror.here[11]})
        otherwise, asked = {}, every_incomplete_request()
        for form, (request, condition) in asked.items():
            # The ids in these filters are left as they are: none is looked up before the filter is refused.
            answer = await mirror.server.ask('tag', request, dataset=mirror.dataset)
            if answer.status != 400:
                otherwise[form] = f'answered {answer.status}'
            elif missing := lacks(answer.said, 'tag', condition):
                otherwise[form] = f'does not say {missing}: {answer.said}'
        assert not otherwise, f'{len(otherwise)} of {len(asked)}: {dict(list(otherwise.items())[:6])}'
        assert mirror.sent.pieces == []

    mirrored(scenario)


# --- Rule 3: every key counts ---

MEMBERS = {1, 2, 21}  # of the live selection
TARGETS: dict[str, tuple[dict[str, Any], set[int]]] = {
    'a filter': ({'filters': CORN}, {1, 2, 3}),
    'ids': ({'sample_ids': [1, 31]}, {1, 31}),
    'a token': ({'selection_token': TOKEN}, MEMBERS),
    'every sample': ({'filters': {}}, EVERY),
    'ids, and null for what is not used': (
        {'sample_ids': [1, 31], 'selection_token': None, 'filters': None, 'excluded_ids': []},
        {1, 31},
    ),
    'a filter, and null for the token': ({'sample_ids': [], 'selection_token': None, 'filters': CORN}, {1, 2, 3}),
    'none, by a filter of no ids': ({'filters': NO_IDS}, set()),
    'a filter true of every sample by its data': ({'filters': score('>=', 0)}, EVERY),
    'a filter of ids': ({'filters': leaf('id', 'in', [2, 31])}, {2, 31}),
    'a live selection in the filter': ({'filters': both(CORN, negated(selection()))}, {3}),
    'ids beside a filter': ({'sample_ids': [1, 4], 'filters': CORN}, {1}),
    'a token beside a filter': ({'selection_token': TOKEN, 'filters': CORN}, {1, 2}),
    'excluded beside a filter': ({'filters': CORN, 'excluded_ids': [2]}, {1, 3}),
    'excluded beside every sample': ({'filters': {}, 'excluded_ids': [2, 11]}, EVERY - {2, 11}),
    'excluded beside ids': ({'sample_ids': [1, 2, 4], 'excluded_ids': [2]}, {1, 4}),
    'excluded beside a token': ({'selection_token': TOKEN, 'excluded_ids': [2]}, {1, 21}),
    'ids beside a token': ({'sample_ids': [1, 4], 'selection_token': TOKEN}, {1}),
    'all of them': (
        {'sample_ids': [1, 2, 3, 4], 'selection_token': TOKEN, 'filters': CORN, 'excluded_ids': [2]},
        {1},
    ),
}


@pytest.mark.parametrize('form', TARGETS)
def test_3_the_primary_tags_the_samples_every_key_leaves(mirrored, form):
    """Those and no other, there; nothing on the mirror until its next sync, which is queued at once."""

    async def scenario(mirror):
        await select(mirror.server.database, {mirror.here[key] for key in MEMBERS})
        target, left = TARGETS[form]
        answer, there, here = await mirror.tag(target)
        assert answer.status == 200, answer
        assert (there, here) == (Change(left, set()), UNCHANGED), answer.body
        assert answer.body['updated_count'] == len(left) == sum(mirror.sent.pieces), answer.body
        assert answer.body['forwarded_to'] == 'primary'

    mirrored(scenario)


DEAD = {**{where: case.filters for where, case in CASES.items()}, 'at the top': selection()}


@pytest.mark.parametrize('token', ['expired', 'expired and cleaned up', 'never made'])
def test_3_a_dead_selection_inside_the_filter_is_refused(mirrored, token):
    """At the top of the filter, inside an operator, turned around by a NOT and in any case of the operator."""

    async def scenario(mirror):
        if token != 'never made':
            await select(mirror.server.database, {mirror.here[1], mirror.here[11]})
            await three_hours_pass(mirror.server.database)
        if token == 'expired and cleaned up':
            await clean_up_selections(mirror.server.database)
        otherwise = {}
        for where, filters in DEAD.items():
            answer, there, _ = await mirror.tag({'filters': filters})
            if (answer.status, answer.body.get('detail')) != EXPIRED:
                otherwise[where] = f'{answer.status}, {sorted(there.samples)} changed there'
        assert otherwise == {}
        assert mirror.sent.pieces == []

    mirrored(scenario)


def test_3_a_dead_selection_beside_the_filter_is_refused(mirrored):
    async def scenario(mirror):
        for target in ({'selection_token': TOKEN}, {'selection_token': TOKEN, 'filters': CORN}):
            answer = await mirror.refused(target)
            assert (answer.status, answer.said) == EXPIRED

    mirrored(scenario)


@pytest.mark.parametrize('beside', BESIDE)
def test_3_an_empty_token_is_refused_beside_anything(mirrored, beside):
    async def scenario(mirror):
        answer = await mirror.refused({**BESIDE[beside], 'selection_token': ''})
        assert answer.status == 400 and 'selection' in answer.said, answer

    mirrored(scenario)


BY_IDS: dict[str, Any] = {'sample_ids': sorted(EVERY)}  # every sample, by their ids
BY_ALL: dict[str, Any] = {'filters': {}}  # and by `{}`


async def tag_as(mirror: Mirror, person: int, target: dict[str, Any], mark: str) -> tuple[Answer, set[int]]:
    """A tag edit of the mirror by this person: the answer, and the samples changed on the primary."""
    before = await mirror.server.stored(PRIMARY)
    token = mirror.server.world.tokens[person]
    body = {**mirror.its(target), 'add_tags': [mark]}
    path = f'/datasets/{mirror.dataset}/samples/bulk-tag'
    answer = await mirror.server.post(path, body, Authorization=f'Bearer {token}')
    return answer, change(before, await mirror.server.stored(PRIMARY)).samples


@pytest.mark.parametrize('level', ['tag', 'edit', 'view', None])
def test_3_every_sample_takes_the_access_level_any_tag_edit_takes(mirrored, level):
    """Who may tag a mirror's samples by their ids may tag them all by `{}`; who may only view it, or has no access to
    it, is refused both with the same words, and nothing is sent."""

    async def scenario(mirror):
        world = mirror.server.world
        await world.user(POWER, 'power_user')
        if level is not None:
            await world.share(mirror.dataset, POWER, level)
        by_ids, tagged = await tag_as(mirror, POWER, BY_IDS, 'by ids')
        by_all, all_tagged = await tag_as(mirror, POWER, BY_ALL, 'by all')
        if level in ('tag', 'edit'):
            assert (by_ids.status, tagged) == (200, EVERY), by_ids
            assert (by_all.status, all_tagged) == (200, EVERY), by_all
        else:
            assert (by_ids.status, tagged) == (403, set()), by_ids
            assert (by_all, all_tagged) == (by_ids, set())
            assert mirror.sent.pieces == []

    mirrored(scenario)


def test_3_every_sample_is_refused_by_a_primary_that_takes_no_tags(mirrored):
    """The primary's administrator has taken the follower's right to change tags away, and the mirror has not heard of
    it yet: the primary refuses `{}` as it refuses ids."""

    async def scenario(mirror):
        follower = await mirror.server.database.fetchval('SELECT id FROM followers')
        await followers.follow_dataset(follower, PRIMARY, followers.FollowOptions(tags='primary'), user=USER)
        by_ids, tagged = await tag_as(mirror, ADMIN, BY_IDS, 'by ids')
        assert (by_ids.status, tagged) == (403, set()), by_ids
        by_all, all_tagged = await tag_as(mirror, ADMIN, BY_ALL, 'by all')
        assert (by_all, all_tagged) == (by_ids, set())

    mirrored(scenario)


@pytest.mark.parametrize('form', MALFORMED)
def test_3_a_filters_that_is_no_list_is_refused(mirrored, form):
    async def scenario(mirror):
        answer = await mirror.refused({'filters': MALFORMED[form]})
        assert answer.status == 400 and answer.said, answer

    mirrored(scenario)


WHOLE = {'by {}': {}, 'by a filter true of every sample': score('>=', 0)}


@pytest.mark.parametrize('how', WHOLE)
def test_3_every_sample_is_sent_in_pieces(mirrored, monkeypatch, how):
    async def scenario(mirror):
        monkeypatch.setattr(followers, 'TAG_SAMPLES', 3)
        answer, there, _ = await mirror.tag({'filters': WHOLE[how]})
        assert (answer.status, there.samples) == (200, EVERY), answer
        assert (mirror.sent.pieces, answer.body['updated_count']) == ([3, 3, 2], 8)

    mirrored(scenario)


@pytest.mark.parametrize('how', WHOLE)
def test_3_a_failure_part_way_says_how_many_were_sent(mirrored, monkeypatch, how):
    """The primary stops answering at the third piece. What it took before stays, and the error counts it, of those
    that were to be sent."""

    async def scenario(mirror):
        monkeypatch.setattr(followers, 'TAG_SAMPLES', 3)
        mirror.sent.fails_at = 3
        answer, there, _ = await mirror.tag({'filters': WHOLE[how]})
        assert answer.status >= 500, answer
        assert len(there.samples) == 6, there
        assert re.search(r'(?<!\d)6 of 8(?!\d).* sent', answer.said), answer

    mirrored(scenario)


# --- Rule 4b: a key that isn't taken ---


def test_4b_a_key_the_mirrors_request_does_not_take_is_refused(mirrored):
    async def scenario(mirror):
        for target in ({'filters': CORN, 'excluded_id': [1]}, {'sample_ids': [1, 2], 'excluded_id': [1]}):
            answer = await mirror.refused(target)
            assert answer.status == 400, answer
            assert names_the_keys(answer.said, 'excluded_id', KEYS['tag']) == [], answer

    mirrored(scenario)


def test_4b_the_primarys_route_for_a_follower_stays_open(mirrored):
    """A follower of a later release may send a key this one does not know: the tags it sent are made."""

    async def scenario(mirror):
        before = await mirror.server.stored(PRIMARY)
        answer = await mirror.server.client.post(
            f'/api/follower/datasets/{PRIMARY}/tags',
            json={'sample_ids': [1, 21], 'add_tags': ['done'], 'made_by': 'dee', 'of_a_later_release': [2]},
            headers=mirror.follower,
        )
        assert (answer.status_code, answer.json().get('updated_count')) == (200, 2), answer.text
        assert change(before, await mirror.server.stored(PRIMARY)) == Change({1, 21}, set())

    mirrored(scenario)


def test_1_an_incomplete_filter_beside_ids_is_refused_too(mirrored):
    async def scenario(mirror):
        answer = await mirror.refused({'sample_ids': [1], 'filters': UNFINISHED})
        assert answer.status == 400 and lacks(answer.said, 'tag', ('score', '<')) == [], answer

    mirrored(scenario)
