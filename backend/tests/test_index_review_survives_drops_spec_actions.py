"""g33 spec, part two: rule 3 through the product's own removal of an index, rule 7 (the Indexes panel's own actions
on an index whose table goes away while they read), D8 for the panel's remove request, and the churn.

How each case is forced, and the fixture and helpers, are in test_index_review_survives_drops_spec.py, whose header
names what its helpers lean on. Rule 7's expected answers are not written down here: each test first runs the same
action on an index whose table is already gone (today's answer for an index that does not exist), and then requires
the overlapped action to answer the same.
"""

import asyncio
import importlib
import json
import time
import uuid
from typing import Any, Dict, List, Optional, cast

import asyncpg
import pytest
from fastapi import HTTPException

from backend.database import Database, init_connection
from backend.tests import test_index_review_survives_drops_spec as first_file
from backend.tests.test_index_review_survives_drops_spec import (
    ADMIN,
    D6_CATALOG,
    FIELD_INDEX,
    PLANS,
    AppRole,
    InForce,
    Observed,
    advisor,
    application_role,
    assert_survived,
    gone_of,
    job_row,
    listed,
    make_worker,
    not_timed_out,
    placed_or_fail,
    report,
    requires_database,
    snapshot_held,
    start_review,
    until,
    waits_on,
    whole_problems,
)

spec_database = first_file.spec_database

# --- What these tests lean on, besides what the first file's header names -------------------------------------------
LEANS_ON: Dict[str, str] = {
    'backend.index_actions.describe': (
        "describe(connection, name): the panel's read of one index; None when there is none"
    ),
    'backend.index_actions.submit_drop': (
        'submit_drop(pool, name, user, definition=, reason=): queue the index_drop job, its describe inside the '
        "queue's transaction (lock timeout 100 ms)"
    ),
    'backend.index_actions.submit_restore': 'submit_restore(pool, name, user): queue the index_restore job',
    'backend.index_actions.drop_handler': (
        'drop_handler(pool): the index_drop job, in two units (records the removal through describe, then drops it '
        'after reading _LOOKUP); a worker whose step budget is spent after one unit runs the first alone. Its '
        'connections come from the pool it is given'
    ),
    'backend.index_actions.restore_handler': (
        'restore_handler(pool): the index_restore job (reads _LOOKUP, then CREATE INDEX CONCURRENTLY); its '
        'connections come from the pool it is given'
    ),
    'backend.index_actions.removals': "removals(connection, dataset_id): the panel's open removals and their state",
    'backend.index_actions.DROP_KIND': "the removal job's kind",
    'backend.index_actions.RESTORE_KIND': "the restore job's kind",
    'backend.index_actions.POLICY': 'the removal and restore jobs\' policy',
    'backend.routers.index_advisor.remove_index': (
        'remove_index(name, RemoveIndex(definition=), wait=, user=): POST /admin/indexes/{name}/remove, reading its '
        "module's db"
    ),
    'backend.routers.index_advisor.RemoveIndex': "the remove request's body",
    'backend.dataset_deletion.sweep_partitions': "sweep_partitions(pool): the product's partition sweep, for the churn",
}


def lean(dotted: str) -> Any:
    module, _, name = dotted.rpartition('.')
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError):
        pytest.fail(f'internal moved: {dotted} ({LEANS_ON.get(dotted) or first_file.LEANS_ON.get(dotted)})')


def actions(name: str) -> Any:
    return lean(f'backend.index_actions.{name}')


REMOVABLE = "CREATE INDEX g33_removable ON samples ((metadata ->> 'g33'))"


def test_the_internals_these_tests_lean_on_are_where_the_header_says():
    for dotted in LEANS_ON:
        lean(dotted)


def drop_worker(spec: Any, pool: Any = None, **options: Any) -> Any:
    kind = actions('DROP_KIND')
    return make_worker(
        spec,
        {kind: actions('drop_handler')(pool or spec.db.pool)},
        {kind: actions('POLICY')},
        **options,
    )


def restore_worker(spec: Any, pool: Any = None) -> Any:
    kind = actions('RESTORE_KIND')
    return make_worker(spec, {kind: actions('restore_handler')(pool or spec.db.pool)}, {kind: actions('POLICY')})


