"""A write keeps a field's type (contract g15, pull request A), part two: every route of rule 1.5, what 1.6 leaves
unjudged (pins), the value sent back unchanged of 1.8, the rename and clone with `overwrite` of 1.10 and the type
change while a bulk job is unfinished of 1.11. Written from the contract, not from the code; the helpers and how
the contract is read are in test_write_keeps_type_spec.py.

Where the contract leaves a point open, these tests read it this way:
- 1.5, the bulk jobs: a request for a job (`background`, or a filter) whose value does not fit gets 1.3's 422 with
  the field and its type, and no job row is made. For a job by filter, `count` and `sample` are not asserted: the
  samples a filter selects are not known by the request that asks for the job.
- 1.5, a job's new field "has its type" when the schema lists it with that type before the job's first unit runs;
  and a write to the field in between is judged by that type.
- 1.5, the quality routes: refused with 1.3's 422 (code, the field and its type); `count`, `sample` and `value` are
  not asserted (the route computes the values). "Nothing is converted": nothing of the dataset changes.
- 1.5, a mirror's `@local.` fields: a dataset becomes a mirror cheaply by its `mirrors` row and its fields marked
  the primary's (as test_protected_metadata_keys_spec does); its own fields are written by PATCH and bulk-set.
- 1.8: "the stored value" is compared for the kept copy only: of a filepath sent twice with update, the later copy
  (the one main stores); the earlier copy is not written and not judged. An inline bulk-set reads no stored sample
  either, so it is judged as a bulk job is.
- 1.10: the body's `field` is the target, the field whose kept values do not fit, and `type` the type it takes; the
  detail names the ways through (it mentions clearing and overwrite). A kept value is a value of the target on a
  sample without the source; a target's value on a sample that has the source is replaced, not kept.
- 1.11: refused as a version restore is refused (`require_no_pending_bulk`): a 409 whose detail begins "Unfinished
  bulk jobs block this operation", the record unchanged. A stopped job is a cancelled one not discarded; once it is
  discarded the change goes through. The change asked is number to text, which converts nothing.
"""

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional
from uuid import UUID

import httpx
import pytest

from backend import index_jobs
from backend.tests import job_helpers, test_regions_spec, test_upgrade_paths
from backend.tests import test_write_keeps_type_spec as spec
from backend.tests.test_access_rule_spec import ADMIN
from backend.tests.test_bulk_jobs import finish
from backend.tests.test_follower_sync import sync
from backend.tests.test_kinds_for_speed_spec import follow, the_mirror
from backend.tests.test_regions_spec import Regions, post
from backend.tests.test_write_keeps_type_spec import (
    add,
    bulk_jobs,
    bulk_set,
    entry,
    everything,
    field_type,
    held,
    make,
    patch,
    plant,
    read_metadata,
    refusal,
    refused_for,
    shows,
)

database = test_upgrade_paths.database
regions_world = test_regions_spec.regions_world
pytestmark = spec.pytestmark

BASE = {'a.jpg': {'n': 1, 'note': 'a'}, 'b.jpg': {'n': 2, 'note': 'b'}}


async def base(r: Regions, name: str = 'routes') -> tuple[int, dict[str, int]]:
    dataset_id, ids = await make(r, name, BASE)
    assert await field_type(r, dataset_id, 'n') == 'number'
    return dataset_id, ids


async def ran(r: Regions, response: httpx.Response) -> None:
    """A request answered with a queued bulk job (202), the job run to its end as the runner runs it."""
    assert response.status_code == 202, response.text
    done = await finish(r.database)
    assert done['state'] == 'succeeded', done


# --- 1.5 Every route, each with a value that fits, one that converts and one that is refused ---

Send = Callable[[Regions, int, dict[str, int], Any], Awaitable[httpx.Response]]


@dataclass(frozen=True)
class Route:
    name: str
    target: str  # the sample whose `n` the write sets
    send: Send
    sample: Optional[Callable[[dict[str, int]], dict[str, Any]]]  # how the refusal names it; None: not asserted
    job: bool = False


def adding(mode: str, filepath: str) -> Send:
    async def send(r: Regions, dataset_id: int, ids: dict[str, int], value: Any) -> httpx.Response:
        return await add(r, dataset_id, {filepath: {'n': value, 'note': 'sent'}}, on_duplicate=mode)

    return send


async def patching(r: Regions, dataset_id: int, ids: dict[str, int], value: Any) -> httpx.Response:
    return await patch(r, dataset_id, ids['b.jpg'], {'metadata': {'n': value}})


def same_value(background: bool) -> Send:
    async def send(r: Regions, dataset_id: int, ids: dict[str, int], value: Any) -> httpx.Response:
        body = {'sample_ids': [ids['b.jpg']], 'metadata': {'n': value}, 'background': background}
        return await bulk_set(r, dataset_id, body)

    return send


