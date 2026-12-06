"""Stored values fit their field's type (contract g15, pull request B), part two: a type change by hand (rule 1.12),
through `PATCH /datasets/{id}/fields/{name}/type` and the SDK's `set_field_type`, on the HTTP API signed in with real
API tokens (the region tests' world: a database of its own per test). Written from the contract, not from the code.

What is tested: a row a pair of types (text to number where every text converts, and with one that does not; number
to text; list to text with and without a stored list; to `unknown` with a value and without; a promoted field); where
the change is done in the request and where by a job (`list_fields`' INLINE_SAMPLES, 1000 samples, both sides); and,
for a change done by a job, that it is the field's only writer while unfinished, that every state between two of its
units fits, and that a cancelled job leaves a text field that is right, cannot be resumed, and that the change asked
again is judged afresh.

How the job is run a unit at a time: its kind is read from its row (the 202's `job_id`), and it is run by one runner
slot of the app's own (`ServerWorker`) with the handler of the backend module that names that kind as its `KIND`
(`handler(pool)` and `POLICY`, as list_fields, statistics and bulk_jobs name theirs), whose time slice is shorter than
any unit, so that each `run_once` runs one unit and gives the job back.

Where the contract leaves a point open, these tests read it this way:
- The refusal's body is exactly `{"detail", "code": "type_change_refused", "field", "from", "to", "count", "sample":
  {"id", "filepath"}}`, `sample` one of the samples at fault and `count` how many values neither fit nor convert. The
  refusal of a change to `unknown` while the field has a value is the same body, `count` its values that are not null.
- "Rewrites nothing": no sample's metadata or modification time changes.
- "Small enough for the request": a dataset of at most INLINE_SAMPLES samples (as list_fields' route counts them);
  a change done in the request answers 200, one done by a job 202 with `job_id`.
- The field's only writer: a write naming it gets 409 with `Retry-After` and `X-Job-End-Seconds`; a set, rename,
  clone or clear job naming it is refused (409) when asked for; a restore and another type change are refused (409,
  as an unfinished bulk job refuses them); a write of another field passes.
- Through the SDK, a refusal raises `requests.HTTPError` carrying the 422 (no error class is named for it).
"""

import asyncio
import importlib
import re
from typing import Any, Optional
from uuid import UUID

import pytest
import requests
from fridge.core.dataset import Dataset

from backend import index_jobs, list_fields
from backend.job_heartbeat import heartbeat_connector
from backend.job_runner import ServerWorker
from backend.tests import job_helpers, test_regions_spec, test_upgrade_paths
from backend.tests import test_write_keeps_type_spec as spec
from backend.tests.test_access_rule_spec import ADMIN
from backend.tests.test_protected_metadata_keys_spec import sdk
from backend.tests.test_regions_spec import Regions, post
from backend.tests.test_write_keeps_type_spec import Metadata, add, everything, field_type, held, make, patch

database = test_upgrade_paths.database
regions_world = test_regions_spec.regions_world
pytestmark = spec.pytestmark

ROOT = test_upgrade_paths.ROOT
CODE = 'type_change_refused'
BODY_KEYS = {'detail', 'code', 'field', 'from', 'to', 'count', 'sample'}


async def change(r: Regions, dataset_id: int, field: str, to: str, via: str = 'route') -> tuple[int, Any]:
    """The type change asked for, through the route or the SDK; its status and body (None for an SDK call that
    returned)."""
    if via == 'route':
        response = await r.call(
            ADMIN,
            'PATCH',
            f'/api/datasets/{dataset_id}/fields/{field}/type',
            json={'field_type': to},
        )
        return response.status_code, response.json()
    name = await r.database.fetchval('SELECT name FROM datasets WHERE id = $1', dataset_id)
    sdk(r, asyncio.get_running_loop(), r.monkeypatch)

    def script() -> tuple[int, Any]:
        try:
            Dataset(name).set_field_type(field, to)
        except requests.HTTPError as error:
            assert error.response is not None, error
            return error.response.status_code, error.response.json()
        return 200, None

    return await asyncio.to_thread(script)


def refused(status: int, body: Any, field: str, before: str, to: str) -> dict[str, Any]:
    """1.12's refusal: 422 with the pinned body."""
    assert status == 422, (status, body)
    assert isinstance(body, dict) and set(body) == BODY_KEYS, body
    assert (body['code'], body['field'], body['from'], body['to']) == (CODE, field, before, to), body
    assert set(body['sample']) == {'id', 'filepath'}, body
    return body


