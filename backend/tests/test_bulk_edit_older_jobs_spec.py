"""A bulk job that a release before the check queued is asked too, whenever the runner takes it up (contract g51a,
rule 2).

Written from the contract and from what the release before does, not from the change. A request is refused when its
filter is not complete, but a job may be in the queue already when the server is upgraded: one that has not begun, one
that was in the middle of its work, or one that was stopped and can be resumed. Such a job ends refused, in words that
say to discard it, and nothing more is changed: what its finished units changed stays. A job of an earlier release whose
filter is complete does its work as it would have, also when a field has come since that has the compiler refuse the
same condition today: the job is asked only whether its filter is complete, and goes on with what it stored. A filter
that is not complete is refused all the same when it holds such a condition too. And a job this release has accepted is
never refused by it, whatever fields the dataset has been given since.

How the earlier release's job is placed: through the queue's own `job_queue.enqueue_job`, with the arguments that
release's `submit` gave it, written out here: what the request asked for, the filter, and the SQL it compiled the filter
to, where a condition without a value is TRUE. Release 3.4.0 queued a tag, a set and a mirror's own; 3.3.0 also a delete
by such a filter. `test_2_a_job_placed_here_is_what_the_queue_holds_for_a_request` compares such a row with the one a
request leaves. A stopped job is that row as the runner leaves it at a cancel: before its first unit, or after a unit of
three samples whose checkpoint and changes are there.

A job in the middle of its work is the row with that checkpoint in one of the two states a server that goes away leaves
it in. Stopped in order, the runner ends its unit and gives the job back: `queued`, with a `started_at` and no lease.
Killed, it leaves the job `running`, under a lease that runs out; the next claim of any runner queues it again.
`test_2_a_job_placed_in_the_middle_is_what_a_server_leaves` compares both with what a runner here leaves.

The contract is open on whether a stopped job is refused by the answer to Resume or by the job it starts again: these
tests take either.
"""

import json
import os
import re
from typing import Any, NamedTuple

import pytest

from backend import bulk_jobs, job_queue
from backend.routers import datasets
from backend.tests import test_bulk_edit_never_everything_spec as edits
from backend.tests.test_access_rule_spec import ADMIN
from backend.tests.test_bulk_delete_by_rows_spec import CORN, IMAGES, both
from backend.tests.test_bulk_edit_never_everything_spec import COUNTS, OWN, Server, change, due, edit, words
from backend.tests.test_bulk_finding_phase_spec import run_slot
from backend.tests.test_bulk_never_silent_everything_spec import (
    EVERY,
    NO_IDS,
    ON_OBJECTS,
    TOKEN,
    UNFINISHED,
    VECTORS,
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
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)

# --- The job an earlier release queued ---

# What each request asks for, as the job keeps it (an edit's other keys are its route's defaults).
ASKED: dict[str, dict[str, Any]] = {
    'tag': {'operation': 'tag', 'add_tags': ['done'], 'remove_tags': [], 'field_name': 'tags'},
    'own tag': {
        'operation': 'tag',
        'add_tags': ['done'],
        'remove_tags': [],
        'field_name': '@local.tags',
        'local': True,
    },
    'set': {'operation': 'set', 'metadata': {'done': True}, 'remove_metadata_keys': [], 'per_sample': False},
    'own set': {
        'operation': 'set',
        'metadata': {'done': True},
        'remove_metadata_keys': [],
        'per_sample': False,
        'local': True,
    },
    'delete': {'operation': 'delete'},
    'vectors': {'operation': 'delete_embeddings', 'field_name': VECTORS},
}