def per_sample(background: bool) -> Send:
    async def send(r: Regions, dataset_id: int, ids: dict[str, int], value: Any) -> httpx.Response:
        body = {'updates': [{'sample_id': ids['b.jpg'], 'metadata': {'n': value}}], 'background': background}
        return await bulk_set(r, dataset_id, body)

    return send


async def by_filter(r: Regions, dataset_id: int, ids: dict[str, int], value: Any) -> httpx.Response:
    body = {'filters': {'field': 'note', 'operator': '=', 'value': 'b'}, 'metadata': {'n': value}}
    return await bulk_set(r, dataset_id, body)


def by_path(filepath: str) -> Callable[[dict[str, int]], dict[str, Any]]:
    return lambda ids: {'filepath': filepath}


def by_id(ids: dict[str, int]) -> dict[str, Any]:
    return {'id': ids['b.jpg']}


ROUTES = [
    Route('adding-a-new-sample', 'new.jpg', adding('error', 'new.jpg'), by_path('new.jpg')),
    Route('adding-a-new-sample-with-skip', 'new.jpg', adding('skip', 'new.jpg'), by_path('new.jpg')),
    Route('adding-a-new-sample-with-update', 'new.jpg', adding('update', 'new.jpg'), by_path('new.jpg')),
    Route('adding-an-existing-sample-with-update', 'b.jpg', adding('update', 'b.jpg'), by_path('b.jpg')),
    Route('one-samples-patch', 'b.jpg', patching, by_id),
    Route('bulk-set', 'b.jpg', same_value(False), by_id),
    Route('bulk-set-per-sample', 'b.jpg', per_sample(False), by_id),
    Route('bulk-job-of-set-values', 'b.jpg', same_value(True), by_id, job=True),
    Route('bulk-job-of-set-values-per-sample', 'b.jpg', per_sample(True), by_id, job=True),
    Route('bulk-job-by-filter', 'b.jpg', by_filter, None, job=True),
]
CASES = {'fits': (5, '5'), 'converts': ('6', '6'), 'refused': ('cheap', None)}


@pytest.mark.parametrize('case', list(CASES))
@pytest.mark.parametrize('route', ROUTES, ids=[route.name for route in ROUTES])
def test_1_5_every_route_stores_a_fitting_value_converts_a_number_text_and_refuses_a_value_that_does_not_fit(
    regions_world,
    route,
    case,
):
    """5 is stored as 5 (a pin), "6" as the number 6, and "cheap" refused with 1.3's 422, nothing written and, for a
    bulk job, no job made."""

    async def scenario(r):
        dataset_id, ids = await base(r)
        sent, stored = CASES[case]
        before, jobs_before = await everything(r, dataset_id), await bulk_jobs(r)
        response = await route.send(r, dataset_id, ids, sent)
        if stored is None:
            if route.sample is None:
                body = refusal(response)
                item = entry(body, 'n')
                assert item['type'] == 'number', item
                shows(item, sent)
                # (spec) A request that names its samples by a filter has neither `count` nor `sample`.
                assert 'count' not in item and 'sample' not in item, item
            else:
                refused_for(response, 'n', 'number', sent, route.sample(ids))
            assert await everything(r, dataset_id) == before
            assert await bulk_jobs(r) == jobs_before, 'a job was made for a request that was refused'
            return
        if route.job:
            await ran(r, response)
        else:
            assert response.status_code == 200, response.text
        assert await held(r, dataset_id, route.target, 'n') == stored
        assert await field_type(r, dataset_id, 'n') == 'number'

    regions_world(scenario)


def test_1_5_a_duplicate_not_written_with_error_is_not_judged(regions_world):
    """A pin: with on_duplicate error, a sample already there is not written, so its value is not judged: the answer
    is the duplicates' 409, and the new sample beside it is added."""

    async def scenario(r):
        dataset_id, _ = await base(r)
        response = await add(r, dataset_id, {'b.jpg': {'n': 'cheap'}, 'new.jpg': {'n': 3}})
        assert response.status_code == 409, response.text
        assert set(response.json()['existing']) == {'b.jpg'}, response.text
        assert await held(r, dataset_id, 'b.jpg', 'n') == '2'
        assert await held(r, dataset_id, 'new.jpg', 'n') == '3'

    regions_world(scenario)


def test_1_5_a_duplicate_skipped_is_not_judged(regions_world):
    """A pin: with on_duplicate skip, a sample already there is skipped and its value is not judged."""

    async def scenario(r):
        dataset_id, _ = await base(r)
        response = await add(r, dataset_id, {'b.jpg': {'n': 'cheap'}, 'new.jpg': {'n': 3}}, on_duplicate='skip')
        assert response.status_code == 200, response.text
        assert response.json().get('skipped') == 1, response.text
        assert await held(r, dataset_id, 'b.jpg', 'n') == '2'
        assert await held(r, dataset_id, 'new.jpg', 'n') == '3'

    regions_world(scenario)