async def definition_of(spec: Any, name: str) -> Any:
    return await spec.db.fetchval(
        'SELECT pg_get_indexdef(c.oid) FROM pg_class c WHERE c.relname = $1 '
        'AND c.relnamespace = current_schema()::regnamespace',
        name,
    )


async def removal_open_and_restorable(spec: Any, name: str, definition: str, review: Dict[str, Any]) -> None:
    """Rule 3: the removal the review overlapped is still open, shown as removed, and restores the index as it was."""
    record = await spec.db.fetchrow('SELECT * FROM removed_indexes WHERE index_name = $1', name)
    assert record is not None and record['restored_at'] is None and record['closed_at'] is None, (
        f'rule 3: the removal record is not open: {dict(record) if record else None}'
    )
    assert record['dropped_at'] is not None, 'precondition: the removal did not finish its drop'
    assert review['recreated'] == [], f"rule 3: the review closed removals as re-created: {review['recreated']}"
    async with spec.db.pool.acquire() as connection:
        shown = await actions('removals')(connection, None)
    assert [(item['index_name'], item['state']) for item in shown] == [(name, 'removed')], f'rule 3: {shown}'
    restore = await actions('submit_restore')(spec.db.pool, name, ADMIN)
    await restore_worker(spec).run_once()
    restored = await job_row(spec, restore['id'])
    assert restored['state'] == 'succeeded', f'rule 3: the removal could not be restored: {restored["error"]}'
    assert await definition_of(spec, name) == definition, 'rule 3: the restored index is not the removed one'


# --- Rule 3: a review overlapping the product's own removal ---------------------------------------------------------


@requires_database
def test_rule3_a_review_overlapping_the_products_removal_between_its_snapshot_and_its_listing(spec_database):
    """The index_drop job's DROP INDEX CONCURRENTLY runs to its end after the review took its snapshot (the removal
    already recorded, its drop not yet started) and before the listing is sent."""

    async def scenario(spec):
        await spec.db.execute(REMOVABLE)
        gone = await gone_of(spec, indexes=['g33_removable'])
        definition = await definition_of(spec, 'g33_removable')
        job = await actions('submit_drop')(spec.db.pool, 'g33_removable', ADMIN, definition=definition, reason='unused')
        dropping = drop_worker(spec, step_budget_seconds=0.001)
        await dropping.run_once()
        recorded = await job_row(spec, job['id'])
        assert recorded['state'] == 'queued' and (recorded['checkpoint'] or {}).get('phase') == 'drop', (
            f"precondition: the removal's first unit did not record it alone: {recorded['state']} "
            f"{recorded['checkpoint']}"
        )
        watcher = await spec.connect()
        placed: Dict[str, Any] = {}

        async def between(connection, number):
            if number != 1:
                return
            placed.update(await snapshot_held(watcher, connection.get_server_pid()))
            await dropping.run_once()
            ended = await job_row(spec, job['id'])
            placed['removal'] = ended['state']
            placed['done'] = ended['state'] == 'succeeded' and await watcher.fetchval(
                "SELECT to_regclass('g33_removable') IS NULL",
            )

        first = len(spec.snapshots)
        running = await start_review(spec, None, before=between)
        await running.task
        placed_or_fail(running.observed, placed, "the index_drop job's drop between the snapshot and the listing")
        case = 'rule 3: index_drop between snapshot and listing'
        report(f'{case}: placed', **placed)
        review = await assert_survived(spec, running, None, gone, first, case)
        await removal_open_and_restorable(spec, 'g33_removable', definition, review)

    spec_database(scenario)