async def kinds(r: Regions, dataset_id: int, field: str) -> set[str]:
    """The kinds of the field's stored values that are not null."""
    rows = await r.database.fetch(
        'SELECT DISTINCT jsonb_typeof(metadata -> $2) AS kind FROM samples WHERE dataset_id = $1 '
        "AND metadata ? $2 AND metadata -> $2 <> 'null'::jsonb",
        dataset_id,
        field,
    )
    return {row['kind'] for row in rows}


VIA = ['route', 'sdk']


# --- A row a pair of types ---


@pytest.mark.parametrize('via', VIA)
def test_1_12_text_to_number_where_every_value_is_a_number_or_converts_passes_and_converts(regions_world, via):
    """The texts are numbers afterwards, in rule 1.2's stored form; the number stays as it was."""

    async def scenario(r):
        rows: dict[str, Metadata] = {'s1.jpg': {'code': '4'}, 's2.jpg': {'code': '4.50'}, 's3.jpg': {'code': '-3.5'}}
        rows['s4.jpg'] = {'code': 7}
        dataset_id, _ = await make(r, 'change-converts', rows)
        assert await field_type(r, dataset_id, 'code') == 'string'
        status, body = await change(r, dataset_id, 'code', 'number', via)
        assert status == 200, body
        assert await field_type(r, dataset_id, 'code') == 'number'
        assert [await held(r, dataset_id, f's{k}.jpg', 'code') for k in range(1, 5)] == ['4', '4.5', '-3.5', '7']

    regions_world(scenario)


@pytest.mark.parametrize('via', VIA)
def test_1_12_text_to_number_with_one_that_does_not_convert_is_refused_and_changes_nothing(regions_world, via):
    """422 `type_change_refused` with the count and the sample at fault, no stored value shown; neither the record
    nor any value changes ("4" stays text)."""

    async def scenario(r):
        rows: dict[str, Metadata] = {'s1.jpg': {'code': '4'}, 's2.jpg': {'code': 'cheap'}, 's3.jpg': {'code': 7}}
        dataset_id, ids = await make(r, 'change-refused', rows)
        before = await everything(r, dataset_id)
        status, body = await change(r, dataset_id, 'code', 'number', via)
        found = refused(status, body, 'code', 'string', 'number')
        assert found['count'] == 1, found
        assert found['sample'] == {'id': ids['s2.jpg'], 'filepath': 's2.jpg'}, found
        assert 'cheap' not in str(body), body
        assert await everything(r, dataset_id) == before
        assert await field_type(r, dataset_id, 'code') == 'string'

    regions_world(scenario)


def test_1_12_number_to_text_passes_and_rewrites_nothing(regions_world):
    async def scenario(r):
        dataset_id, _ = await make(r, 'change-to-text', {'s1.jpg': {'n': 1}, 's2.jpg': {'n': 2.5}})
        rows = 'SELECT filepath, metadata::text, last_modified_at FROM samples WHERE dataset_id = $1 ORDER BY filepath'
        before = [tuple(row.values()) for row in await r.database.fetch(rows, dataset_id)]
        status, body = await change(r, dataset_id, 'n', 'string')
        assert status == 200, body
        assert await field_type(r, dataset_id, 'n') == 'string'
        assert [tuple(row.values()) for row in await r.database.fetch(rows, dataset_id)] == before

    regions_world(scenario)


async def list_record_over(r: Regions, values: dict[str, Any]) -> tuple[int, dict[str, int]]:
    """A field `captions` whose record says `list`, holding `values` ({filepath: value}): written as the values call
    for, then the record set to list by SQL (what the live site's importers left)."""
    dataset_id, ids = await make(
        r,
        'change-captions',
        {filepath: {'captions': value} for filepath, value in values.items()},
    )
    await r.database.execute(
        "UPDATE dataset_fields SET field_type = 'list' WHERE dataset_id = $1 AND field_name = 'captions'",
        dataset_id,
    )
    return dataset_id, ids