JOB_REQUESTS = {
    'set-values': lambda ids, name: {'sample_ids': [ids['a.jpg']], 'metadata': {name: 5}, 'background': True},
    'set-values-per-sample': lambda ids, name: {
        'updates': [{'sample_id': ids['a.jpg'], 'metadata': {name: 5}}],
        'background': True,
    },
}


@pytest.mark.parametrize('form', list(JOB_REQUESTS))
def test_1_5_a_bulk_jobs_new_field_has_its_type_as_soon_as_the_job_is_asked_for(regions_world, form):
    async def scenario(r):
        dataset_id, ids = await base(r)
        response = await bulk_set(r, dataset_id, JOB_REQUESTS[form](ids, 'fresh'))
        assert response.status_code == 202, response.text
        assert await field_type(r, dataset_id, 'fresh') == 'number', 'the job was asked for: its field has no type'

    regions_world(scenario)


@pytest.mark.parametrize('form', list(JOB_REQUESTS))
def test_1_5_a_write_while_a_bulk_job_waits_is_judged_by_the_type_the_job_gave_its_new_field(regions_world, form):
    async def scenario(r):
        dataset_id, ids = await base(r)
        asked = await bulk_set(r, dataset_id, JOB_REQUESTS[form](ids, 'fresh'))
        assert asked.status_code == 202, asked.text
        response = await patch(r, dataset_id, ids['b.jpg'], {'metadata': {'fresh': 'cheap'}})
        refused_for(response, 'fresh', 'number', 'cheap', {'id': ids['b.jpg']})
        await ran(r, asked)
        assert await held(r, dataset_id, 'a.jpg', 'fresh') == '5'
        assert await field_type(r, dataset_id, 'fresh') == 'number'

    regions_world(scenario)


# --- 1.5 The quality routes ---

QUALITY = {
    'q1.jpg': ({'label': 'x', 'digits': '3', 'n': 1}, [1.0, 0.0]),
    'q2.jpg': ({'label': 'y', 'digits': '5', 'n': 2}, [0.96, 0.28]),
    'q3.jpg': ({'label': 'z', 'digits': '8', 'n': 3}, [0.0, 1.0]),
}


async def quality(r: Regions) -> int:
    """Three samples with a vector each (`clip`), a text field `label`, a text field of number texts `digits`, and a
    number field `n`."""
    made = await post(r, '/api/datasets', {'name': 'quality'})
    assert made.status_code == 200, made.text
    dataset_id = made.json()['id']
    rows = [
        {'filepath': filepath, 'metadata': metadata, 'embeddings': {'clip': vector}}
        for filepath, (metadata, vector) in QUALITY.items()
    ]
    added = await post(r, f'/api/datasets/{dataset_id}/samples', {'samples': rows})
    assert added.status_code == 200, added.text
    assert (await field_type(r, dataset_id, 'label'), await field_type(r, dataset_id, 'digits')) == ('string', 'string')
    return dataset_id


async def uniqueness(r: Regions, dataset_id: int, name: str) -> httpx.Response:
    body = {'field': 'clip', 'k': 1, 'metadata_field': name, 'allow_seq_scan': True}
    return await post(r, f'/api/datasets/{dataset_id}/quality/uniqueness/compute', body)


async def representativeness(r: Regions, dataset_id: int, name: str) -> httpx.Response:
    centroid = await post(r, f'/api/datasets/{dataset_id}/quality/representativeness/centroid', {'field': 'clip'})
    assert centroid.status_code == 200, centroid.text
    body = {'field': 'clip', 'centroid': centroid.json()['centroid'], 'metadata_field': name}
    return await post(r, f'/api/datasets/{dataset_id}/quality/representativeness/compute', body)


async def normalize(r: Regions, dataset_id: int, name: str) -> httpx.Response:
    return await post(r, f'/api/datasets/{dataset_id}/quality/normalize', {'metadata_field': name, 'lo': 3, 'span': 5})


QUALITY_ROUTES = {
    'uniqueness-into-label': (uniqueness, 'label'),
    'representativeness-into-label': (representativeness, 'label'),
    'normalize-of-digits': (normalize, 'digits'),
}


@pytest.mark.parametrize('route', list(QUALITY_ROUTES))
def test_1_5_a_quality_route_naming_an_existing_field_that_is_not_a_number_field_is_refused(regions_world, route):
    async def scenario(r):
        dataset_id = await quality(r)
        compute, name = QUALITY_ROUTES[route]
        before = await everything(r, dataset_id)
        item = entry(refusal(await compute(r, dataset_id, name)), name)
        assert item['type'] == 'string', item
        # (spec) The route computes its values: the entry has no `count`, `sample` or `value`.
        assert not {'count', 'sample', 'value'} & set(item), item
        assert await everything(r, dataset_id) == before

    regions_world(scenario)