async def placed(server: Server, operation: str, filters: dict[str, Any]) -> str:
    """The id of a job by this filter, as an earlier release's request left it in the queue."""
    values: list = []
    predicate = 'TRUE'
    if filters:
        arrays = await datasets.get_dataset_array_columns(1)
        predicate, _ = datasets.parse_filter_node(filters, values, 1, None, None, 1, array_columns=arrays)
    asked = dict(ASKED[operation])
    if asked['operation'] == 'set':  # the request gave a field new to the dataset its type
        name, origin = ('done', 'metadata') if operation == 'set' else ('@local.done', 'local')
        async with server.database.pool.acquire() as connection, connection.transaction():
            await connection.execute("SELECT set_config('fridge.mirror_local', '1', TRUE)")
            await connection.execute(
                "INSERT INTO dataset_fields (dataset_id, field_name, field_type, origin) VALUES (1, $1, 'boolean', $2)",
                name,
                origin,
            )
        asked['registered'] = ['done']
    job = await job_queue.enqueue_job(
        server.database.pool,
        bulk_jobs.KIND,
        dataset_id=1,
        created_by=ADMIN,
        args={
            **asked,
            'selection_token': None,
            'excluded_ids': [],
            'filters': filters,
            'background': False,
            'explicit': False,
            'predicate': predicate,
            'typed_predicate_args': ['list', [['value', value] for value in values]],
            'stale_lassos': [],
            **({} if operation == 'delete' else {'maps_without_3d_layout': []}),  # 3.3.0 had no 3D layouts
            'whole_field': operation == 'vectors' and filters == {},
        },
        barrier={'max_id': max(EVERY)},
    )
    return str(job['id'])


async def cancel(server: Server, job_id: str) -> None:
    """The job, waiting in the queue for its first unit or its next, stopped by its own route."""
    answer = await server.post(f'/jobs/{job_id}/cancel', None)
    assert (answer.status, answer.body['state']) == (200, 'cancelled'), answer


FIRST_UNIT = (1, 2, 3)
# A job after its first unit, by who ended the runner's work on it: a person's cancel, the server's own stop, or
# nobody: the server was killed an hour ago, and the lease of a minute ran out.
AFTER_A_UNIT = {
    'cancelled': "state = 'cancelled', finished_at = clock_timestamp()",
    'server stopped': "state = 'queued'",
    'server killed': """state = 'running', worker_id = 'a-server-that-is-gone', lease_token = gen_random_uuid(),
                        heartbeat_at = clock_timestamp() - interval '61 minutes',
                        lease_expires_at = clock_timestamp() - interval '60 minutes'""",
}


async def after_a_unit(
    server: Server,
    operation: str,
    job_id: str,
    ended: str,
    unit: tuple[int, ...] = FIRST_UNIT,
) -> None:
    """Its first unit, of these samples, is done (each kind of edit leaves its mark), and its work ended there."""
    first = {
        'tag': "UPDATE samples SET tags = '{done}' WHERE id = ANY($1::int[])",
        'set': 'UPDATE samples SET metadata = metadata || \'{"done": true}\' WHERE id = ANY($1::int[])',
        'delete': 'DELETE FROM samples WHERE id = ANY($1::int[]) OR parent_id = ANY($1::int[])',
        'vectors': 'DELETE FROM embeddings WHERE sample_id = ANY($1::int[])',
    }[operation]
    await server.database.execute(first, list(unit))
    done = len(unit)
    checkpoint = {'cursor': unit[-1], 'examined': done, 'last_unit_rows': done, 'affected': done}
    checkpoint |= {'size': 1000, 'window': 1000}
    if operation == 'delete':
        checkpoint['objects'] = sum(image in unit for image, _ in ON_OBJECTS.values())
    await server.database.execute(
        f"""UPDATE jobs SET {AFTER_A_UNIT[ended]}, checkpoint = $2, progress_done = $3, attempt = 1,
                  started_at = clock_timestamp() - interval '62 minutes' WHERE id = $1::uuid""",
        job_id,
        checkpoint,
        done,
    )
    await server.database.execute(
        'UPDATE job_controls SET cancel_requested = $2 WHERE job_id = $1::uuid',
        job_id,
        ended == 'cancelled',
    )


