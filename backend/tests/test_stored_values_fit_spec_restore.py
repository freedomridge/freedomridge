"""Stored values fit their field's type (contract g15, pull request B), part three: a version restore ends as the
repair leaves a dataset (rule 2.2), and a field the repair left takes every write (rule 2.3, review 9 E1). On the HTTP
API signed in with real API tokens (the region tests' world: a database of its own per test, made from this
checkout's schema). Written from the contract, not from the code.

A restore "brings back a version's own values and field types ... and may keep newer samples written under another
type": here a version is saved, the field cleared and written again on a newer sample as another kind, and the
version restored keeping the newer sample (the default). What the release before stored in a version itself is put
in by SQL (a version's snapshot holding a text the promoted field's index admits, or one it would refuse).

Where the contract leaves a point open, these tests read it this way:
- The restore's answer carries `repaired` and `left` as lists, each entry exactly the keys the contract pins (`field`,
  `type_before`, `type_after`, `converted`; `field`, `type`, `kinds`), `kinds` in name order as 1.4's refusal gives
  them; `type_before` is the type the version's record gave the field.
- "Refused before it writes anything": a 409 whose `code` is `restore_needs_index_removed`, naming the field and
  speaking of its index, and nothing of the dataset changes (its samples, field records, statistics, versions).
- 2.2, review 10 B1: a rename or clone JOB of a field holding values its type does not take carries them unjudged
  where its source's type is its target's: the job is asked for through the route (`background`), its units made one
  sample each and run one a time (test_write_keeps_type_spec_jobs: BATCH_SIZE 1, a runner slot whose time slice ends
  after one unit; a field job walks the dataset's samples by id, holding the field or not), and it must succeed with
  every value carried, compared as the database spells it. Where the source's type comes to differ mid-job (the
  source cleared and written again as text), the unit judges and fails the job (state `failed`, the target named,
  resume refused, discard 200), and that unit writes nothing.
- 2.3's new state: the four writes are A's (test_write_keeps_type_spec_stored: a new sample with a fitting value; a
  converting write where the type has one, none here; the planted sample's metadata sent back with another key
  changed; a full statistics refresh), in A's three orders.
"""

from typing import Any

import pytest

from backend import index_jobs
from backend.tests import job_helpers, test_regions_spec, test_upgrade_paths
from backend.tests import test_write_keeps_type_spec as spec
from backend.tests.test_access_rule_spec import ADMIN
from backend.tests.test_regions_spec import Regions, post
from backend.tests.test_write_keeps_type_spec import Metadata, add, everything, field_type, held, make, plant
from backend.tests.test_write_keeps_type_spec_jobs import (
    asked,
    clear,
    failed_for_good,
    field_job,
    one_unit_a_run,
    run_out,
    sources,
    through_s1,
    write,
)
from backend.tests.test_write_keeps_type_spec_stored import ACTIONS, ORDERS, Planted, State

database = test_upgrade_paths.database
regions_world = test_regions_spec.regions_world
pytestmark = spec.pytestmark


# --- 2.2: a version restore ends as the repair leaves a dataset ---


async def restored_over_a_newer_sample(r: Regions, first: dict[str, Metadata], newer: Any) -> tuple[int, Any]:
    """`first` written and saved as a version; the field `n` cleared, then written as `newer` on a newer sample (so
    another kind, under the type that write gives it); the version restored keeping the newer sample. The dataset's
    id and the restore's answer."""
    dataset_id, _ = await make(r, 'restore', first)
    version = await post(r, f'/api/datasets/{dataset_id}/versions', {'name': 'saved'})
    assert version.status_code == 200, version.text
    cleared = await post(r, f'/api/datasets/{dataset_id}/fields/n/clear', {})
    assert cleared.status_code == 200, cleared.text
    written = await add(r, dataset_id, {'newer.jpg': {'n': newer}})
    assert written.status_code == 200, written.text
    response = await post(r, f"/api/datasets/{dataset_id}/versions/{version.json()['id']}/revert", {})
    assert response.status_code == 200, response.text
    return dataset_id, response.json()


def test_2_2_a_restore_that_brings_back_a_text_that_converts_converts_it_and_names_it_repaired(regions_world):
    """The version's number field `n`, restored over a newer "4": the type stays, "4" is the number 4, and the answer
    names `n` repaired (number to number, one converted), nothing left."""

    async def scenario(r):
        dataset_id, answer = await restored_over_a_newer_sample(r, {'s1.jpg': {'n': 1}, 's2.jpg': {'n': 2}}, '4')
        assert await field_type(r, dataset_id, 'n') == 'number'
        assert await held(r, dataset_id, 'newer.jpg', 'n') == '4'
        assert answer.get('repaired') == [
            {'field': 'n', 'type_before': 'number', 'type_after': 'number', 'converted': 1},
        ], answer
        assert answer.get('left') == [], answer

    regions_world(scenario)