@pytest.mark.parametrize('name', ['n', 'uniq'])
def test_1_5_a_quality_route_writes_its_numbers_into_a_number_field_or_a_new_one(regions_world, name):
    """A pin: into the number field `n`, and into a new field `uniq`, which becomes a number field."""

    async def scenario(r):
        dataset_id = await quality(r)
        response = await uniqueness(r, dataset_id, name)
        assert response.status_code == 200, response.text
        assert await field_type(r, dataset_id, name) == 'number'
        for filepath in QUALITY:
            stored = await r.database.fetchval(
                'SELECT jsonb_typeof(metadata -> $3) FROM samples WHERE dataset_id = $1 AND filepath = $2',
                dataset_id,
                filepath,
                name,
            )
            assert stored == 'number', (filepath, stored)

    regions_world(scenario)


def test_1_5_duplicate_groups_written_over_a_text_field_forget_its_definition_and_make_a_number_field(regions_world):
    """finalize clears the field's values before writing its group ids; it forgets the old definition with them, as
    clear does, so the field is a number field afterwards and holds the group ids only."""

    async def scenario(r):
        dataset_id = await quality(r)
        pairs = {'field': 'clip', 'thresh': 0.05, 'k': 1, 'token': 'groups', 'allow_seq_scan': True}
        computed = await post(r, f'/api/datasets/{dataset_id}/quality/duplicates/compute', pairs)
        assert computed.status_code == 200, computed.text
        assert computed.json()['pairs_written'] >= 1, computed.text
        response = await post(
            r,
            f'/api/datasets/{dataset_id}/quality/duplicates/finalize',
            {'token': 'groups', 'group_field': 'label'},
        )
        assert response.status_code == 200, response.text
        assert await field_type(r, dataset_id, 'label') == 'number'
        assert await held(r, dataset_id, 'q1.jpg', 'label') == await held(r, dataset_id, 'q2.jpg', 'label')
        assert await held(r, dataset_id, 'q1.jpg', 'label') in ('0', '0.0')
        assert await held(r, dataset_id, 'q3.jpg', 'label') is None

    regions_world(scenario)


# --- 1.5 A promoted number field ---

PROMOTED_CASES = {'no-number': ('abc', None), 'leading-zero': ('07', None), 'converts': ('4', '4'), 'fits': (5, '5')}


@pytest.mark.parametrize('case', list(PROMOTED_CASES))
def test_1_5_a_promoted_number_field_answers_as_any_number_field(regions_world, case):
    """A text that is no number gets 1.3's 422 (today the index's own error), "07" too (today stored as text), "4" is
    stored as the number 4, and 5 as 5."""

    async def scenario(r):
        dataset_id, _ = await base(r, 'indexed')
        asked = await r.call(ADMIN, 'POST', f'/api/datasets/{dataset_id}/fields/n/promote', params={'wait': 'false'})
        assert asked.status_code in (200, 202), asked.text
        assert (await job_helpers.finish(r.database, index_jobs.FIELD_KIND))['state'] == 'succeeded'
        schema = (await r.call(ADMIN, 'GET', f'/api/datasets/{dataset_id}/schema')).json()
        assert [item['is_promoted'] for item in schema if item['name'] == 'n'] == [True], schema
        sent, stored = PROMOTED_CASES[case]
        response = await add(r, dataset_id, {'new.jpg': {'n': sent}})
        if stored is None:
            refused_for(response, 'n', 'number', sent, {'filepath': 'new.jpg'})
            assert await held(r, dataset_id, 'new.jpg', 'n') is None
        else:
            assert response.status_code == 200, response.text
            assert await held(r, dataset_id, 'new.jpg', 'n') == stored

    regions_world(scenario)


# --- 1.5 A mirror's own `@local.` fields ---


async def mirror(r: Regions) -> tuple[int, dict[str, int]]:
    """A dataset made a mirror (its `mirrors` row, its fields the primary's), with its own number field
    `@local.score` given its type by a first write of 5 on a.jpg."""
    dataset_id, ids = await make(r, 'mirror', {'a.jpg': {'note': 'a'}, 'b.jpg': {'note': 'b'}})
    await r.database.execute(
        'INSERT INTO mirrors (dataset_id, origin_dataset_id, feed_cursor) VALUES ($1, 7, 0)',
        dataset_id,
    )
    await r.database.execute("UPDATE dataset_fields SET owner = 'primary' WHERE dataset_id = $1", dataset_id)
    first = await patch(r, dataset_id, ids['a.jpg'], {'metadata': {'@local.score': 5}})
    assert first.status_code == 200, first.text
    assert await field_type(r, dataset_id, '@local.score') == 'number'
    return dataset_id, ids


async def local_held(r: Regions, sample_id: int) -> Optional[str]:
    return await r.database.fetchval("SELECT (local_metadata -> 'score')::text FROM samples WHERE id = $1", sample_id)