@requires_database
def test_rule3_a_review_whose_snapshot_meets_the_products_removal_paused_with_the_index_invalid(spec_database):
    """The review's snapshot is taken while the index_drop job's DROP INDEX CONCURRENTLY waits for a reader of samples
    with the index marked invalid; the reader ends and the removal finishes before the listing is sent."""

    async def scenario(spec):
        await spec.db.execute(REMOVABLE)
        gone = await gone_of(spec, indexes=['g33_removable'])
        definition = await definition_of(spec, 'g33_removable')
        holder, watcher = await spec.connect(), await spec.connect()
        await holder.execute('BEGIN')
        await holder.execute('LOCK TABLE samples IN ACCESS SHARE MODE')
        job = await actions('submit_drop')(spec.db.pool, 'g33_removable', ADMIN, definition=definition, reason='unused')
        observed = Observed(spec.db.pool, spec.reads)
        removal = spec.task(drop_worker(spec, observed).run_once())
        paused_query = """
            SELECT a.pid FROM pg_stat_activity a JOIN pg_index i ON i.indexrelid = $2
            WHERE a.pid = ANY($1::int[]) AND a.wait_event_type = 'Lock' AND a.wait_event = 'virtualxid'
              AND a.query ILIKE 'DROP INDEX CONCURRENTLY%' AND NOT i.indisvalid"""
        oid = gone.indexes['g33_removable']
        paused = await until(
            watcher,
            paused_query,
            observed.pids,
            oid,
            task=removal,
            what="the index_drop job's DROP INDEX CONCURRENTLY paused with the index invalid",
        )
        placed: Dict[str, Any] = {'paused': paused}

        async def between(connection, number):
            if number != 1:
                return
            placed.update(await snapshot_held(watcher, connection.get_server_pid()))
            if await watcher.fetchrow(paused_query, observed.pids, oid) is None:
                raise AssertionError('precondition: the removal was no longer paused when the snapshot had been taken')
            await holder.execute('ROLLBACK')
            await removal
            ended = await job_row(spec, job['id'])
            placed['removal'] = ended['state']
            placed['done'] = ended['state'] == 'succeeded' and await watcher.fetchval(
                "SELECT to_regclass('g33_removable') IS NULL",
            )

        first = len(spec.snapshots)
        running = await start_review(spec, None, before=between)
        await running.task
        placed_or_fail(running.observed, placed, 'the paused index_drop job finished before the listing')
        case = 'rule 3: index_drop paused at the snapshot, finished before the listing'
        report(f'{case}: placed', **placed)
        review = await assert_survived(spec, running, None, gone, first, case)
        await removal_open_and_restorable(spec, 'g33_removable', definition, review)

    spec_database(scenario)


# --- Rule 7: the panel's own actions on an index whose table is dropped while they read ------------------------------


async def table_with_index(spec: Any, table: str) -> Dict[str, Any]:
    await spec.db.execute(f'CREATE TABLE {table} (v int); CREATE INDEX {table}_v ON {table} (v)')
    oid = await spec.db.fetchval(f"SELECT '{table}'::regclass::oid::bigint")
    return {'table': table, 'index': f'{table}_v', 'oid': oid, 'definition': await definition_of(spec, f'{table}_v')}


async def relations_of(spec: Any, table: str) -> List[int]:
    """The table and its indexes, as they are now: what a reader of one of its indexes may wait on."""
    rows = await spec.db.fetch(
        "SELECT to_regclass($1)::oid::bigint AS oid UNION ALL SELECT indexrelid::bigint FROM pg_index "
        'WHERE indrelid = to_regclass($1)',
        table,
    )
    return [row['oid'] for row in rows]


async def held_drop(spec: Any, table: str) -> Any:
    """A DROP TABLE held open on a connection of its own."""
    dropper = await spec.connect()
    await dropper.execute('BEGIN')
    await dropper.execute(f'DROP TABLE {table}')
    return dropper


def outcome(job: Dict[str, Any], name: str) -> Dict[str, Any]:
    """What a job answered, with the index's own name taken out (the reference ran on another index)."""
    result = job['result']
    if isinstance(result, dict):
        result = {key: value for key, value in result.items() if key != 'seconds'}
        result = {key: '<index>' if value == name else value for key, value in result.items()}
    error = job['error']
    return {
        'state': job['state'],
        'failures': job['failures'],
        'result': result,
        'error': None if error is None else error.get('type'),
    }