def test_2_2_a_restore_that_brings_back_a_text_among_numbers_makes_a_text_field_and_names_it_repaired(regions_world):
    """Restored over a newer "x": one type takes every value as stored, text; no value touched; the answer names `n`
    repaired (number to string, none converted)."""

    async def scenario(r):
        dataset_id, answer = await restored_over_a_newer_sample(r, {'s1.jpg': {'n': 1}, 's2.jpg': {'n': 2}}, 'x')
        assert await field_type(r, dataset_id, 'n') == 'string'
        assert [await held(r, dataset_id, name, 'n') for name in ('s1.jpg', 's2.jpg', 'newer.jpg')] == ['1', '2', '"x"']
        assert answer.get('repaired') == [
            {'field': 'n', 'type_before': 'number', 'type_after': 'string', 'converted': 0},
        ], answer
        assert answer.get('left') == [], answer

    regions_world(scenario)


def test_2_2_a_restore_that_brings_back_a_list_among_texts_leaves_the_field_and_names_it_left(regions_world):
    """The version's text field `n`, restored over a newer list: no type takes them all; the field is left, record and
    values, and the answer names it left with the kinds it holds."""

    async def scenario(r):
        dataset_id, answer = await restored_over_a_newer_sample(r, {'s1.jpg': {'n': 'a'}, 's2.jpg': {'n': 'b'}}, ['x'])
        assert await field_type(r, dataset_id, 'n') == 'string'
        assert [await held(r, dataset_id, name, 'n') for name in ('s1.jpg', 's2.jpg', 'newer.jpg')] == [
            '"a"',
            '"b"',
            '["x"]',
        ]
        assert answer.get('left') == [{'field': 'n', 'type': 'string', 'kinds': ['list', 'string']}], answer
        assert answer.get('repaired') == [], answer

    regions_world(scenario)


async def promoted_with_a_version_holding(r: Regions, text: str) -> tuple[int, int]:
    """The number field `score` on s1 and s2, a version saved, the version's s2 holding `text` (put in by SQL, as a
    version saved before this release may), and `score` indexed since."""
    dataset_id, ids = await make(r, 'restore-indexed', {'s1.jpg': {'score': 1}, 's2.jpg': {'score': 2}})
    version = await post(r, f'/api/datasets/{dataset_id}/versions', {'name': 'saved'})
    assert version.status_code == 200, version.text
    version_id = version.json()['id']
    await r.database.execute(
        'UPDATE version_snapshots SET metadata = metadata || $3::jsonb WHERE version_id = $1 AND sample_id = $2',
        version_id,
        ids['s2.jpg'],
        {'score': text},
    )
    asked = await r.call(ADMIN, 'POST', f'/api/datasets/{dataset_id}/fields/score/promote', params={'wait': 'false'})
    assert asked.status_code in (200, 202), asked.text
    assert (await job_helpers.finish(r.database, index_jobs.FIELD_KIND))['state'] == 'succeeded'
    return dataset_id, version_id


@pytest.mark.parametrize(
    'text',
    ['07', 'abc'],
    ids=['a-text-the-index-admits-that-would-make-the-field-text', 'a-text-the-index-would-refuse'],
)
def test_2_2_a_restore_that_would_have_to_change_a_promoted_fields_type_is_refused_before_it_writes(
    regions_world,
    text,
):
    """The version brings back a text among the indexed field's numbers: "07" (its index reads it, the repair would
    make the field text) or "abc" (its index refuses it). The restore answers 409 `restore_needs_index_removed`,
    naming the field and its index, and nothing of the dataset changes."""

    async def scenario(r):
        dataset_id, version_id = await promoted_with_a_version_holding(r, text)
        before = await everything(r, dataset_id)
        versions_before = await r.database.fetchval(
            'SELECT count(*) FROM dataset_versions WHERE dataset_id = $1',
            dataset_id,
        )
        response = await post(r, f'/api/datasets/{dataset_id}/versions/{version_id}/revert', {})
        assert response.status_code == 409, response.text
        body = response.json()
        assert body.get('code') == 'restore_needs_index_removed', body
        assert 'score' in response.text and 'index' in response.text.lower(), body
        assert await everything(r, dataset_id) == before
        assert (
            await r.database.fetchval('SELECT count(*) FROM dataset_versions WHERE dataset_id = $1', dataset_id)
            == versions_before
        )

    regions_world(scenario)


# --- 2.3, review 9 E1: a field the repair left takes every write ---


async def left_text_field(r: Regions) -> Planted:
    """The text field `remark` with one list among its texts (put in by SQL)."""
    rows: dict[str, Metadata] = {f'{name}.jpg': {'remark': name, 'note': name} for name in ('a', 'b', 'c')}
    dataset_id, ids = await make(r, 'left-text', rows)
    await plant(r, ids['c.jpg'], 'remark', ['x'])
    return Planted(dataset_id, ids, 'remark', 'c.jpg', ['x'])


async def left_list_field(r: Regions) -> Planted:
    """The list field `labels` with one text among its lists (put in by SQL)."""
    rows: dict[str, Metadata] = {f'{name}.jpg': {'labels': [name], 'note': name} for name in ('a', 'b', 'c')}
    dataset_id, ids = await make(r, 'left-list', rows)
    await plant(r, ids['c.jpg'], 'labels', 'x')
    return Planted(dataset_id, ids, 'labels', 'c.jpg', 'x')