LOCAL_ROUTES: dict[str, Callable[[dict[str, int], Any], tuple[str, str, dict[str, Any]]]] = {
    'patch': lambda ids, value: ('PATCH', f"samples/{ids['b.jpg']}", {'metadata': {'@local.score': value}}),
    'bulk-set': lambda ids, value: (
        'POST',
        'samples/bulk-set',
        {'sample_ids': [ids['b.jpg']], 'metadata': {'@local.score': value}},
    ),
    'bulk-set-per-sample': lambda ids, value: (
        'POST',
        'samples/bulk-set',
        {'updates': [{'sample_id': ids['b.jpg'], 'metadata': {'@local.score': value}}]},
    ),
}
LOCAL_CASES = {'fits': (6, '6'), 'converts': ('7', '7'), 'refused': ('cheap', None)}


@pytest.mark.parametrize('case', list(LOCAL_CASES))
@pytest.mark.parametrize('route', list(LOCAL_ROUTES))
def test_1_5_a_mirrors_own_field_keeps_its_type(regions_world, route, case):
    async def scenario(r):
        dataset_id, ids = await mirror(r)
        sent, stored = LOCAL_CASES[case]
        method, path, body = LOCAL_ROUTES[route](ids, sent)
        before = await everything(r, dataset_id)
        response = await r.call(ADMIN, method, f'/api/datasets/{dataset_id}/{path}', json=body)
        if stored is None:
            refused_for(response, '@local.score', 'number', sent, {'id': ids['b.jpg']})
            assert await everything(r, dataset_id) == before
        else:
            assert response.status_code == 200, response.text
            assert await local_held(r, ids['b.jpg']) == stored

    regions_world(scenario)


# --- 1.6 Not judged: what the app carries from one place to another unchanged ---


@pytest.mark.parametrize('operation', ['rename', 'clone'])
def test_1_6_a_rename_or_clone_that_overwrites_nothing_carries_a_value_that_does_not_fit(regions_world, operation):
    """A pin: nothing is sent by a caller, so nothing is judged; the stored text goes with the field."""

    async def scenario(r):
        dataset_id, ids = await base(r, 'carried')
        await plant(r, ids['b.jpg'], 'n', 'cheap')
        response = await post(r, f'/api/datasets/{dataset_id}/fields/n/{operation}', {'new_name': 'moved'})
        assert response.status_code == 200, response.text
        assert await held(r, dataset_id, 'b.jpg', 'moved') == '"cheap"'
        assert await field_type(r, dataset_id, 'moved') == 'number'

    regions_world(scenario)


def test_1_6_a_mirrors_sync_carries_its_primarys_value_that_does_not_fit(regions_world):
    """A pin: a mirror's sync from its primary (on this same server, as test_kinds_for_speed_spec stands one up)
    carries the primary's values as they are."""

    async def scenario(r):
        dataset_id, ids = await base(r, 'primary')
        await plant(r, ids['b.jpg'], 'n', 'cheap')
        link = await follow(r, dataset_id)
        await sync(r.database, link)
        mirror_id = await the_mirror(r, dataset_id)
        assert await held(r, mirror_id, 'b.jpg', 'n') == '"cheap"'
        assert await held(r, mirror_id, 'a.jpg', 'n') == '1'
        assert await field_type(r, mirror_id, 'n') == 'number'

    regions_world(scenario)


# --- 1.8 A value sent back as the sample stores it ---


async def holding(r: Regions, value: Any = 'cheap') -> tuple[int, dict[str, int]]:
    """BASE with b.jpg's `n` planted by SQL as a value that does not fit the number field."""
    dataset_id, ids = await base(r, 'holding')
    await plant(r, ids['b.jpg'], 'n', value)
    assert await held(r, dataset_id, 'b.jpg', 'n') != '2'
    return dataset_id, ids


def test_1_8_a_patch_sending_the_stored_value_back_with_another_key_changed_passes_and_keeps_it(regions_world):
    """As Sample.save() sends it: the whole metadata as read back, one other key changed."""

    async def scenario(r):
        dataset_id, ids = await holding(r)
        metadata = await read_metadata(r, dataset_id, ids['b.jpg'])
        assert metadata['n'] == 'cheap', metadata
        response = await patch(r, dataset_id, ids['b.jpg'], {'metadata': {**metadata, 'note': 'changed'}})
        assert response.status_code == 200, response.text
        assert await held(r, dataset_id, 'b.jpg', 'n') == '"cheap"'
        assert await held(r, dataset_id, 'b.jpg', 'note') == '"changed"'

    regions_world(scenario)


def test_1_8_adding_with_update_sending_the_stored_value_back_passes_and_keeps_it(regions_world):
    async def scenario(r):
        dataset_id, _ = await holding(r)
        response = await add(r, dataset_id, {'b.jpg': {'n': 'cheap', 'note': 'changed'}}, on_duplicate='update')
        assert response.status_code == 200, response.text
        assert await held(r, dataset_id, 'b.jpg', 'n') == '"cheap"'
        assert await held(r, dataset_id, 'b.jpg', 'note') == '"changed"'

    regions_world(scenario)


SENT_BACK_UNCHANGED = {
    'patch': lambda r, dataset_id, ids: patch(r, dataset_id, ids['b.jpg'], {'metadata': {'n': '4', 'note': 'changed'}}),
    'adding-with-update': lambda r, dataset_id, ids: add(
        r,
        dataset_id,
        {'b.jpg': {'n': '4', 'note': 'changed'}},
        on_duplicate='update',
    ),
}