@requires_database
def test_rule7_describe_answers_no_index_when_its_table_is_dropped_while_it_reads(spec_database):
    async def scenario(spec):
        describe = actions('describe')
        reference = await table_with_index(spec, 'g33_ref')
        await spec.db.execute('DROP TABLE g33_ref')
        async with spec.db.pool.acquire() as connection:
            today = await describe(connection, reference['index'])
        assert today is None, f'setup: describe of an index that does not exist answers {today!r}'
        target = await table_with_index(spec, 'g33_gone')
        dropper, watcher = await held_drop(spec, 'g33_gone'), await spec.connect()
        connection = await spec.db.pool.acquire()
        try:
            reading = spec.task(describe(connection, target['index']))
            pid = connection.get_server_pid()
            waited = await waits_on(
                watcher,
                lambda: [pid],
                dropper.get_server_pid(),
                reading,
                'describe waits on g33_gone',
            )
            await dropper.execute('COMMIT')
            await asyncio.wait({reading})
            error = reading.exception()
        finally:
            await spec.db.pool.release(connection)
        report('rule 7: describe', waited=waited, error=repr(error), answer=None if error else repr(reading.result()))
        not_timed_out(error, 'describe while the drop of g33_gone commits')
        assert error is None, (
            f'rule 7: describe raised {type(error).__name__}: {error}; for an index that does not exist it answers None'
        )
        assert reading.result() == today, f'rule 7: describe answered {reading.result()!r}, not {today!r}'

    spec_database(scenario)


@requires_database
def test_rule7_the_removal_job_answers_already_gone_when_the_table_is_dropped_while_it_records(spec_database):
    """The index_drop job's first unit reads the index through describe while its table's drop commits."""

    async def scenario(spec):
        submit = actions('submit_drop')
        reference = await table_with_index(spec, 'g33_ref')
        queued = await submit(spec.db.pool, reference['index'], ADMIN, definition=reference['definition'])
        await spec.db.execute('DROP TABLE g33_ref')
        await drop_worker(spec).run_once()
        today = outcome(await job_row(spec, queued['id']), reference['index'])
        target = await table_with_index(spec, 'g33_gone')
        queued = await submit(spec.db.pool, target['index'], ADMIN, definition=target['definition'])
        dropper, watcher = await held_drop(spec, 'g33_gone'), await spec.connect()
        observed = Observed(spec.db.pool, spec.reads)
        removal = spec.task(drop_worker(spec, observed).run_once())
        waited = await waits_on(
            watcher,
            lambda: observed.pids,
            dropper.get_server_pid(),
            removal,
            'the removal waits on g33_gone',
        )
        await dropper.execute('COMMIT')
        await removal
        overlapped = outcome(await job_row(spec, queued['id']), target['index'])
        report('rule 7: index_drop through describe', waited=waited, today=today, overlapped=overlapped)
        not_timed_out(overlapped['error'], 'the removal while the drop of g33_gone commits')
        assert today['state'] == 'succeeded', f'setup: {today}'
        assert overlapped == today, f'rule 7: the removal answered {overlapped}; for an index that is gone, {today}'

    spec_database(scenario)


@requires_database
def test_rule7_the_removal_job_drops_nothing_when_the_table_is_dropped_while_it_reads_lookup(spec_database):
    """The index_drop job's second unit reads the index (_LOOKUP) while its table's drop commits."""

    async def scenario(spec):
        submit = actions('submit_drop')
        reference = await table_with_index(spec, 'g33_ref')
        queued = await submit(spec.db.pool, reference['index'], ADMIN, definition=reference['definition'])
        stepping = drop_worker(spec, step_budget_seconds=0.001)
        await stepping.run_once()
        await spec.db.execute('DROP TABLE g33_ref')
        await stepping.run_once()
        today = outcome(await job_row(spec, queued['id']), reference['index'])
        target = await table_with_index(spec, 'g33_gone')
        queued = await submit(spec.db.pool, target['index'], ADMIN, definition=target['definition'])
        observed = Observed(spec.db.pool, spec.reads)
        stepping = drop_worker(spec, observed, step_budget_seconds=0.001)
        await stepping.run_once()
        recorded = await job_row(spec, queued['id'])
        assert recorded['state'] == 'queued' and (recorded['checkpoint'] or {}).get('phase') == 'drop', (
            f"precondition: the removal's first unit did not record it alone: {recorded['state']}"
        )
        dropper, watcher = await held_drop(spec, 'g33_gone'), await spec.connect()
        removal = spec.task(stepping.run_once())
        waited = await waits_on(
            watcher,
            lambda: observed.pids,
            dropper.get_server_pid(),
            removal,
            'the removal waits on g33_gone',
        )
        await dropper.execute('COMMIT')
        await removal
        overlapped = outcome(await job_row(spec, queued['id']), target['index'])
        report('rule 7: index_drop through _LOOKUP', waited=waited, today=today, overlapped=overlapped)
        not_timed_out(overlapped['error'], 'the removal while the drop of g33_gone commits')
        assert today['state'] == 'succeeded', f'setup: {today}'
        assert overlapped == today, f'rule 7: the removal answered {overlapped}; for an index that is gone, {today}'

    spec_database(scenario)