async def what_it_says(server: Server, job_id: str) -> tuple[str, str]:
    """A job's state, and all that a person reads of it: its error and its message."""
    response = await server.client.get(f'/api/jobs/{job_id}', headers={'Authorization': f'Bearer {server.token}'})
    status = response.json()
    return status['state'], f"{json.dumps(status.get('error'))} {status['progress'].get('message')}"


async def require_refused(server: Server, job_id: str, condition: tuple[str, ...], *, resume: bool) -> None:
    """The job, started or resumed, ends refused: nothing is changed by it, it says what its filter lacks and to discard
    it, and discarding it frees the dataset. One that does its work fails the test with what it changed."""
    before = await server.stored()
    said = ''
    if resume:
        answer = await server.post(f'/jobs/{job_id}/resume', None)
        said = answer.said if answer.status >= 400 else ''
    if not said:
        await server.run_the_job()
    state, says = await what_it_says(server, job_id)
    changed = change(before, await server.stored())
    assert (changed.samples, changed.vectors) == (set(), set()), f'the job is {state}, it says {says}; it did {changed}'
    assert state in ('failed', 'cancelled'), says
    said = said or says
    missing = [pattern for pattern in (*words(*condition), 'discard') if not re.search(pattern, said, re.IGNORECASE)]
    assert missing == [], said
    discarded = await server.post(f'/jobs/{job_id}/discard', None)
    assert (discarded.status, discarded.body.get('discarded')) == (200, True), discarded
    async with server.database.pool.acquire() as connection:
        await bulk_jobs.require_no_pending_bulk(connection, 1)


# --- Rule 2: it ends refused ---


class Older(NamedTuple):
    filters: dict[str, Any]
    condition: tuple[str, ...]


OLDER = {
    'a condition without a value': Older(UNFINISHED, ('score', '<')),
    'one beside a complete one': Older(both(IMAGES, UNFINISHED), ('score', '<')),
    'an empty exclusion': Older(negated(NO_IDS), ('id', 'in')),
    'a NOT of a selection with an empty token': Older(negated(selection('')), ('id', 'in_selection')),
}
OPERATIONS = ('tag', 'set', 'delete', 'vectors', 'own tag', 'own set')


@pytest.mark.parametrize('form', OLDER)
@pytest.mark.parametrize('operation', OPERATIONS)
def test_2_a_job_queued_before_the_check_ends_refused_when_it_starts(served, operation, form):
    async def scenario(server):
        job_id = await placed(server, operation, OLDER[form].filters)
        await require_refused(server, job_id, OLDER[form].condition, resume=False)

    served(scenario, mirror=operation in OWN)


@pytest.mark.parametrize('form', ['a condition without a value', 'an empty exclusion'])
@pytest.mark.parametrize('operation', OPERATIONS)
def test_2_a_job_stopped_before_it_began_is_refused_when_it_is_resumed(served, operation, form):
    async def scenario(server):
        job_id = await placed(server, operation, OLDER[form].filters)
        await cancel(server, job_id)
        await require_refused(server, job_id, OLDER[form].condition, resume=True)

    served(scenario, mirror=operation in OWN)


@pytest.mark.parametrize('operation', ['tag', 'set', 'delete', 'vectors'])
def test_2_a_job_stopped_part_way_changes_nothing_more_when_it_is_resumed(served, operation):
    """The three samples of its first unit stay as it left them; the rest are as they were."""

    async def scenario(server):
        job_id = await placed(server, operation, UNFINISHED)
        await after_a_unit(server, operation, job_id, 'cancelled')
        await require_refused(server, job_id, ('score', '<'), resume=True)

    served(scenario)