@pytest.mark.parametrize('route', list(SENT_BACK_UNCHANGED))
def test_1_8_a_stored_text_that_1_2_would_convert_sent_back_stays_that_text(regions_world, route):
    """(spec) A value that passes by 1.8 is stored as it was: the text "4" planted in the number field and sent back
    is not converted (a pin)."""

    async def scenario(r):
        dataset_id, ids = await holding(r, '4')
        response = await SENT_BACK_UNCHANGED[route](r, dataset_id, ids)
        assert response.status_code == 200, response.text
        assert await held(r, dataset_id, 'b.jpg', 'n') == '"4"'
        assert await held(r, dataset_id, 'b.jpg', 'note') == '"changed"'

    regions_world(scenario)


@pytest.mark.parametrize(('sent', 'passes'), [([1, 2.0], True), ([2, 1], False)], ids=['equal-as-decoded', 'other'])
def test_1_8_a_value_equal_as_the_server_decodes_json_is_the_stored_value(regions_world, sent, passes):
    """A stored list [1, 2] in the number field: [1, 2.0] sent back is the same value; [2, 1] is another, judged."""

    async def scenario(r):
        dataset_id, ids = await holding(r, [1, 2])
        response = await patch(r, dataset_id, ids['b.jpg'], {'metadata': {'n': sent, 'note': 'changed'}})
        if passes:
            assert response.status_code == 200, response.text
        else:
            refused_for(response, 'n', 'number', sent, {'id': ids['b.jpg']})

    regions_world(scenario)


SENT_BACK_ROUTES = {
    'patch': lambda r, dataset_id, ids: patch(r, dataset_id, ids['b.jpg'], {'metadata': {'n': 'dear'}}),
    'adding-with-update': lambda r, dataset_id, ids: add(
        r,
        dataset_id,
        {'b.jpg': {'n': 'dear'}},
        on_duplicate='update',
    ),
}


@pytest.mark.parametrize('route', list(SENT_BACK_ROUTES))
def test_1_8_another_value_that_does_not_fit_is_still_refused(regions_world, route):
    async def scenario(r):
        dataset_id, ids = await holding(r)
        before = await everything(r, dataset_id)
        item = entry(refusal(await SENT_BACK_ROUTES[route](r, dataset_id, ids)), 'n')
        assert item['value'] == 'dear', item
        assert await everything(r, dataset_id) == before

    regions_world(scenario)


def test_1_8_a_sample_new_to_the_dataset_gets_nothing_from_the_rule(regions_world):
    """The value b.jpg stores, sent for a new sample: judged, and refused."""

    async def scenario(r):
        dataset_id, _ = await holding(r)
        response = await add(r, dataset_id, {'c.jpg': {'n': 'cheap'}}, on_duplicate='update')
        refused_for(response, 'n', 'number', 'cheap', {'filepath': 'c.jpg'})

    regions_world(scenario)


@pytest.mark.parametrize(
    ('copies', 'passes'),
    [(('dear', 'cheap'), True), (('cheap', 'dear'), False)],
    ids=['kept-stored', 'kept-other'],
)
def test_1_8_for_a_filepath_sent_twice_the_copy_the_request_keeps_is_compared(regions_world, copies, passes):
    """Adding with update keeps the later copy of a filepath sent twice: compared with the stored value, it passes
    when it is that value, and is refused when it is another."""

    async def scenario(r):
        dataset_id, _ = await holding(r)
        rows = [{'filepath': 'b.jpg', 'metadata': {'n': value, 'note': f'copy-{k}'}} for k, value in enumerate(copies)]
        response = await post(r, f'/api/datasets/{dataset_id}/samples', {'samples': rows, 'on_duplicate': 'update'})
        if passes:
            assert response.status_code == 200, response.text
            assert await held(r, dataset_id, 'b.jpg', 'n') == '"cheap"'
        else:
            assert entry(refusal(response), 'n')['value'] == 'dear', response.text

    regions_world(scenario)


def test_1_8_a_key_the_update_leaves_out_is_dropped_and_not_judged(regions_world):
    """A pin."""

    async def scenario(r):
        dataset_id, _ = await holding(r)
        response = await add(r, dataset_id, {'b.jpg': {'note': 'changed'}}, on_duplicate='update')
        assert response.status_code == 200, response.text
        assert await held(r, dataset_id, 'b.jpg', 'n') is None

    regions_world(scenario)


BULK_SENT_BACK: dict[str, Callable[[dict[str, int]], dict[str, Any]]] = {
    'bulk-job-of-set-values': lambda ids: {
        'sample_ids': [ids['b.jpg']],
        'metadata': {'n': 'cheap'},
        'background': True,
    },
    'bulk-job-of-set-values-per-sample': lambda ids: {
        'updates': [{'sample_id': ids['b.jpg'], 'metadata': {'n': 'cheap', 'note': 'changed'}}],
        'background': True,
    },
    'bulk-set-per-sample': lambda ids: {'updates': [{'sample_id': ids['b.jpg'], 'metadata': {'n': 'cheap'}}]},
}