def test_1_12_list_to_text_with_no_list_stored_passes(regions_world):
    """The live site's `captions`: a list field holding only text becomes a text field, its values as they were."""

    async def scenario(r):
        dataset_id, _ = await list_record_over(r, {'s1.jpg': 'a cat', 's2.jpg': 'a dog'})
        status, body = await change(r, dataset_id, 'captions', 'string')
        assert status == 200, body
        assert await field_type(r, dataset_id, 'captions') == 'string'
        assert [await held(r, dataset_id, f's{k}.jpg', 'captions') for k in (1, 2)] == ['"a cat"', '"a dog"']

    regions_world(scenario)


def test_1_12_list_to_text_with_a_list_stored_is_refused_and_changes_nothing(regions_world):
    async def scenario(r):
        dataset_id, ids = await make(r, 'change-lists', {'s1.jpg': {'tags2': ['a']}, 's2.jpg': {'tags2': ['b', 'c']}})
        before = await everything(r, dataset_id)
        status, body = await change(r, dataset_id, 'tags2', 'string')
        found = refused(status, body, 'tags2', 'list', 'string')
        assert found['count'] == 2, found
        assert found['sample']['filepath'] in ('s1.jpg', 's2.jpg'), found
        assert found['sample']['id'] == ids[found['sample']['filepath']], found
        assert await everything(r, dataset_id) == before

    regions_world(scenario)


def test_1_12_to_unknown_while_the_field_has_a_value_is_refused(regions_world):
    async def scenario(r):
        dataset_id, _ = await make(r, 'change-unknown', {'s1.jpg': {'n': 1}, 's2.jpg': {'n': None}})
        before = await everything(r, dataset_id)
        status, body = await change(r, dataset_id, 'n', 'unknown')
        found = refused(status, body, 'n', 'number', 'unknown')
        assert found['count'] == 1, found
        assert found['sample']['filepath'] == 's1.jpg', found
        assert await everything(r, dataset_id) == before

    regions_world(scenario)


def test_1_12_to_unknown_where_every_value_is_null_passes(regions_world):
    """A number field whose every value was set to null since: it has no value, and the change goes through."""

    async def scenario(r):
        dataset_id, ids = await make(r, 'change-unknown', {'s1.jpg': {'n': 1}, 's2.jpg': {'n': 2}})
        for filepath in ('s1.jpg', 's2.jpg'):
            response = await patch(r, dataset_id, ids[filepath], {'metadata': {'n': None}})
            assert response.status_code == 200, response.text
        assert await field_type(r, dataset_id, 'n') == 'number'
        status, body = await change(r, dataset_id, 'n', 'unknown')
        assert status == 200, body
        assert await field_type(r, dataset_id, 'n') == 'unknown'

    regions_world(scenario)


def test_1_12_a_promoted_field_is_refused_as_today(regions_world):
    """A pin: an indexed field's type is not changed (409, remove the index first)."""

    async def scenario(r):
        dataset_id, _ = await make(r, 'change-promoted', {'s1.jpg': {'n': 1}, 's2.jpg': {'n': 2}})
        asked = await r.call(ADMIN, 'POST', f'/api/datasets/{dataset_id}/fields/n/promote', params={'wait': 'false'})
        assert asked.status_code in (200, 202), asked.text
        assert (await job_helpers.finish(r.database, index_jobs.FIELD_KIND))['state'] == 'succeeded'
        status, body = await change(r, dataset_id, 'n', 'string')
        assert status == 409, body
        assert 'index' in str(body).lower(), body
        assert await field_type(r, dataset_id, 'n') == 'number'

    regions_world(scenario)


# --- In the request, or by a job ---