async def removed_with_a_leftover(spec: Any, table: str) -> Dict[str, Any]:
    """An index the advisor removed (an open removal record), with an INVALID leftover of the same name, as a failed
    earlier restore leaves one: the restore job reads it (_LOOKUP) before it builds."""
    made = await table_with_index(spec, table)
    queued = await actions('submit_drop')(spec.db.pool, made['index'], ADMIN, definition=made['definition'])
    await drop_worker(spec).run_once()
    assert (await job_row(spec, queued['id']))['state'] == 'succeeded', 'setup: the removal did not finish'
    await spec.db.execute(f'CREATE INDEX {made["index"]} ON {table} (v)')
    await spec.db.execute(f"UPDATE pg_index SET indisvalid = FALSE WHERE indexrelid = '{made['index']}'::regclass")
    return made


@requires_database
def test_rule7_the_restore_job_answers_as_for_a_missing_index_when_the_table_is_dropped_while_it_reads(spec_database):
    async def scenario(spec):
        reference = await removed_with_a_leftover(spec, 'g33_ref')
        await spec.db.execute('DROP TABLE g33_ref')
        restore = await actions('submit_restore')(spec.db.pool, reference['index'], ADMIN)
        await restore_worker(spec).run_once()
        today = outcome(await job_row(spec, restore['id']), reference['index'])
        target = await removed_with_a_leftover(spec, 'g33_gone')
        restore = await actions('submit_restore')(spec.db.pool, target['index'], ADMIN)
        dropper, watcher = await held_drop(spec, 'g33_gone'), await spec.connect()
        observed = Observed(spec.db.pool, spec.reads)
        restoring = spec.task(restore_worker(spec, observed).run_once())
        waited = await waits_on(
            watcher,
            lambda: observed.pids,
            dropper.get_server_pid(),
            restoring,
            'the restore waits on g33_gone',
        )
        await dropper.execute('COMMIT')
        await restoring
        overlapped = outcome(await job_row(spec, restore['id']), target['index'])
        report('rule 7: index_restore through _LOOKUP', waited=waited, today=today, overlapped=overlapped)
        not_timed_out(overlapped['error'], 'the restore while the drop of g33_gone commits')
        assert overlapped['error'] != 'InternalServerError', 'rule 7: the restore failed with an internal error'
        assert overlapped == today, f'rule 7: the restore answered {overlapped}; for an index that is gone, {today}'

    spec_database(scenario)