@pytest.mark.parametrize('form', list(BULK_SENT_BACK))
def test_1_8_does_not_hold_for_a_bulk_write_which_reads_no_stored_sample(regions_world, form):
    async def scenario(r):
        dataset_id, ids = await holding(r)
        before, jobs_before = await everything(r, dataset_id), await bulk_jobs(r)
        response = await bulk_set(r, dataset_id, BULK_SENT_BACK[form](ids))
        refused_for(response, 'n', 'number', 'cheap', {'id': ids['b.jpg']})
        assert await everything(r, dataset_id) == before
        assert await bulk_jobs(r) == jobs_before

    regions_world(scenario)


# --- 1.10 A rename or a clone with overwrite ---


async def targets(r: Regions, kept: dict[str, Any]) -> tuple[int, dict[str, int]]:
    """`src`, a number field on a.jpg and b.jpg; `dst` with `kept` ({filepath: value}) on samples without `src`."""
    rows: dict[str, dict[str, Any]] = {'a.jpg': {'src': 1}, 'b.jpg': {'src': 2}}
    rows.update({filepath: {'dst': value} for filepath, value in kept.items()})
    return await make(r, 'targets', rows)


async def field_operation(
    r: Regions,
    dataset_id: int,
    operation: str,
    overwrite: bool,
    background: bool = False,
) -> httpx.Response:
    body = {'new_name': 'dst', 'overwrite': overwrite, 'background': background}
    return await post(r, f'/api/datasets/{dataset_id}/fields/src/{operation}', body)


@pytest.mark.parametrize('operation', ['rename', 'clone'])
def test_1_10_overwriting_a_field_whose_kept_values_do_not_fit_the_type_it_takes_is_refused(regions_world, operation):
    async def scenario(r):
        dataset_id, ids = await targets(r, {'c.jpg': 'value-c', 'd.jpg': 'value-d'})
        assert (await field_type(r, dataset_id, 'src'), await field_type(r, dataset_id, 'dst')) == ('number', 'string')
        before, jobs_before = await everything(r, dataset_id), await bulk_jobs(r)
        response = await field_operation(r, dataset_id, operation, overwrite=True)
        assert response.status_code == 422, response.text
        body = response.json()
        assert set(body) == {'detail', 'code', 'field', 'type', 'count', 'sample'}, body
        assert (body['code'], body['field'], body['type'], body['count']) == (
            'overwrite_does_not_fit',
            'dst',
            'number',
            2,
        )
        assert set(body['sample']) == {'id', 'filepath'}, body
        assert (body['sample']['filepath'], body['sample']['id']) in {('c.jpg', ids['c.jpg']), ('d.jpg', ids['d.jpg'])}
        assert 'clear' in body['detail'].lower() and 'overwrite' in body['detail'].lower(), body['detail']
        assert 'value-c' not in response.text and 'value-d' not in response.text, response.text  # no stored value
        assert await everything(r, dataset_id) == before
        assert await bulk_jobs(r) == jobs_before

    regions_world(scenario)


@pytest.mark.parametrize('operation', ['rename', 'clone'])
def test_1_10_a_kept_text_that_1_2_would_convert_is_refused_too(regions_world, operation):
    """Nothing is converted here: a kept "4" under a number source is refused."""

    async def scenario(r):
        dataset_id, ids = await targets(r, {'c.jpg': '4'})
        before = await everything(r, dataset_id)
        response = await field_operation(r, dataset_id, operation, overwrite=True)
        assert response.status_code == 422, response.text
        body = response.json()
        assert (body['code'], body['count'], body['sample']) == (
            'overwrite_does_not_fit',
            1,
            {'id': ids['c.jpg'], 'filepath': 'c.jpg'},
        )
        assert await everything(r, dataset_id) == before

    regions_world(scenario)


@pytest.mark.parametrize('operation', ['rename', 'clone'])
def test_1_10_the_job_form_is_refused_when_it_is_asked_for_and_no_job_is_made(regions_world, operation):
    async def scenario(r):
        dataset_id, _ = await targets(r, {'c.jpg': 'value-c'})
        before, jobs_before = await everything(r, dataset_id), await bulk_jobs(r)
        response = await field_operation(r, dataset_id, operation, overwrite=True, background=True)
        assert response.status_code == 422, response.text
        assert response.json()['code'] == 'overwrite_does_not_fit', response.text
        assert await everything(r, dataset_id) == before
        assert await bulk_jobs(r) == jobs_before

    regions_world(scenario)