async def texts_of_numbers(
    r: Regions,
    count: int,
    spread: bool = False,
    every_other_a_number: bool = False,
) -> tuple[int, dict[str, int]]:
    """A dataset of `count` samples whose text field `code` holds number texts ("0.50", "1.50", ...), with a text
    `note` and a number `k`. With `spread`, another dataset's 5,000 samples are added between its two halves, so its
    ids span more than a few thousand (a job that walks ids in ranges, as list_fields' does, takes several units).
    With `every_other_a_number`, the even samples' `code` is the number itself (nothing to convert there)."""
    rows: dict[str, Metadata] = {
        f's{k:05d}.jpg': {'code': k + 0.5 if every_other_a_number and k % 2 == 0 else f'{k}.50', 'note': 'n', 'k': k}
        for k in range(count)
    }
    names = list(rows)
    first = names if not spread else names[: count // 2]
    dataset_id, _ = await make(r, f'change-{count}', {name: rows[name] for name in first})
    if spread:
        await make(r, 'filler', {f'f{k:05d}.jpg': {'x': k} for k in range(5000)})
        added = await add(r, dataset_id, {name: rows[name] for name in names[count // 2 :]})
        assert added.status_code == 200, added.text
    assert await field_type(r, dataset_id, 'code') == 'string'
    return dataset_id, await spec.ids_of(r, dataset_id)


def test_1_12_a_change_on_a_dataset_of_inline_samples_is_done_in_the_request(regions_world):
    """At INLINE_SAMPLES samples, the change converts in the request: 200, the record and every value at once."""

    async def scenario(r):
        dataset_id, _ = await texts_of_numbers(r, list_fields.INLINE_SAMPLES)
        status, body = await change(r, dataset_id, 'code', 'number')
        assert status == 200, body
        assert await field_type(r, dataset_id, 'code') == 'number'
        assert await kinds(r, dataset_id, 'code') == {'number'}
        assert await held(r, dataset_id, 's00007.jpg', 'code') == '7.5'

    regions_world(scenario)


async def asked_as_a_job(r: Regions, spread: bool = False) -> tuple[int, dict[str, int], str]:
    """A dataset of one sample more than INLINE_SAMPLES; the change to number asked for, answered 202 with a job."""
    dataset_id, ids = await texts_of_numbers(r, list_fields.INLINE_SAMPLES + 1, spread)
    status, body = await change(r, dataset_id, 'code', 'number')
    assert status == 202, (status, body)
    assert isinstance(body, dict) and body.get('job_id'), body
    return dataset_id, ids, body['job_id']


def test_1_12_a_change_on_a_larger_dataset_is_a_job(regions_world):
    """One sample more than INLINE_SAMPLES: 202 with a job; until it ends the record is still text."""

    async def scenario(r):
        dataset_id, _, _ = await asked_as_a_job(r)
        assert await field_type(r, dataset_id, 'code') == 'string'

    regions_world(scenario)


async def answer_of(r: Regions, method: str, path: str, body: Optional[dict[str, Any]] = None) -> Any:
    return await r.call(ADMIN, method, path, json=body)


ONLY_WRITER: dict[str, tuple[str, str, Optional[dict[str, Any]], int]] = {
    'a-patch-naming-the-field': ('PATCH', 'samples/{sample}', {'metadata': {'code': '5'}}, 409),
    'adding-a-sample-naming-the-field': (
        'POST',
        'samples',
        {'samples': [{'filepath': 'new.jpg', 'metadata': {'code': '5'}}]},
        409,
    ),
    'a-set-job-naming-the-field': (
        'POST',
        'samples/bulk-set',
        {'sample_ids': ['{sample}'], 'metadata': {'code': '5'}, 'background': True},
        409,
    ),
    'a-rename-job-of-the-field': ('POST', 'fields/code/rename', {'new_name': 'renamed', 'background': True}, 409),
    'a-clone-job-of-the-field': ('POST', 'fields/code/clone', {'new_name': 'copied', 'background': True}, 409),
    'a-clear-job-of-the-field': ('POST', 'fields/code/clear?background=true', None, 409),
    'another-type-change': ('PATCH', 'fields/k/type', {'field_type': 'string'}, 409),
    'a-patch-of-another-field': ('PATCH', 'samples/{sample}', {'metadata': {'note': 'changed'}}, 200),
}


@pytest.mark.parametrize('action', list(ONLY_WRITER))
def test_1_12_while_its_job_is_unfinished_the_change_is_the_fields_only_writer(regions_world, action):
    """Review 6: a write naming the field gets a 409 with Retry-After and the header saying when the job ends; a set,
    rename, clone or clear job naming it is refused when asked for; another type change is refused; a write of the
    dataset's other fields goes on."""

    async def scenario(r):
        dataset_id, ids, _ = await asked_as_a_job(r)
        method, path, body, status = ONLY_WRITER[action]
        sample = ids['s00001.jpg']
        path = path.replace('{sample}', str(sample))
        if body is not None and 'sample_ids' in body:
            body = {**body, 'sample_ids': [sample]}
        jobs_before = await r.database.fetchval("SELECT count(*) FROM jobs WHERE kind = 'bulk_mutation'")
        response = await answer_of(r, method, f'/api/datasets/{dataset_id}/{path}', body)
        assert response.status_code == status, response.text
        if status == 409 and action.startswith(('a-patch', 'adding')):
            assert response.headers.get('Retry-After'), dict(response.headers)
            assert response.headers.get(list_fields.END_HEADER), dict(response.headers)
        if 'job' in action:
            assert await r.database.fetchval("SELECT count(*) FROM jobs WHERE kind = 'bulk_mutation'") == jobs_before
        if status == 409:
            assert await held(r, dataset_id, 's00001.jpg', 'code') == '"1.50"'
        else:
            assert await held(r, dataset_id, 's00001.jpg', 'note') == '"changed"'

    regions_world(scenario)


def test_1_12_while_its_job_is_unfinished_a_restore_is_refused(regions_world):
    """The job counts as an unfinished bulk job (1.11): a version restore is refused with the restore's 409."""

    async def scenario(r):
        dataset_id, _ = await texts_of_numbers(r, list_fields.INLINE_SAMPLES + 1)
        version = await post(r, f'/api/datasets/{dataset_id}/versions', {'name': 'before'})
        assert version.status_code == 200, version.text
        status, body = await change(r, dataset_id, 'code', 'number')
        assert status == 202, (status, body)
        response = await post(r, f"/api/datasets/{dataset_id}/versions/{version.json()['id']}/revert", {})
        assert response.status_code == 409, response.text

    regions_world(scenario)


def unit_by_unit(r: Regions, kind: str) -> ServerWorker:
    """One runner slot of the app's own for jobs of `kind`, with the handler of the backend module that names it as
    its KIND, whose time slice ends after one unit."""
    pattern = re.compile(rf"^KIND\s*=\s*['\"]{re.escape(kind)}['\"]\s*$", re.MULTILINE)
    for path in sorted((ROOT / 'backend').glob('*.py')):
        if pattern.search(path.read_text()):
            module = importlib.import_module(f'backend.{path.stem}')
            policy = getattr(module, 'POLICY', None)
            return ServerWorker(
                r.database.pool,
                {kind: module.handler(r.database.pool)},
                heartbeat_connect=heartbeat_connector(r.url),
                policies={kind: policy} if policy is not None else None,
                step_budget_seconds=1e-6,
            )
    pytest.fail(f'no backend module names {kind!r} as its KIND, with a handler(pool)')


async def job_state(r: Regions, job_id: str) -> str:
    return await r.database.fetchval('SELECT state FROM jobs WHERE id = $1', UUID(job_id))


async def fits(r: Regions, dataset_id: int) -> None:
    """Every stored value of `code` fits the type its record says: a text field takes any single value, a number
    field numbers only."""
    record = await field_type(r, dataset_id, 'code')
    found = await kinds(r, dataset_id, 'code')
    allowed = {'string', 'number', 'boolean'} if record == 'string' else {'number'}
    assert found <= allowed, (record, found)


async def codes(r: Regions, dataset_id: int) -> dict[str, Optional[str]]:
    """Every sample's `code` as the database spells it."""
    rows = await r.database.fetch(
        "SELECT filepath, (metadata -> 'code')::text AS code FROM samples WHERE dataset_id = $1",
        dataset_id,
    )
    return {row['filepath']: row['code'] for row in rows}


def test_1_12_while_its_job_is_unfinished_duplicate_grouping_into_the_field_is_refused(regions_world):
    """Review 10, B2: the quality routes are writers too. Duplicate grouping's last step
    (`quality/duplicates/finalize`) asked to write its groups into the field being converted is refused (409), and
    nothing of the field changes. Its pairs are made first, as the route's own first step makes them
    (`quality/duplicates/compute` over two samples' vectors, sent through the embeddings route)."""

    async def scenario(r):
        dataset_id, ids = await texts_of_numbers(r, list_fields.INLINE_SAMPLES + 1)
        vectors = [
            {'sample_id': ids['s00001.jpg'], 'vector': [1.0, 0.0], 'field_name': 'clip'},
            {'sample_id': ids['s00002.jpg'], 'vector': [0.96, 0.28], 'field_name': 'clip'},
        ]
        sent = await post(r, f'/api/datasets/{dataset_id}/embeddings', vectors)
        assert sent.is_success, sent.text
        pairs = {'field': 'clip', 'thresh': 0.05, 'k': 1, 'token': 'groups', 'allow_seq_scan': True}
        computed = await post(r, f'/api/datasets/{dataset_id}/quality/duplicates/compute', pairs)
        assert computed.status_code == 200, computed.text
        assert computed.json()['pairs_written'] >= 1, computed.text
        status, body = await change(r, dataset_id, 'code', 'number')
        assert status == 202, (status, body)
        before = await codes(r, dataset_id)
        response = await post(
            r,
            f'/api/datasets/{dataset_id}/quality/duplicates/finalize',
            {'token': 'groups', 'group_field': 'code'},
        )
        assert response.status_code == 409, response.text
        assert await codes(r, dataset_id) == before
        assert await field_type(r, dataset_id, 'code') == 'string'

    regions_world(scenario)


def test_1_12_the_jobs_progress_counts_the_samples_it_walks_not_the_values_it_converts(regions_world):
    """Review 10, nits: half of the 1,001 samples hold a number already (nothing to convert there); while the job is
    unfinished its answer's progress total is the dataset's 1,001 samples, not the 500 values it converts."""

    async def scenario(r):
        count = list_fields.INLINE_SAMPLES + 1
        dataset_id, _ = await texts_of_numbers(r, count, spread=True, every_other_a_number=True)
        status, body = await change(r, dataset_id, 'code', 'number')
        assert status == 202, (status, body)
        job_id = body['job_id']
        kind = await r.database.fetchval('SELECT kind FROM jobs WHERE id = $1', UUID(job_id))
        worker = unit_by_unit(r, kind)
        totals = []
        for _ in range(500):
            if await job_state(r, job_id) not in ('queued', 'running'):
                break
            answer = await r.call(ADMIN, 'GET', f'/api/jobs/{job_id}')
            assert answer.status_code == 200, answer.text
            progress = answer.json()['progress']
            if progress.get('total') is not None:
                totals.append(progress['total'])
                assert progress['done'] is None or progress['done'] <= progress['total'], progress
            assert await worker.run_once(), 'no job to run'
        assert totals, 'while it was unfinished, the job never showed a progress total'
        assert set(totals) == {count}, totals

    regions_world(scenario)


def test_1_12_every_state_between_two_units_of_the_job_fits_and_it_ends_with_the_new_type(regions_world):
    """Between any two units the record is text (the record changes last) and every value fits it; at the end the
    record is number and every value a number in rule 1.2's form."""

    async def scenario(r):
        dataset_id, _, job_id = await asked_as_a_job(r, spread=True)
        kind = await r.database.fetchval('SELECT kind FROM jobs WHERE id = $1', UUID(job_id))
        worker = unit_by_unit(r, kind)
        for _ in range(500):
            if await job_state(r, job_id) not in ('queued', 'running'):
                break
            assert await worker.run_once(), 'no job to run'
            await fits(r, dataset_id)
        assert await job_state(r, job_id) == 'succeeded'
        assert await field_type(r, dataset_id, 'code') == 'number'
        assert await kinds(r, dataset_id, 'code') == {'number'}
        assert await held(r, dataset_id, 's00007.jpg', 'code') == '7.5'

    regions_world(scenario)


def test_1_12_a_cancelled_job_leaves_a_text_field_that_is_right_cannot_be_resumed_and_is_asked_afresh(regions_world):
    """Cancelled before its first unit: it is over, the record is still text and every value fits it; the job cannot
    be resumed; the field takes writes again, and the change asked again is judged afresh (a "cheap" written since
    refuses it). (A stop between units is the test above's: every state between two units fits.)"""

    async def scenario(r):
        dataset_id, ids, job_id = await asked_as_a_job(r)
        cancelled = await post(r, f'/api/jobs/{job_id}/cancel', {})
        assert cancelled.status_code == 200, cancelled.text
        assert await job_state(r, job_id) == 'cancelled'
        assert await field_type(r, dataset_id, 'code') == 'string'
        await fits(r, dataset_id)
        resumed = await post(r, f'/api/jobs/{job_id}/resume', {})
        assert resumed.status_code != 202, resumed.text
        written = await patch(r, dataset_id, ids['s00002.jpg'], {'metadata': {'code': 'cheap'}})
        assert written.status_code == 200, written.text
        status, body = await change(r, dataset_id, 'code', 'number')
        found = refused(status, body, 'code', 'string', 'number')
        assert found['sample'] == {'id': ids['s00002.jpg'], 'filepath': 's00002.jpg'}, found

    regions_world(scenario)