@pytest.mark.parametrize('ended', ['server stopped', 'server killed'])
@pytest.mark.parametrize('operation', ['tag', 'set', 'delete', 'vectors'])
def test_2_a_job_in_the_middle_of_its_work_at_the_upgrade_changes_nothing_more(served, operation, ended):
    """The runner of the upgraded server takes it up again by itself: nobody resumes it."""

    async def scenario(server):
        job_id = await placed(server, operation, UNFINISHED)
        await after_a_unit(server, operation, job_id, ended)
        await require_refused(server, job_id, ('score', '<'), resume=False)

    served(scenario)


# --- What stays: an earlier release's job whose filter is complete ---

COMPLETE = {
    'every sample': ({}, EVERY),
    'a filter': (CORN, {1, 2, 3}),
    'a filter true of every sample by its data': (score('>=', 0), EVERY),
    'an empty list by itself': (score('in', []), set()),
}


@pytest.mark.parametrize(
    ('operation', 'form', 'resume'),
    [
        *[(operation, form, False) for operation in OPERATIONS for form in COMPLETE],
        *[(operation, 'a filter', True) for operation in OPERATIONS],
    ],
)
def test_2_a_job_of_an_earlier_release_with_a_complete_filter_does_its_work(served, operation, form, resume):
    async def scenario(server):
        filters, selected = COMPLETE[form]
        before = await server.stored()
        job_id = await placed(server, operation, filters)
        if resume:
            await cancel(server, job_id)
            assert (await server.post(f'/jobs/{job_id}/resume', None)).status == 202
        job = await server.run_the_job()
        assert (str(job['id']), job['state']) == (job_id, 'succeeded'), job['error']
        assert change(before, await server.stored()) == due(operation, selected)

    served(scenario, mirror=operation in OWN)


def test_2_a_job_by_a_live_selection_resumed_after_its_two_hours_does_its_work(served):
    """Its filter is complete, and the selection is pinned with the job: the check does not ask for a selection that a
    request could still use."""

    async def scenario(server):
        await select(server.database, {4, 11})
        before = await server.stored()
        answer = await server.ask('tag', {'filters': both(IMAGES, negated(selection(TOKEN)))})
        assert answer.status == 202, answer
        await cancel(server, answer.body['job_id'])
        await three_hours_pass(server.database)
        await clean_up_selections(server.database)
        assert (await server.post(f"/jobs/{answer.body['job_id']}/resume", None)).status == 202
        job = await server.run_the_job()
        assert job['state'] == 'succeeded', job['error']
        assert change(before, await server.stored()) == due('tag', {1, 2, 3})

    served(scenario)


# --- What stays: a job this release has accepted ---

# The filters are of corn, or of corn beside a condition on a field the dataset does not have yet. That condition is a
# comparison of texts when the job is accepted. Once the dataset has a field of the name, a list or dates, the same
# condition is one the compiler refuses to read: asked for afresh, the edit is refused.
REFUSED_TODAY: dict[str, dict[str, Any]] = {
    'a list field the filter names': leaf('reviewers.rank', '>', 'gold'),
    'a plain field the filter names': leaf('seen_on', '>', 'spring'),
}
LATER: dict[str, dict[str, Any]] = {
    'a list field': CORN,
    'a plain field': CORN,
    **{later: both(CORN, condition, logic='OR') for later, condition in REFUSED_TODAY.items()},
}


async def add_a_field(server: Server, later: str) -> None:
    if later.startswith('a list field'):
        added = await server.post('/datasets/1/array-fields', {'field_name': 'reviewers'})
        name, kind = 'reviewers', 'list'
    else:  # a sample the job doesn't change is given the first value of it
        value = {'sample_ids': [4], 'metadata': {'seen_on': '2026-01-01'}}
        added = await server.post('/datasets/1/samples/bulk-set', value)
        name, kind = 'seen_on', 'datetime'
    assert added.status == 200, added
    found = 'SELECT field_type FROM dataset_fields WHERE dataset_id = 1 AND field_name = $1'
    assert await server.database.fetchval(found, name) == kind