@requires_database
def test_rule7_the_remove_request_answers_no_such_index_when_the_table_is_dropped_while_it_reads(spec_database):
    """POST /admin/indexes/{name}/remove reads the index (describe) inside the queue's transaction, whose lock timeout
    is 100 ms: the drop commits from inside its own backend the moment the request waits for its lock."""

    async def scenario(spec):
        remove = lean('backend.routers.index_advisor.remove_index')
        body = lean('backend.routers.index_advisor.RemoveIndex')

        async def answer(made):
            try:
                await remove(
                    made['index'],
                    body(definition=made['definition'], reason='unused'),
                    wait=False,
                    user=ADMIN,
                )
            except Exception as error:
                return error
            return None

        reference = await table_with_index(spec, 'g33_ref')
        await spec.db.execute('DROP TABLE g33_ref')
        today = await answer(reference)
        assert isinstance(today, HTTPException) and today.status_code == 404, f'setup: {today!r}'
        target = await table_with_index(spec, 'g33_gone')
        relations = await relations_of(spec, 'g33_gone')
        dropper, watcher = await spec.connect(), await spec.connect()
        call = spec.task(
            dropper.execute(
                "CALL g33_spec_drop_when_waited('DROP TABLE g33_gone', "
                f"ARRAY[{', '.join(str(oid) for oid in relations)}]::oid[], 30)",
            ),
        )
        await until(
            watcher,
            """SELECT 1 FROM pg_locks WHERE pid = $1 AND locktype = 'relation' AND relation = $2 AND granted
               AND mode = 'AccessExclusiveLock'""",
            dropper.get_server_pid(),
            target['oid'],
            task=call,
            what='the drop of g33_gone holds its lock',
        )
        request = spec.task(answer(target))
        await call
        wait = await spec.db.fetchrow('SELECT waiter, mode FROM g33_spec_waits')
        error = await request
        report('rule 7: the remove request', wait=dict(wait) if wait else None, error=repr(error))
        if wait is None or wait['waiter'] is None:
            pytest.fail('precondition: nothing waited for the drop of g33_gone within 30 s')
        if isinstance(error, HTTPException) and error.status_code == 409:
            pytest.fail(f"precondition: the drop did not commit within the queue's 100 ms lock timeout: {error.detail}")
        assert isinstance(error, HTTPException), (
            f'rule 7: the remove request raised {type(error).__name__}: {error} (a 500); for an index that does not '
            f'exist it answers {today.status_code}'
        )
        assert (error.status_code, error.detail) == (404, f"There is no index named {target['index']}"), (
            f'rule 7: the remove request answered {error.status_code} {error.detail!r}; today: {today.detail!r}'
        )

    spec_database(scenario)


# --- Rule 2 (D8): the panel's remove request (describe) as an application role ---------------------------------------


async def planned_request(spec: Any, plan: Dict[str, str], role: Optional[AppRole], index: str) -> Dict[str, Any]:
    """POST /admin/indexes/{index}/remove (wait=False) on a pool of its own with `plan`'s planner settings, as `role` or
    as the test's superuser; every statement it sends checked to run as that user with those settings. Its answer,
    with the index's name as <index> and a refusal's reasons as a set (their order is D6's)."""
    dsn, settings = (role.dsn, role.settings) if role is not None else (spec.dsn, spec.settings)
    user = role.name if role is not None else await spec.db.fetchval('SELECT current_user::text')
    definition = await definition_of(spec, index)
    pool = await asyncpg.create_pool(
        dsn,
        min_size=1,
        max_size=4,
        init=init_connection,
        server_settings={**settings, **plan, 'statement_timeout': '30000'},
    )
    in_force = InForce(user, plan)
    observed = Observed(pool, spec.reads, every=in_force)
    database = Database()
    database.pool = cast('Any', observed)
    router: Any = importlib.import_module('backend.routers.index_advisor')
    kept = router.db
    router.db = database
    answer: Dict[str, Any]
    try:
        response = await lean('backend.routers.index_advisor.remove_index')(
            index,
            lean('backend.routers.index_advisor.RemoveIndex')(definition=definition, reason='unused'),
            wait=False,
            user=ADMIN,
        )
        body = json.loads(response.body)
        job = await job_row(spec, uuid.UUID(body['job_id']))
        answer = {'status': response.status_code, 'state': body['state'], 'kind': job['kind'], 'args': job['args']}
    except HTTPException as error:
        answer = {'status': error.status_code, 'detail': error.detail}
    except Exception as error:
        answer = {'raised': type(error).__name__, 'message': str(error)}
    finally:
        router.db = kept
        await pool.close()
    problem = in_force.problem()
    if observed.hook_errors or problem is not None:
        pytest.fail(
            f"precondition: the request's statements run as {in_force.expected}: {problem or observed.hook_errors}",
        )
    value = json.loads(json.dumps(answer, sort_keys=True, default=str).replace(index, '<index>'))
    if ' must stay: ' in str(value.get('detail')):
        head, _, reasons = value['detail'].partition(' must stay: ')
        value['detail'] = f"{head} must stay: {'; '.join(sorted(reasons.split('; ')))}"
    return value


# The plans of the request's statements: D6's, less nested loops over seq scans, under which describe outlasts the
# queue transaction's 5 s statement budget on the test's catalog (shown on main: "The job queue is busy; retry" for a
# superuser and the role alike, an answer that says nothing about describe). Whole scans of pg_class remain: with no
# index scans, with merge joins only, with hash joins only.
REQUEST_PLANS = {name: plan for name, plan in PLANS.items() if name != 'nested loops over seq scans'}