@pytest.mark.parametrize('operation', ['rename', 'clone'])
def test_1_10_where_every_kept_value_fits_it_is_as_today(regions_world, operation):
    """A pin: a kept number under a number source stays, and the source's values land on its samples."""

    async def scenario(r):
        dataset_id, _ = await targets(r, {'c.jpg': 7})
        response = await field_operation(r, dataset_id, operation, overwrite=True)
        assert response.status_code == 200, response.text
        assert [await held(r, dataset_id, filepath, 'dst') for filepath in ('a.jpg', 'b.jpg', 'c.jpg')] == [
            '1',
            '2',
            '7',
        ]
        assert await field_type(r, dataset_id, 'dst') == 'number'

    regions_world(scenario)


@pytest.mark.parametrize('operation', ['rename', 'clone'])
def test_1_10_a_target_value_on_a_sample_that_has_the_source_is_replaced_not_kept(regions_world, operation):
    """A pin: the text field's only value is on a sample the source overwrites, so no kept value is left to judge."""

    async def scenario(r):
        dataset_id, _ = await make(r, 'targets', {'a.jpg': {'src': 1, 'dst': 'replaced'}, 'b.jpg': {'src': 2}})
        response = await field_operation(r, dataset_id, operation, overwrite=True)
        assert response.status_code == 200, response.text
        assert await held(r, dataset_id, 'a.jpg', 'dst') == '1'

    regions_world(scenario)


@pytest.mark.parametrize('operation', ['rename', 'clone'])
def test_1_10_without_overwrite_it_is_as_today(regions_world, operation):
    """A pin: a target with values is refused without overwrite (409), whatever they are."""

    async def scenario(r):
        dataset_id, _ = await targets(r, {'c.jpg': 'value-c'})
        before = await everything(r, dataset_id)
        response = await field_operation(r, dataset_id, operation, overwrite=False)
        assert response.status_code == 409, response.text
        assert 'overwrite' in response.text, response.text
        assert await everything(r, dataset_id) == before

    regions_world(scenario)


# --- 1.11 A type change by hand while a bulk job is unfinished ---


async def waiting_job(r: Regions) -> tuple[int, str]:
    """BASE with a number field `k`, and a bulk job asked for on the dataset (setting `n`), queued and not run."""
    dataset_id, ids = await make(r, 'pending', {'a.jpg': {'n': 1, 'k': 10}, 'b.jpg': {'n': 2, 'k': 20}})
    asked = await bulk_set(r, dataset_id, {'sample_ids': [ids['a.jpg']], 'metadata': {'n': 3}, 'background': True})
    assert asked.status_code == 202, asked.text
    return dataset_id, asked.json()['job_id']


async def change_type(r: Regions, dataset_id: int, name: str, to: str) -> httpx.Response:
    return await r.call(ADMIN, 'PATCH', f'/api/datasets/{dataset_id}/fields/{name}/type', json={'field_type': to})


def blocked(response: httpx.Response) -> None:
    assert response.status_code == 409, response.text
    detail = response.json()['detail']
    assert isinstance(detail, str) and detail.startswith('Unfinished bulk jobs block this operation'), detail


def test_1_11_a_type_change_is_refused_while_a_bulk_job_on_the_dataset_is_unfinished(regions_world):
    async def scenario(r):
        dataset_id, _ = await waiting_job(r)
        blocked(await change_type(r, dataset_id, 'k', 'string'))
        assert await field_type(r, dataset_id, 'k') == 'number'

    regions_world(scenario)


def test_1_11_a_stopped_bulk_job_blocks_a_type_change_too(regions_world):
    async def scenario(r):
        dataset_id, job_id = await waiting_job(r)
        cancelled = await post(r, f'/api/jobs/{job_id}/cancel', {})
        assert cancelled.status_code == 200, cancelled.text
        assert await r.database.fetchval('SELECT state FROM jobs WHERE id = $1', UUID(job_id)) == 'cancelled'
        blocked(await change_type(r, dataset_id, 'k', 'string'))
        assert await field_type(r, dataset_id, 'k') == 'number'

    regions_world(scenario)


def test_1_11_once_the_stopped_job_is_discarded_the_type_change_goes_through(regions_world):
    """A pin: as today when no bulk job is unfinished."""

    async def scenario(r):
        dataset_id, job_id = await waiting_job(r)
        assert (await post(r, f'/api/jobs/{job_id}/cancel', {})).status_code == 200
        discarded = await post(r, f'/api/jobs/{job_id}/discard', {})
        assert discarded.status_code == 200, discarded.text
        response = await change_type(r, dataset_id, 'k', 'string')
        assert response.status_code == 200, response.text
        assert await field_type(r, dataset_id, 'k') == 'string'

    regions_world(scenario)


def test_1_11_a_bulk_job_on_another_dataset_does_not_block_a_type_change(regions_world):
    """A pin."""

    async def scenario(r):
        await waiting_job(r)
        other, _ = await make(r, 'other', {'x.jpg': {'k': 1}})
        response = await change_type(r, other, 'k', 'string')
        assert response.status_code == 200, response.text
        assert await field_type(r, other, 'k') == 'string'

    regions_world(scenario)