@pytest.mark.parametrize(
    ('operation', 'later', 'resume'),
    [
        *[(operation, later, True) for operation in ('tag', 'set', 'delete', 'vectors') for later in LATER],
        *[('tag', later, False) for later in LATER],
    ],
)
def test_2_a_job_this_release_accepted_ends_its_work_whatever_fields_came_since(
    served,
    monkeypatch,
    operation,
    later,
    resume,
):
    """Accepted by a request, stopped after a unit of at most two samples (by a cancel, or with the server), and taken
    up again when the dataset has one field more: it changes what it was accepted for."""

    async def scenario(server):
        monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 2)
        filters, before = LATER[later], await server.stored()
        accepted = await server.ask(operation, {'filters': filters})
        assert accepted.status == 202, accepted
        job_id = accepted.body['job_id']
        unit = await run_slot(server.database)
        assert (str(unit['id']), unit['state']) == (job_id, 'queued') and unit['started_at'] is not None, unit
        first = change(before, await server.stored())
        whole = due(operation, {1, 2, 3})
        assert (first.samples or first.vectors) and first != whole, f'not part of its work: {first}'
        if resume:
            await cancel(server, job_id)
        await add_a_field(server, later)
        middle = await server.stored()
        if resume:
            answer = await server.post(f'/jobs/{job_id}/resume', None)
            assert answer.status == 202, answer
        job = await server.run_the_job()
        rest = change(middle, await server.stored())
        assert (str(job['id']), job['state']) == (job_id, 'succeeded'), job['error']
        assert (first.samples | rest.samples, first.vectors | rest.vectors) == whole
        if 'names' in later:  # the control: it is this field that would have the edit refused
            again = await server.ask('delete', {'filters': filters})
            assert again.status == 400, again

    served(scenario)


# --- An earlier release's job, and a field that came while it waited ---

# Where the upgraded server finds the job: in the queue, stopped by a person before or after its first unit, or in the
# middle of its work (AFTER_A_UNIT). The unit is of two samples of corn, so the third is still to do.
STATES = ('not begun', 'stopped before it began', *AFTER_A_UNIT)
TO_BE_RESUMED = ('stopped before it began', 'cancelled')


async def bring_to(server: Server, operation: str, job_id: str, state: str) -> None:
    if state == 'stopped before it began':
        await cancel(server, job_id)
    elif state != 'not begun':
        await after_a_unit(server, operation, job_id, state, (1, 2))


@pytest.mark.parametrize('later', REFUSED_TODAY)
@pytest.mark.parametrize(
    ('operation', 'state'),
    [
        *[(operation, state) for operation in ('tag', 'delete') for state in STATES],
        *[(operation, 'not begun') for operation in ('set', 'vectors')],
    ],
)
def test_2_an_earlier_releases_job_ends_its_work_though_its_condition_is_refused_today(
    served,
    operation,
    state,
    later,
):
    """Its filter is complete, and nothing in its row says that anyone has checked it. The compiler refuses the same
    condition since the field came: that is not this check's to refuse, and the job changes what its stored condition
    selects."""

    async def scenario(server):
        filters, before = LATER[later], await server.stored()
        job_id = await placed(server, operation, filters)
        await bring_to(server, operation, job_id, state)
        first = change(before, await server.stored())
        await add_a_field(server, later)
        middle = await server.stored()
        if state in TO_BE_RESUMED:
            answer = await server.post(f'/jobs/{job_id}/resume', None)
            assert answer.status == 202, answer
        job = await server.run_the_job()
        rest = change(middle, await server.stored())
        assert (str(job['id']), job['state']) == (job_id, 'succeeded'), job['error']
        assert rest.samples or rest.vectors, 'the job had nothing left to do'
        assert (first.samples | rest.samples, first.vectors | rest.vectors) == due(operation, {1, 2, 3})
        assert job['result'][COUNTS.get(operation, 'updated_count')] == 3, job['result']
        again = await server.ask('delete', {'filters': filters})  # the control: asked for afresh it is refused
        assert again.status == 400, again

    served(scenario)