@requires_database
def test_rule2_d8_the_remove_request_as_an_application_role_answers_as_for_a_superuser_under_every_plan(spec_database):
    """D8 for describe, through POST /admin/indexes/{name}/remove: as a role that is not a superuser, not a member of
    pg_read_all_data and has no USAGE on pg_toast, under each of REQUEST_PLANS (whole scans of pg_class among them),
    the request answers what it answers a superuser under the same plan: the refusal of an index foreign keys need,
    with their reasons, and the removal it queues of an index that is removable."""

    async def scenario(spec):
        await spec.db.execute(D6_CATALOG)
        await spec.db.execute('CREATE TABLE g33_d8_plain (v int)')
        for number in range(len(REQUEST_PLANS)):
            for who in ('superuser', 'role'):
                await spec.db.execute(f'CREATE INDEX g33_d8_{number}_{who} ON g33_d8_plain (v)')
        role = await application_role(spec)
        answers: Dict[str, Dict[str, Any]] = {}
        seconds: Dict[str, float] = {}
        problems: List[str] = []
        for number, (name, plan) in enumerate(REQUEST_PLANS.items()):
            for case in ('refused', 'removed'):
                got = {}
                for who in ('superuser', 'role'):
                    index = 'g33_d6_child_x' if case == 'refused' else f'g33_d8_{number}_{who}'
                    started = time.monotonic()
                    got[who] = await planned_request(spec, plan, role if who == 'role' else None, index)
                    seconds[f'{name}, {case}, {who}'] = round(time.monotonic() - started, 3)
                answers[f'{name}, {case}'] = got
                if got['role'] != got['superuser']:
                    problems.append(f"{name}, {case}: as {role.name} {got['role']}, as a superuser {got['superuser']}")
        report(
            'rule 2 (D8): the remove request as an application role',
            role=role.name,
            answers=answers,
            seconds=seconds,
        )
        unanswered = {
            key: got['superuser']
            for key, got in answers.items()
            if not (
                (key.endswith('refused') and ' must stay: ' in str(got['superuser'].get('detail')))
                or (key.endswith('removed') and got['superuser'].get('kind') == actions('DROP_KIND'))
            )
        }
        assert not unanswered, (
            "precondition: a superuser's request was not answered by describe (refused as needed, or its removal "
            f'queued) under these plans: {unanswered}'
        )
        assert not problems, f'rule 2 (D8): {len(problems)} problems: {problems[:6]}'

    spec_database(scenario)


# --- The churn: a net, not a placement -------------------------------------------------------------------------------

CHURN_SECONDS = 5.0
CHURN_RETRIED = (asyncpg.LockNotAvailableError, asyncpg.DeadlockDetectedError)