LEFT = [
    State('a-list-among-texts-in-a-text-field', left_text_field, 'd', None),
    State('a-text-among-lists-in-a-list-field', left_list_field, ['d'], None),
]


@pytest.mark.parametrize('order', list(ORDERS))
@pytest.mark.parametrize('state', LEFT, ids=[state.name for state in LEFT])
def test_2_3_a_field_the_repair_left_blocks_no_write(regions_world, state, order):
    """A correct write, the stored value sent back unchanged and a statistics refresh, in each order, each answering
    as rule 1 says; the planted value stays as it was."""

    async def scenario(r):
        planted = await state.plant(r)
        stored = await held(r, planted.dataset_id, planted.at, planted.field)
        for step, action in enumerate(ORDERS[order]):
            if action == 'converting' and state.converting is None:
                continue  # nothing converts into this type
            await ACTIONS[action](r, state, planted, step)
        assert await held(r, planted.dataset_id, planted.at, planted.field) == stored

    regions_world(scenario)


# --- 2.2, review 10 B1: a rename's or clone's unit judges only where the source's type differs from the target's ---

# A field holding one value its type does not take among values that fit (the field the repair left, both forms; a text
# in a number field, as 2.3 has it): the field, its type, the sample holding the stray, its fitting value at first and
# the stray put in by SQL.
CARRIED: dict[str, tuple[str, str, Any, Any]] = {
    'a-list-among-texts-in-a-text-field': ('remark', 'string', 'b', ['x']),
    'a-text-among-lists-in-a-list-field': ('labels', 'list', ['b'], 'x'),
    'a-text-in-a-number-field': ('n', 'number', 2, 'cheap'),
}
FITTING = {'string': ('a', 'c'), 'list': (['a'], ['c']), 'number': (1, 3)}


@pytest.mark.parametrize('operation', ['rename', 'clone'])
@pytest.mark.parametrize('case', list(CARRIED))
def test_2_2_a_field_job_carries_old_values_unjudged_where_the_sources_type_is_the_targets(
    regions_world,
    case,
    operation,
):
    """Review 10, B1: a rename or clone job of such a field, run a unit at a time, runs to its end: succeeded, every
    value carried as it was stored (the stray among them), the target with the source's type, and for a rename the
    source gone. Never a job failed half way with the dataset half renamed."""

    async def scenario(r):
        field, kind, fitting, stray = CARRIED[case]
        first, last = FITTING[kind]
        rows: dict[str, Metadata] = {
            's0.jpg': {'note': 'n0'},
            's1.jpg': {field: first},
            's2.jpg': {field: fitting},
            's3.jpg': {field: last},
        }
        dataset_id, ids = await make(r, 'carried', rows)
        assert await field_type(r, dataset_id, field) == kind
        await plant(r, ids['s2.jpg'], field, stray)
        before = {name: await held(r, dataset_id, name, field) for name in rows}
        worker = one_unit_a_run(r)
        job_id = await asked(r, dataset_id, f'fields/{field}/{operation}', {'new_name': 'moved', 'background': True})
        assert await run_out(r, worker, job_id) == 'succeeded'
        assert {name: await held(r, dataset_id, name, 'moved') for name in rows} == before
        assert await field_type(r, dataset_id, 'moved') == kind
        if operation == 'rename':
            assert {name: await held(r, dataset_id, name, field) for name in rows} == dict.fromkeys(rows)
            assert await field_type(r, dataset_id, field) is None
        else:
            assert {name: await held(r, dataset_id, name, field) for name in rows} == before

    regions_world(scenario)


@pytest.mark.parametrize('operation', ['rename', 'clone'])
def test_2_2_a_field_jobs_source_cleared_and_written_again_as_another_type_fails_the_job(regions_world, operation):
    """Review 10, B1 (the case K1's tests leave out: the source, not the target, changes): after s1's unit the source
    `src` is cleared and written again as text on s2, so its type is no longer the target's. s2's unit judges the
    text it would copy into the number field `dst`, fails the job, and writes nothing."""

    async def scenario(r):
        dataset_id, ids = await sources(r)
        worker = one_unit_a_run(r)
        job_id = await field_job(r, dataset_id, operation)
        await through_s1(r, worker, job_id, dataset_id, operation)
        await clear(r, dataset_id, 'src')
        await write(r, dataset_id, ids['s2.jpg'], {'metadata': {'src': 'x'}})
        assert await field_type(r, dataset_id, 'src') == 'string'
        await failed_for_good(r, worker, job_id, 'dst')
        assert (await held(r, dataset_id, 's2.jpg', 'dst'), await held(r, dataset_id, 's2.jpg', 'src')) == (None, '"x"')
        assert await held(r, dataset_id, 's1.jpg', 'dst') == '1'  # the unit before stays
        assert await field_type(r, dataset_id, 'dst') == 'number'

    regions_world(scenario)