@pytest.mark.parametrize('later', REFUSED_TODAY)
@pytest.mark.parametrize('order', ['unfilled first', 'unfilled last'])
@pytest.mark.parametrize(
    ('operation', 'state'),
    [*[('tag', state) for state in STATES], ('delete', 'not begun')],
)
def test_2_an_unfilled_condition_beside_one_that_is_refused_today_is_refused(served, operation, state, order, later):
    """Whichever of the two the compiler meets first, the job is refused for the one that has no value."""

    async def scenario(server):
        conditions = [UNFINISHED, REFUSED_TODAY[later]]
        if order == 'unfilled last':
            conditions.reverse()
        job_id = await placed(server, operation, both(*conditions, logic='OR'))
        await bring_to(server, operation, job_id, state)
        await add_a_field(server, later)
        await require_refused(server, job_id, ('score', '<'), resume=state in TO_BE_RESUMED)

    served(scenario)


@pytest.mark.parametrize('ended', ['server stopped', 'server killed'])
def test_2_a_job_placed_in_the_middle_is_what_a_server_leaves(served, monkeypatch, ended):
    """The job of a request after one unit of three samples in a runner's slot that stops there; and, killed, after its
    next claim."""

    async def scenario(server):
        monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 3)
        filters = both(IMAGES, score('>', 0))
        accepted = await server.ask('tag', {'filters': filters})
        assert accepted.status == 202, accepted
        left = await run_slot(server.database)
        if ended == 'server killed':
            claimed = await job_queue.claim_job(server.database.pool, 'a-server', kinds=[bulk_jobs.KIND])
            assert claimed is not None
            left = dict(await server.database.fetchrow('SELECT * FROM jobs WHERE id = $1', claimed['id']))
        await server.database.execute('DELETE FROM jobs WHERE id = $1', left['id'])  # one begun job a dataset
        job_id = await placed(server, 'tag', filters)
        await after_a_unit(server, 'tag', job_id, ended)
        here = dict(await server.database.fetchrow('SELECT * FROM jobs WHERE id = $1::uuid', job_id))
        for column in ('state', 'progress_done', 'failures', 'error'):
            assert here[column] == left[column], column
        for column in ('started_at', 'finished_at', 'lease_token', 'lease_expires_at'):
            assert (here[column] is None) == (left[column] is None), column
        sizes = {'size', 'window'}  # how much the next unit takes, which the smaller units of this test set
        assert here['checkpoint'].keys() <= left['checkpoint'].keys()
        for key in here['checkpoint'].keys() - sizes:
            assert here['checkpoint'][key] == left['checkpoint'][key], key

    served(scenario)


@pytest.mark.parametrize('operation', OPERATIONS)
def test_2_a_job_placed_here_is_what_the_queue_holds_for_a_request(served, operation):
    """The same complete filter, asked for with a request and placed: the two rows say the same, but for what a later
    release may have added to its own."""

    async def scenario(server):
        path, asked = edit(operation, 'done')
        answer = await server.post(f'/datasets/1{path}', {**asked, 'filters': both(CORN, score('>', 1))})
        assert answer.status == 202, answer
        await server.database.execute("DELETE FROM dataset_fields WHERE dataset_id = 1 AND field_name LIKE '%done'")
        job_id = await placed(server, operation, both(CORN, score('>', 1)))
        columns = 'args, barrier, checkpoint, state, lane, placement, resources, created_by, dedupe_key, dedupe_owner'
        query = f'SELECT {columns} FROM jobs WHERE id = $1::uuid'
        requested = dict(await server.database.fetchrow(query, answer.body['job_id']))
        here = dict(await server.database.fetchrow(query, job_id))
        more = {key: value for key, value in requested['args'].items() if key not in here['args']}
        requested['args'] = {key: value for key, value in requested['args'].items() if key in here['args']}
        assert here == requested, f'the request adds {more}'

    served(scenario, mirror=operation in OWN)