@requires_database
def test_churn_back_to_back_reviews_beside_the_sweep_and_drop_index_concurrently(spec_database):
    """For CHURN_SECONDS, reviews run back to back (the system's and dataset 1's in turn) while the product's sweep
    drops deleted datasets' partitions and DROP INDEX CONCURRENTLY drops samples indexes. Every review succeeded at
    its first try; every index it listed was read whole; every index it listed either still existed when it ended or
    was dropped by the churn, whose drop ended after that review began. Its pass does not depend on timing."""

    async def scenario(spec):
        await spec.db.execute(FIELD_INDEX)
        stop = asyncio.Event()
        drops: Dict[str, Dict[str, Any]] = {}
        counts = {'reviews': 0, 'sweep_drops': 0, 'concurrent_drops': 0, 'retries': 0}
        sweep = lean('backend.dataset_deletion.sweep_partitions')

        async def clock():
            return await spec.db.fetchval('SELECT clock_timestamp()')

        async def retried(statement, *args):
            for _ in range(200):
                if stop.is_set():
                    return False
                try:
                    await spec.db.execute(statement, *args)
                    return True
                except CHURN_RETRIED:
                    counts['retries'] += 1
            raise AssertionError(f'precondition: the churn could not run {statement!r}')

        async def sweeping():
            dataset_id = 100
            while not stop.is_set():
                dataset_id += 1
                partition = f'embeddings_d{dataset_id}'
                made = await retried(
                    "INSERT INTO datasets (id, name, is_global, everyone_level) VALUES ($1, $2, TRUE, 3)",
                    dataset_id,
                    f'g33-churn-{dataset_id}',
                )
                if not made:
                    return
                await retried(
                    f'CREATE INDEX hnsw_emb_d{dataset_id}_clip ON {partition} '
                    "USING hnsw ((vector::vector(2)) vector_cosine_ops) WHERE field_name = 'clip'",
                )
                names = [
                    row['relname']
                    for row in await spec.db.fetch(
                        """SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
                           WHERE i.indrelid = to_regclass($1)""",
                        partition,
                    )
                ]
                if not await retried('DELETE FROM datasets WHERE id = $1', dataset_id):
                    return
                while not stop.is_set():
                    before = await clock()
                    try:
                        dropped = await sweep(spec.db.pool)
                    except CHURN_RETRIED:
                        counts['retries'] += 1
                        continue
                    after = await clock()
                    if partition in dropped:
                        for name in names:
                            drops[name] = {'by': 'sweep', 'before': before, 'after': after}
                        counts['sweep_drops'] += 1
                        break

        async def dropping():
            number = 0
            while not stop.is_set():
                number += 1
                name = f'g33_churn_{number}'
                if not await retried(f'CREATE INDEX {name} ON samples (filepath, dataset_id)'):
                    return
                before = await clock()
                if not await retried(f'DROP INDEX CONCURRENTLY IF EXISTS {name}'):
                    return
                drops[name] = {'by': 'drop index concurrently', 'before': before, 'after': await clock()}
                counts['concurrent_drops'] += 1

        observed = Observed(spec.db.pool, spec.reads)
        kind = advisor('KIND')
        worker = make_worker(spec, {kind: advisor('handler')(observed)}, {kind: advisor('POLICY')})
        churn = [spec.task(sweeping()), spec.task(dropping())]
        reviews: List[Dict[str, Any]] = []
        end = time.monotonic() + CHURN_SECONDS
        while time.monotonic() < end:
            dataset_id = (None, 1)[len(reviews) % 2]
            first = len(spec.snapshots)
            job, _ = await advisor('submit')(spec.db.pool, dataset_id, ADMIN['id'])
            await worker.run_once()
            row = await job_row(spec, job['id'])
            present = {
                record['relname']
                for record in await spec.db.fetch(
                    """SELECT relname FROM pg_class
                       WHERE relnamespace = current_schema()::regnamespace AND relkind IN ('i', 'I')""",
                )
            }
            reviews.append({'job': row, 'snapshots': spec.snapshots[first:], 'present': present})
        stop.set()
        results = await asyncio.gather(*churn, return_exceptions=True)
        broken = [result for result in results if isinstance(result, BaseException)]
        assert not broken, f'precondition: the churn broke: {broken}'
        counts['reviews'] = len(reviews)
        problems: List[str] = []
        failed = 0
        for number, review in enumerate(reviews):
            job = review['job']
            if job['state'] != 'succeeded' or job['attempt'] != 1 or job['failures'] != 0:
                failed += 1
                problems.append(f"review {number} {job['state']} at attempt {job['attempt']}: {job['error']}")
                continue
            for snapshot in review['snapshots']:
                problems += [f'review {number}: {problem}' for problem in whole_problems(snapshot)]
            for item in listed(job['result']):
                if not isinstance(item.get('definition'), str) or not isinstance(item.get('size_bytes'), int):
                    problems.append(f"review {number}: {item['name']} listed without its definition or size")
                if item['name'] in review['present']:
                    continue
                drop = drops.get(item['name'])
                if drop is None or drop['after'] < job['started_at']:
                    problems.append(
                        f"review {number}: {item['name']} was gone when it ended and no drop of the churn ended "
                        f'after it began ({drop})',
                    )
        report('churn', seconds=CHURN_SECONDS, failed_reviews=failed, problems=len(problems), **counts)
        assert counts['reviews'] >= 5 and counts['sweep_drops'] >= 3 and counts['concurrent_drops'] >= 3, (
            f'precondition: the churn was too thin to be a net: {counts}'
        )
        assert not problems, f'churn ({counts}, {failed} reviews failed): {problems[:15]}'

    spec_database(scenario)
