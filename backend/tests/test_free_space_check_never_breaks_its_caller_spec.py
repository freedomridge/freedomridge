"""g39 spec: the free-space check never breaks its caller (contract DRAFT 2, sections 2 and 4).

Written from the contract's rules and from main's behaviour by a writer who has not seen the build. The callers are
driven as the product runs them (their route function, or their job through a runner slot); the drivers came from
the piece's first round with every assertion taken out, and every assertion here is this file's own.

The logins (the contract's section 2), each made by the test that uses it and dropped at its end with its schema:
- superuser: the test database's own login;
- L0: a login role that owns the test's schema and is a member of none of the predefined roles;
- L1: L0 plus pg_read_all_settings;
- L2: L0 plus pg_read_all_settings and pg_execute_server_program, with TEMPORARY on the database: not a superuser,
  but allowed everything the probe needs (a program it runs runs in the test's throwaway database container only).

How "refused" is observed (rule 2), two ways, each in a session of its own given to the check:
- by the server: `exit_on_error` is on in that session around the call, so any ERROR the server raises while the
  check runs, whichever client call sent the statement and whatever catches it afterwards (a Python except, a
  savepoint), ends the session. The session is then asked for its backend pid: the same pid back means the server
  raised no error. This cannot be fooled from the client side. It is stricter than the server's log in one way: an
  error raised and caught inside a server-side function (a PL/pgSQL EXCEPTION block) ends the session too.
- by the client, to name the statement: asyncpg's query logger on a second session (without exit_on_error, so it
  lives on) lists each statement sent through execute, fetch* and executemany with the error it got. It does not see
  prepare, cursors or COPY; and in the first session it cannot name the statement that ended it (asyncpg clears a
  closed connection's loggers before it logs that statement).

"The caller's transaction" stays the same transaction: its virtual transaction id (pg_locks) is the same after the
check as before it; a caller with none is left with none.

What "the gate measured" means in the callers' controls: an INFO record on logger `fridge.disk` ending "free on the
database volume" (today's measured line). A refusal is the 507's words, "Not enough free disk", wherever the caller
surfaces them today (an HTTP 507, a failed job, a MapRefitError, a JobInsufficientStorage, a mirror's last_error).

Groups: rule 1 (the caller's transaction stays usable), rule 2 (no refused statement, nothing left in the session),
rule 3 (whoever may measure, measures), rule 4 (the five callers inside a transaction, and D2: a mirror the old fault
left behind), rule 5's pins, and the controls: every driver kept reaches the gate (as a superuser with room its effect
is there and the gate measured; with no room it is refused with the 507's words and its effect is not there).
"""

import asyncio
import json
import logging
import os
import re
import sys
import types
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock

import asyncpg
import numpy as np
import pytest
from fastapi import HTTPException

from backend import bulk_jobs, diskspace, index_actions, map_refit, regions, system_status
from backend import database as backend_database
from backend.database import PLANNING, Database, init_connection
from backend.job_heartbeat import heartbeat_connector
from backend.job_runner import ServerWorker
from backend.routers import datasets, embeddings, hashes, versions
from backend.routers import index_advisor as advisor_router

requires_database = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL test database',
)
SCHEMA_SQL = Path(__file__).resolve().parents[1] / 'db' / 'schema.sql'
USER: Dict[str, Any] = {'id': 1, 'role': 'admin', 'username': 'admin'}

WHO = ('superuser', 'L0', 'L1', 'L2')
CANNOT_MEASURE = ('L0', 'L1')
MAY_MEASURE = ('superuser', 'L2')
PREDEFINED = {
    'L0': [],
    'L1': ['pg_read_all_settings'],
    'L2': ['pg_execute_server_program', 'pg_read_all_settings'],
}
FUNCTIONS = ('db_volume_bytes', 'db_free_bytes', 'require_free_space')
IN_A_TRANSACTION = ('transaction()', 'BEGIN')  # asyncpg's connection.transaction(), and a raw BEGIN statement
ANY_KIND = ('none', *IN_A_TRANSACTION)
SKIPPED = {'value': None}  # what each of the three answers when it cannot measure: go on without the gate
NO_ROOM_BYTES = 1 << 60  # more than any disk: a check that measures refuses it
FULL_HEADROOM = 1 << 60  # the callers' no-room cases: the gate's headroom made larger than any disk
WHAT = 'g39 check'
REFUSED = 'Not enough free disk'  # the 507's words, wherever they end up
MEASURED = 'free on the database volume'  # the end of require_free_space's measured line
TERMINAL = ('succeeded', 'failed', 'cancelled')
UNITS = 200  # a ceiling on a job's units, to fail clearly
EXIT_SECONDS = 30  # a ceiling on a dropped login's sessions ending
ROLE_FACTS = """
    SELECT r.rolsuper AS superuser, r.rolbypassrls AS bypasses_rls,
           ARRAY(SELECT p.rolname::text FROM pg_roles p
                 WHERE starts_with(p.rolname, 'pg_') AND p.oid <> r.oid AND pg_has_role(r.oid, p.oid, 'MEMBER')
                 ORDER BY 1) AS predefined,
           has_database_privilege(r.oid, current_database(), 'TEMPORARY') AS temporary
    FROM pg_roles r WHERE r.rolname = $1"""
# What a session holds that a check could leave behind: its temporary relations, settings made with SET, advisory
# locks, cursors, prepared statements other than asyncpg's own statement cache, and LISTEN channels.
SESSION_STATE = """
    SELECT ARRAY(SELECT c.relname::text FROM pg_class c WHERE c.relnamespace = pg_my_temp_schema() ORDER BY 1)
               AS temporary_relations,
           ARRAY(SELECT s.name || '=' || s.setting FROM pg_settings s WHERE s.source = 'session' ORDER BY 1)
               AS session_settings,
           ARRAY(SELECT l.objid::text FROM pg_locks l WHERE l.pid = pg_backend_pid() AND l.locktype = 'advisory'
                 ORDER BY 1) AS advisory_locks,
           ARRAY(SELECT c.name::text FROM pg_cursors c WHERE c.name <> '' ORDER BY 1) AS cursors,
           ARRAY(SELECT p.name::text FROM pg_prepared_statements p WHERE NOT starts_with(p.name, '__asyncpg')
                 ORDER BY 1) AS prepared_statements,
           ARRAY(SELECT pg_listening_channels() ORDER BY 1) AS channels"""
# The transaction the session is in, by its virtual transaction id: a new transaction has a new one.
TRANSACTION = "SELECT virtualxid FROM pg_locks WHERE pid = pg_backend_pid() AND locktype = 'virtualxid' AND granted"


def report(case: str, **facts: Any) -> None:
    """One line per test in the log: what it set up and what the product did."""
    print('G39 ' + json.dumps({'case': case, **facts}, default=str, sort_keys=True))


def shown(value: Any) -> str:
    return json.dumps(value, default=str, sort_keys=True)[:1500]


def gigabytes(n: int) -> str:
    return f'{n / 1024**3:.2f} GB'


def words_507(what: str, needed: int) -> 're.Pattern[str]':
    """The 507's detail today, for `needed` bytes and today's 1 GB headroom; its group is the free space shown."""
    return re.compile(
        f'Not enough free disk on the database volume for {re.escape(what)}: needs about '
        f'{re.escape(gigabytes(needed + 1024**3))} '
        r'\(including 1\.00 GB headroom\), (\d+\.\d\d GB) free\. Free space or grow the volume, then retry\. '
        r'Refusing now avoids the write failing part-way and crashing the database\. '
        r'An admin can check Settings → System status\.',
    )


def log_line_507(what: str, needed: int) -> 're.Pattern[str]':
    """The 507's log line today (ERROR on fridge.disk); its group is the free space shown."""
    return re.compile(
        f'refusing {re.escape(what)}: needs ~{re.escape(gigabytes(needed + 1024**3))} on the database volume, '
        r'(\d+\.\d\d GB) free',
    )


# --- Logins and their schemas --------------------------------------------------------------------------------------


def login_dsn(dsn: str, role: str, password: str) -> str:
    host = dsn.split('://', 1)[1].rpartition('@')[2]
    return f'postgres://{role}:{password}@{host}'


async def make_login(admin: Any, who: str, roles: List[str]) -> str:
    """The DSN of a login as the contract names it (`who`); a role made for it is added to `roles` at once, so the
    test drops it whatever happens next."""
    dsn = os.environ['FRIDGE_TEST_POSTGRES_DSN']
    if who == 'superuser':
        if await admin.fetchval("SELECT current_setting('is_superuser')") != 'on':
            pytest.fail("precondition: the test database's own login is not a superuser")
        return dsn
    role = f'g39_{who.lower()}_{uuid.uuid4().hex[:12]}'
    password = uuid.uuid4().hex
    await admin.execute(
        f"CREATE ROLE {role} LOGIN PASSWORD '{password}' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS",
    )
    roles.append(role)
    for granted in PREDEFINED[who]:
        await admin.execute(f'GRANT {granted} TO {role}')
    if who == 'L2':
        database = await admin.fetchval('SELECT current_database()')
        await admin.execute(f'GRANT TEMPORARY ON DATABASE "{database}" TO {role}')
    facts = dict(await admin.fetchrow(ROLE_FACTS, role))
    wanted = {'superuser': False, 'bypasses_rls': False, 'predefined': PREDEFINED[who]}
    if who == 'L2':
        wanted['temporary'] = True
    if {key: facts[key] for key in wanted} != wanted:
        pytest.fail(f"precondition: the login {role} is not the contract's {who}: {facts}")
    login = login_dsn(dsn, role, password)
    connection = await asyncpg.connect(login)
    try:
        seen = tuple(await connection.fetchrow("SELECT current_user::text, current_setting('is_superuser')"))
    finally:
        await connection.close()
    if seen != (role, 'off'):
        pytest.fail(f'precondition: the login {role} logs in as {seen}')
    return login


async def drop_all(admin: Any, namespace: str, roles: List[str]) -> None:
    """The test's schema and roles go; a session of a role still ending is waited for (by the server) first."""
    await admin.execute(f'DROP SCHEMA IF EXISTS {namespace} CASCADE')
    for role in roles:
        await admin.execute(
            'SELECT pg_terminate_backend(pid, $2) FROM pg_stat_activity WHERE usename = $1',
            role,
            EXIT_SECONDS * 1000,
        )
        await admin.execute(f'DROP OWNED BY {role}')
        await admin.execute(f'DROP ROLE {role}')


async def closed(connection: Any) -> None:
    try:
        await asyncio.wait_for(connection.close(), 10)
    except Exception:
        connection.terminate()


@dataclass
class Probe:
    """A login and a schema of its own (owned by the login) holding g39_work (n int), for the check called directly."""

    who: str
    dsn: str
    namespace: str
    admin: Any
    connections: List[Any]

    async def connect(self) -> Any:
        connection = await asyncpg.connect(self.dsn, server_settings={'search_path': f'{self.namespace},public'})
        self.connections.append(connection)
        return connection

    async def kept(self) -> int:
        """g39_work's rows as another session sees them: what a commit kept."""
        return int(await self.admin.fetchval(f'SELECT count(*) FROM {self.namespace}.g39_work'))


@pytest.fixture
def probe_login():
    def run(who: str, scenario: Callable[[Probe], Any]) -> None:
        async def execute() -> None:
            admin = await asyncpg.connect(os.environ['FRIDGE_TEST_POSTGRES_DSN'])
            namespace = 'g39_probe_' + uuid.uuid4().hex[:12]
            roles: List[str] = []
            probe: Optional[Probe] = None
            try:
                login = await make_login(admin, who, roles)
                owner = roles[0] if roles else 'CURRENT_USER'
                await admin.execute(f'CREATE SCHEMA {namespace} AUTHORIZATION {owner}')
                await admin.execute(f'CREATE TABLE {namespace}.g39_work (n int)')
                await admin.execute(f'ALTER TABLE {namespace}.g39_work OWNER TO {owner}')
                probe = Probe(who, login, namespace, admin, [])
                await scenario(probe)
            finally:
                for connection in probe.connections if probe else []:
                    await closed(connection)
                await drop_all(admin, namespace, roles)
                await admin.close()

        asyncio.run(execute())

    return run


# --- The check, called directly --------------------------------------------------------------------------------------


async def answered(awaitable: Any) -> Dict[str, Any]:
    try:
        return {'value': await awaitable}
    except Exception as error:
        return {'raised': type(error).__name__, 'error': str(error)[:300]}


def as_shown(value: Any) -> Any:
    """An answer as the tests compare it: a tuple as a list."""
    return list(value) if isinstance(value, tuple) else value


async def check(function: str, connection: Any, needed: int = 0) -> Dict[str, Any]:
    """One of the three, on `connection`: {'value': its answer} (a tuple as a list; require_free_space, which answers
    nothing when it goes on, as None), or what it raised."""
    try:
        if function == 'db_volume_bytes':
            return {'value': as_shown(await diskspace.db_volume_bytes(connection))}
        if function == 'db_free_bytes':
            return {'value': as_shown(await diskspace.db_free_bytes(connection))}
        await diskspace.require_free_space(connection, needed, WHAT)
        return {'value': None}
    except HTTPException as error:
        return {'raised': 'HTTPException', 'status': error.status_code, 'detail': error.detail}
    except Exception as error:
        return {'raised': type(error).__name__, 'error': str(error)[:300]}


async def start(connection: Any, kind: str, *, readonly: bool = False) -> Any:
    """Open a transaction the caller holds: none, asyncpg's connection.transaction(), or a raw BEGIN statement."""
    if kind == 'none':
        return None
    if kind == 'transaction()':
        transaction = connection.transaction(readonly=readonly)
        await transaction.start()
        return transaction
    await connection.execute('BEGIN READ ONLY' if readonly else 'BEGIN')
    return 'BEGIN'


async def end(connection: Any, opened: Any) -> str:
    """Commit what `start` opened: what the server answered (COMMIT of an aborted transaction answers ROLLBACK)."""
    if opened is None:
        return 'none'
    try:
        if opened == 'BEGIN':
            return await connection.execute('COMMIT')
        await opened.commit()
        return 'committed'
    except Exception as error:
        return f'{type(error).__name__}: {error}'


async def session_state(connection: Any) -> Dict[str, Any]:
    state = dict(await connection.fetchrow(SESSION_STATE))
    state['in_transaction'] = connection.is_in_transaction()
    return state


async def logged_check(probe: Probe, function: str, kind: str) -> Dict[str, Any]:
    """The check in a session of its own, in `kind`, with asyncpg's query logger on: its answer, the statements it
    sent and those the server refused."""
    connection = await probe.connect()
    logged: List[Any] = []
    connection.add_query_logger(logged.append)
    opened = await start(connection, kind)
    await asyncio.sleep(0)  # not a wait: the query logger's callbacks run on the loop's next turn
    first = len(logged)
    answer = await check(function, connection, NO_ROOM_BYTES)
    await asyncio.sleep(0)
    sent = logged[first:]
    ended = await end(connection, opened)
    return {
        'answer': answer,
        'statements': [record.query[:160] for record in sent],
        'refused': [
            {'statement': record.query[:160], 'error': f'{type(record.exception).__name__}: {record.exception}'[:300]}
            for record in sent
            if record.exception is not None
        ],
        'commit': ended,
    }


def disk_lines(caplog: Any, since: int) -> List[List[str]]:
    return [
        [record.levelname, record.getMessage()[:300]]
        for record in caplog.records[since:]
        if record.name == 'fridge.disk'
    ]


def measured(lines: List[List[str]]) -> bool:
    return any(level == 'INFO' and message.endswith(MEASURED) for level, message in lines)


def refused_507(answer: Dict[str, Any], what: str, needed: int) -> bool:
    return (
        answer.get('raised') == 'HTTPException'
        and answer.get('status') == 507
        and words_507(what, needed).fullmatch(str(answer.get('detail'))) is not None
    )


# --- Rule 1: the probe never changes the state of its caller's transaction -------------------------------------------


@requires_database
@pytest.mark.parametrize('kind', IN_A_TRANSACTION)
@pytest.mark.parametrize('function', FUNCTIONS)
@pytest.mark.parametrize('who', WHO)
def test_rule1_the_callers_transaction_is_as_usable_after_the_check(probe_login, who, function, kind):
    """In a transaction holding a row it wrote, after the check returns: the next statement runs and sees the row, in
    the same transaction, and the commit keeps it."""

    async def scenario(probe):
        connection = await probe.connect()
        opened = await start(connection, kind)
        await connection.execute('INSERT INTO g39_work VALUES (1)')
        before = await connection.fetchval(TRANSACTION)
        answer = await check(function, connection)
        following = await answered(connection.fetchval('SELECT count(*) FROM g39_work'))
        same = await answered(connection.fetchval(TRANSACTION))
        ended = await end(connection, opened)
        kept = await probe.kept()
        report(
            'rule 1',
            who=who,
            function=function,
            kind=kind,
            answer=answer,
            next=following,
            transaction=[before, same],
            commit=ended,
            kept=kept,
        )
        if answer.get('status') == 507:
            pytest.fail(f"precondition: {function} as {who} refused with room: the test database's volume is full")
        assert following == {'value': 1}, (
            f"rule 1: after {function} as {who}, the next statement of the caller's transaction ({kind}) did not run: "
            f'{following}'
        )
        assert same == {'value': before}, (
            f"rule 1: after {function} as {who}, the caller's transaction ({kind}) is not the one it had open: {same}, "
            f'before {before}'
        )
        assert kept == 1, (
            f"rule 1: after {function} as {who}, the row the caller's transaction ({kind}) wrote before it was not "
            f'kept at commit (commit answered {ended!r}; {kept} rows)'
        )
        assert 'raised' not in answer, f'rule 1: {function} as {who} neither returned nor raised its 507: {answer}'

    probe_login(who, scenario)


@requires_database
@pytest.mark.parametrize('kind', IN_A_TRANSACTION)
@pytest.mark.parametrize('who', MAY_MEASURE)
def test_rule1_the_callers_transaction_is_as_usable_after_the_checks_own_507(probe_login, who, kind):
    async def scenario(probe):
        connection = await probe.connect()
        opened = await start(connection, kind)
        await connection.execute('INSERT INTO g39_work VALUES (1)')
        before = await connection.fetchval(TRANSACTION)
        answer = await check('require_free_space', connection, NO_ROOM_BYTES)
        following = await answered(connection.fetchval('SELECT count(*) FROM g39_work'))
        same = await answered(connection.fetchval(TRANSACTION))
        ended = await end(connection, opened)
        kept = await probe.kept()
        report(
            'rule 1, after the 507',
            who=who,
            kind=kind,
            answer=answer,
            next=following,
            transaction=[before, same],
            commit=ended,
            kept=kept,
        )
        if answer.get('status') != 507:
            pytest.fail(f'precondition: as {who} the check did not refuse {NO_ROOM_BYTES} bytes with its 507: {answer}')
        assert following == {'value': 1}, (
            f"rule 1: after the check's 507 as {who}, the next statement of the caller's transaction ({kind}) did not "
            f'run: {following}'
        )
        assert same == {'value': before}, (
            f"rule 1: after the check's 507 as {who}, the caller's transaction ({kind}) is not the one it had open: "
            f'{same}, before {before}'
        )
        assert kept == 1, (
            f"rule 1: after the check's 507 as {who}, the row the caller's transaction ({kind}) wrote before it was "
            f'not kept at commit (commit answered {ended!r}; {kept} rows)'
        )

    probe_login(who, scenario)


@requires_database
@pytest.mark.parametrize('kind', IN_A_TRANSACTION)
@pytest.mark.parametrize('function', FUNCTIONS)
def test_rule1_pin_a_superuser_in_a_read_only_transaction_gets_no_answer_and_its_next_select_runs(
    probe_login,
    function,
    kind,
):
    """Any other way the probe can fail: a superuser in a READ ONLY transaction (the server refuses CREATE TEMP TABLE
    there), on a session that has not measured before. The answer is None and the transaction's next SELECT runs; the
    row it wrote (in a temporary table, which a read-only transaction may write) is kept at commit."""

    async def scenario(probe):
        connection = await probe.connect()
        if await connection.fetchval("SELECT to_regclass('pg_temp._fridge_df') IS NOT NULL"):
            pytest.fail('precondition: a new session already holds _fridge_df')
        await connection.execute('CREATE TEMP TABLE g39_read_only_work (n int)')
        opened = await start(connection, kind, readonly=True)
        if await connection.fetchval("SELECT current_setting('transaction_read_only')") != 'on':
            pytest.fail('precondition: the transaction is not read-only')
        await connection.execute('INSERT INTO g39_read_only_work VALUES (1)')
        before = await connection.fetchval(TRANSACTION)
        answer = await check(function, connection)
        following = await answered(connection.fetchval('SELECT count(*) FROM g39_read_only_work'))
        same = await answered(connection.fetchval(TRANSACTION))
        ended = await end(connection, opened)
        kept = await answered(connection.fetchval('SELECT count(*) FROM g39_read_only_work'))
        report(
            'rule 1, read only',
            function=function,
            kind=kind,
            answer=answer,
            next=following,
            transaction=[before, same],
            commit=ended,
            kept=kept,
        )
        assert following == {'value': 1}, (
            f'rule 1: after {function} as a superuser in a READ ONLY transaction ({kind}), its next SELECT did not '
            f'run: {following}'
        )
        assert same == {'value': before}, (
            f'rule 1: after {function} as a superuser, the READ ONLY transaction ({kind}) is not the one it had open: '
            f'{same}, before {before}'
        )
        assert kept == {'value': 1}, (
            f'rule 1: after {function} as a superuser in a READ ONLY transaction ({kind}), the row it wrote was not '
            f'kept at commit (commit answered {ended!r}; {kept})'
        )
        assert answer == SKIPPED, f'rule 1: in a READ ONLY transaction {function} answers None: {answer}'

    probe_login('superuser', scenario)


# --- Rule 2: a login that may not run the probe is sent no statement the server refuses -----------------------------


@requires_database
@pytest.mark.parametrize('kind', ANY_KIND)
@pytest.mark.parametrize('function', FUNCTIONS)
@pytest.mark.parametrize('who', CANNOT_MEASURE)
def test_rule2_the_server_refuses_no_statement_of_the_check(probe_login, who, function, kind):
    """The check, asked about more room than any disk has, twice, each time in a new session: with exit_on_error on
    around the call (any ERROR the server raises then ends the session) the session lives on, the same backend; with
    the query logger on, no statement it sent got an error. Both times it decides that it cannot measure and goes on
    (None, no 507)."""

    async def scenario(probe):
        client = await logged_check(probe, function, kind)
        connection = await probe.connect()
        pid = connection.get_server_pid()
        opened = await start(connection, kind)
        await connection.execute('SET exit_on_error = on')
        if await connection.fetchval("SELECT current_setting('exit_on_error')") != 'on':
            pytest.fail(f'precondition: exit_on_error is not on for {who}')
        answer = await check(function, connection, NO_ROOM_BYTES)
        alive = await answered(connection.fetchval('SELECT pg_backend_pid()'))
        if alive == {'value': pid}:
            await connection.execute('RESET exit_on_error')
        ended = await end(connection, opened)
        report(
            'rule 2, refused statements',
            who=who,
            function=function,
            kind=kind,
            client=client,
            answer=answer,
            alive=alive == {'value': pid},
            after=alive,
            commit=ended,
        )
        assert alive == {'value': pid} and not client['refused'], (
            f'rule 2: as {who}, {function} ({kind}) sent statements the server refused: {client["refused"]}; with '
            f'exit_on_error on, the session {"went on" if alive == {"value": pid} else "ended"} ({alive})'
        )
        assert answer == SKIPPED and client['answer'] == SKIPPED, (
            f'rule 2: as {who}, {function} ({kind}) decides it cannot measure and goes on: {answer}, {client["answer"]}'
        )

    probe_login(who, scenario)


@requires_database
@pytest.mark.parametrize('kind', ANY_KIND)
@pytest.mark.parametrize('function', FUNCTIONS)
@pytest.mark.parametrize('who', CANNOT_MEASURE)
def test_rule2_the_check_leaves_nothing_in_the_session(probe_login, who, function, kind):
    """The session's state (temporary relations, SET settings, advisory locks, cursors, prepared statements beyond
    asyncpg's own, LISTEN channels, whether it is in a transaction) is the same right after the check as right before
    it, and, once the caller's transaction has ended, the same as before it began."""

    async def scenario(probe):
        connection = await probe.connect()
        outside = await session_state(connection)
        opened = await start(connection, kind)
        before = await session_state(connection)
        answer = await check(function, connection, NO_ROOM_BYTES)
        inside = await answered(session_state(connection))
        ended = await end(connection, opened)
        after = await answered(session_state(connection))
        report(
            'rule 2, the session',
            who=who,
            function=function,
            kind=kind,
            answer=answer,
            before=before,
            inside=inside,
            commit=ended,
            after=after,
        )
        assert inside == {'value': before}, (
            f'rule 2: as {who}, {function} ({kind}) left the session otherwise than it found it: {inside}, before '
            f'{before}'
        )
        assert after == {'value': outside}, (
            f'rule 2: as {who}, after {function} and the end of the transaction ({kind}, {ended!r}) the session is '
            f'otherwise than before: {after}, before {outside}'
        )

    probe_login(who, scenario)


# --- Rule 3: whoever may measure, measures ---------------------------------------------------------------------------


@requires_database
@pytest.mark.parametrize('kind', ANY_KIND)
@pytest.mark.parametrize('who', MAY_MEASURE)
def test_rule3_whoever_may_measure_measures_in_and_out_of_a_transaction(probe_login, caplog, who, kind):
    """(total, free) from db_volume_bytes, free from db_free_bytes; with room require_free_space goes on and logs its
    measured line; with no room it raises today's 507 with today's words; after all four the caller's transaction
    goes on, the same one (a caller with none is left with none)."""
    caplog.set_level(logging.INFO, logger='fridge.disk')

    async def scenario(probe):
        connection = await probe.connect()
        opened = await start(connection, kind)
        before = await connection.fetchval(TRANSACTION) if opened is not None else None
        volume = await check('db_volume_bytes', connection)
        free = await check('db_free_bytes', connection)
        since = len(caplog.records)
        room = await check('require_free_space', connection, 0)
        lines = disk_lines(caplog, since)
        refused = await check('require_free_space', connection, NO_ROOM_BYTES)
        in_transaction = connection.is_in_transaction()
        same = await answered(connection.fetchval(TRANSACTION)) if opened is not None else None
        following = await answered(connection.fetchval('SELECT 1'))
        ended = await end(connection, opened)
        report(
            'rule 3, the check',
            who=who,
            kind=kind,
            volume=volume,
            free=free,
            room=room,
            lines=lines,
            refused=refused,
            next=following,
            in_transaction=in_transaction,
            transaction=[before, same],
            commit=ended,
        )
        total_free = volume.get('value')
        assert (
            isinstance(total_free, list)
            and len(total_free) == 2
            and all(isinstance(n, int) and not isinstance(n, bool) for n in total_free)
            and 0 <= total_free[1] <= total_free[0]
        ), f'rule 3: as {who} ({kind}) db_volume_bytes answers (total, free): {volume}'
        assert isinstance(free.get('value'), int) and free['value'] >= 0, (
            f'rule 3: as {who} ({kind}) db_free_bytes answers the free bytes: {free}'
        )
        if room.get('status') == 507:
            pytest.fail(f"precondition: the check refused as {who} with room: the test database's volume is full")
        assert room == {'value': None} and measured(lines), (
            f'rule 3: as {who} ({kind}) the check with room goes on after measuring: {room}, lines {lines}'
        )
        assert refused_507(refused, WHAT, NO_ROOM_BYTES), (
            f"rule 3: as {who} ({kind}) the check with no room is refused with today's words and status: {refused}"
        )
        assert following == {'value': 1}, f'rule 1: as {who} ({kind}) the next statement did not run: {following}'
        assert in_transaction == (opened is not None) and same == (None if opened is None else {'value': before}), (
            f"rule 1: as {who} the check changed the caller's transaction ({kind}): in a transaction "
            f'{in_transaction}, {same}, before {before}'
        )

    probe_login(who, scenario)


# --- Rule 5's pins on the check itself -------------------------------------------------------------------------------


@requires_database
def test_pin_rule5_the_507s_words_status_and_log_line(probe_login, caplog):
    caplog.set_level(logging.INFO, logger='fridge.disk')

    async def scenario(probe):
        connection = await probe.connect()
        since = len(caplog.records)
        refused = await check('require_free_space', connection, NO_ROOM_BYTES)
        lines = disk_lines(caplog, since)
        report('rule 5, the 507', refused=refused, lines=lines)
        assert refused.get('raised') == 'HTTPException' and refused.get('status') == 507, f'rule 5: {refused}'
        words = words_507(WHAT, NO_ROOM_BYTES).fullmatch(str(refused['detail']))
        assert words, f"rule 5: the 507's words changed: {refused['detail']!r}"
        errors = [message for level, message in lines if level == 'ERROR']
        logged = [log_line_507(WHAT, NO_ROOM_BYTES).fullmatch(message) for message in errors]
        assert len(errors) == 1 and logged[0], f"rule 5: the 507's log line changed: {lines}"
        assert logged[0].group(1) == words.group(1), f'rule 5: the log line and the 507 show other free space: {lines}'

    probe_login('superuser', scenario)


@requires_database
@pytest.mark.parametrize('who', CANNOT_MEASURE)
def test_pin_rule5_a_login_that_cannot_measure_is_never_refused_outside_a_transaction(probe_login, caplog, who):
    """Section 0's intent, outside a transaction (where main already holds it): no answer, and no refusal of more room
    than any disk has."""
    caplog.set_level(logging.INFO, logger='fridge.disk')

    async def scenario(probe):
        connection = await probe.connect()
        since = len(caplog.records)
        volume = await check('db_volume_bytes', connection)
        refused = await check('require_free_space', connection, NO_ROOM_BYTES)
        lines = disk_lines(caplog, since)
        report('rule 5, never refused', who=who, volume=volume, refused=refused, lines=lines)
        assert volume == SKIPPED, f'rule 5: as {who} db_volume_bytes answers None: {volume}'
        assert refused == SKIPPED, f'rule 5: as {who} the check goes on without the gate: {refused}'
        assert not measured(lines) and not [line for line in lines if line[0] == 'ERROR'], f'rule 5: {lines}'

    probe_login(who, scenario)


# --- The callers, as the product runs them ---------------------------------------------------------------------------
# The drivers (from the first round, assertions taken out; three of them changed to show an effect of their own, and
# two added: placement and the mirror's local bulk set). Each sets its case up with room, then `fill`s (no room: the
# gate's headroom larger than any disk), `mark`s (the gate's lines from here on are the case's), runs the operation,
# and says in `wrote` whether the operation's own effect is there afterwards.

GIN = 'idx_samples_metadata_gin'
DATASETS = (
    'INSERT INTO datasets (id, name, is_global, everyone_level) '
    "VALUES (1, 'training', TRUE, 3), (2, 'other', TRUE, 3)"
)
COORDINATES = "SELECT count(*) FROM embedding_coordinates WHERE dataset_id = 1 AND field_name = 'clip'"
# A layout of dataset 1's 'clip' vectors written by hand (as the SDK's upload would): each sample at (id, id % 3).
LAYOUT = (
    'INSERT INTO embedding_coordinates (sample_id, field_name, x, y, dataset_id) '
    "SELECT i, 'clip', i, i % 3, 1 FROM unnest($1::int[]) i"
)
# The spec's way (test_index_review_survives_drops_spec.application_role), used only when the login cannot run
# schema.sql itself: the superuser makes the schema's objects and the login gets every right on them.
GRANTS = (
    'GRANT USAGE, CREATE ON SCHEMA {namespace} TO {role}; '
    'GRANT ALL ON ALL TABLES IN SCHEMA {namespace} TO {role}; '
    'GRANT ALL ON ALL SEQUENCES IN SCHEMA {namespace} TO {role}; '
    'GRANT ALL ON ALL ROUTINES IN SCHEMA {namespace} TO {role}'
)


@dataclass
class Case:
    who: str
    room: bool
    namespace: str
    login: str  # the product's DSN
    settings: Dict[str, str]
    pool: Any  # the product's pool: db.pool, and the runner slots' pool
    admin: Any  # a superuser pool on the same schema: setup that is not the case, and reading what happened
    db: Database
    monkeypatch: Any
    caplog: Any
    owner: str
    since: int = 0

    def fill(self) -> None:
        """From here on a gate that measures refuses (the cases without room)."""
        if not self.room:
            self.monkeypatch.setattr(diskspace, 'HEADROOM_BYTES', FULL_HEADROOM)

    def mark(self) -> None:
        """The gate's lines reported are those logged from here on."""
        self.since = len(self.caplog.records)

    def gate(self) -> List[List[str]]:
        return disk_lines(self.caplog, self.since)


@pytest.fixture
def run_case(monkeypatch, caplog):
    """A schema of its own, from schema.sql run by a login role that owns it (an L0, or the case's own login), with
    datasets 1 and 2; the product's pool logs in as `who`. Returns the scenario's outcome, its gate lines added, and
    prints it as one G39 line."""

    def run(who: str, room: bool, name: str, scenario: Callable[[Case], Any]) -> Dict[str, Any]:
        caplog.set_level(logging.INFO, logger='fridge.disk')

        async def execute() -> Dict[str, Any]:
            dsn = os.environ['FRIDGE_TEST_POSTGRES_DSN']
            admin_connection = await asyncpg.connect(dsn)
            namespace = f'g39_{uuid.uuid4().hex[:12]}'
            settings = {'search_path': f'{namespace},public', 'statement_timeout': '30000', **PLANNING}
            roles: List[str] = []
            pools: List[Any] = []

            async def pool_for(login: str) -> Any:
                pool = await asyncpg.create_pool(
                    login,
                    min_size=1,
                    max_size=8,
                    init=init_connection,
                    server_settings=settings,
                )
                pools.append(pool)
                return pool

            try:
                await admin_connection.execute(
                    'CREATE EXTENSION IF NOT EXISTS postgis; CREATE EXTENSION IF NOT EXISTS vector',
                )
                owner_login = await make_login(admin_connection, 'L0' if who == 'superuser' else who, roles)
                role = roles[0]
                await admin_connection.execute(f'CREATE SCHEMA {namespace} AUTHORIZATION {role}')
                admin = await pool_for(dsn)
                owner_pool = await pool_for(owner_login)
                schema = SCHEMA_SQL.read_text()
                try:
                    await owner_pool.execute(schema)
                    await owner_pool.execute(DATASETS)
                    owner = 'login'
                except asyncpg.PostgresError as error:
                    owner = f'superuser, rights granted ({type(error).__name__}: {str(error)[:120]})'
                    await admin.execute(schema)
                    await admin.execute(DATASETS)
                    await admin.execute(GRANTS.format(namespace=namespace, role=role))
                login = dsn if who == 'superuser' else owner_login
                product = await pool_for(login)
                seen = tuple(await product.fetchrow("SELECT current_user::text, current_setting('is_superuser')"))
                if (seen[1] == 'on') != (who == 'superuser') or (who != 'superuser' and seen[0] != role):
                    pytest.fail(f'precondition: the product logs in as {seen}, not as {who}')
                database = Database()
                database.pool = product
                monkeypatch.setattr(backend_database.db, 'pool', product)
                monkeypatch.setattr(datasets, '_array_columns_cache', None)
                case = Case(who, room, namespace, login, settings, product, admin, database, monkeypatch, caplog, owner)
                case.mark()
                outcome = await scenario(case)
                outcome['gate'] = case.gate()
                outcome['owner'] = owner
                return outcome
            finally:
                for pool in pools:
                    try:
                        await asyncio.wait_for(pool.close(), 30)
                    except (asyncio.TimeoutError, TimeoutError):
                        pool.terminate()
                await drop_all(admin_connection, namespace, roles)
                await admin_connection.close()

        outcome = asyncio.run(execute())
        report(name, who=who, room=room, **outcome)
        return outcome

    return run


async def attempt(awaitable: Any) -> Tuple[Dict[str, Any], Any]:
    """(done, with its answer | refused, by the gate's 507 wherever it surfaced | error, anything else; the value)."""
    try:
        value = await awaitable
    except Exception as error:
        detail = error.detail if isinstance(error, HTTPException) else str(error)
        outcome = {
            'did': 'refused' if REFUSED in str(detail) else 'error',
            'error': type(error).__name__,
            'sqlstate': getattr(error, 'sqlstate', None),
            'status': getattr(error, 'status_code', None),
            'detail': str(detail)[:300],
        }
        return outcome, error
    answer = {'status': value.status_code, 'body': json.loads(value.body)} if hasattr(value, 'body') else value
    return {'did': 'done', 'answer': str(answer)[:200]}, value


def job_outcome(job: Dict[str, Any]) -> Dict[str, Any]:
    error = job.get('error') or {}
    message = str(error.get('message') if isinstance(error, dict) else error)
    if job['state'] == 'succeeded':
        did = 'done'
    elif job['state'] == 'failed' and REFUSED in message:
        did = 'refused'
    else:
        did = 'error'
    return {
        'did': did,
        'job_state': job['state'],
        'job_error': error,
        'job_message': job.get('message'),
        'job_failures': job.get('failures'),
    }


async def run_job(case: Case, job_id: Any, handlers: Dict[str, Any], policies: Dict[str, Any], **as_who: Any):
    """The job run by a runner slot (ServerWorker.run_once) on the product's pool, as its login (or the pool and login
    given), unit by unit until it ends; a unit waiting for its retry is made due at once."""
    pool, login = as_who.get('pool', case.pool), as_who.get('login', case.login)
    worker = ServerWorker(
        pool,
        handlers,
        heartbeat_connect=heartbeat_connector(login, server_settings={'search_path': case.settings['search_path']}),
        policies=policies,
        step_budget_seconds=0.001,
    )
    for _ in range(UNITS):
        if await case.admin.fetchval('SELECT state FROM jobs WHERE id = $1', job_id) in TERMINAL:
            break
        await case.admin.execute(
            "UPDATE jobs SET available_at = clock_timestamp() WHERE id = $1 AND state = 'queued'",
            job_id,
        )
        await worker.run_once()
    return dict(await case.admin.fetchrow('SELECT * FROM jobs WHERE id = $1', job_id))


async def seed(case: Case, n: int = 6) -> List[int]:
    """n images in dataset 1, each with a 'clip' vector, through the product's own ingest (add_samples and the
    embeddings upload, both gated outside a transaction)."""
    samples = [{'filepath': f's3://images/img-{i}.jpg', 'metadata': {'score': i}} for i in range(n)]
    await datasets.add_samples(1, {'samples': samples}, user=USER)
    ids = [row['id'] for row in await case.admin.fetch('SELECT id FROM samples WHERE dataset_id = 1 ORDER BY id')]
    await embeddings.upload_embeddings(
        1,
        [embeddings.EmbeddingUpload(sample_id=i, vector=[1.0, float(k), 0.5]) for k, i in enumerate(ids)],
        USER,
    )
    return ids


async def count(case: Case, query: str, *args: Any) -> int:
    return int(await case.admin.fetchval(query, *args))


async def remove_gin(case: Case) -> None:
    """The core GIN removed by the index advisor, by the superuser (not the case)."""
    definition = await case.admin.fetchval(
        'SELECT pg_get_indexdef(c.oid) FROM pg_class c WHERE c.relname = $1 '
        'AND c.relnamespace = current_schema()::regnamespace',
        GIN,
    )
    job = await index_actions.submit_drop(case.admin, GIN, USER, definition=definition)
    ended = await run_job(
        case,
        job['id'],
        {index_actions.DROP_KIND: index_actions.drop_handler(case.admin)},
        {index_actions.DROP_KIND: index_actions.POLICY},
        pool=case.admin,
        login=os.environ['FRIDGE_TEST_POSTGRES_DSN'],
    )
    if ended['state'] != 'succeeded':
        pytest.fail(f'precondition: the removal of {GIN} ended {ended["state"]}: {ended["error"]}')


class FakeUMAP:
    """umap.UMAP as the reduce calls it, without a fit: every point at the origin."""

    def __init__(self, **kwargs: Any):
        pass

    def fit_transform(self, vectors: Any) -> Any:
        return np.zeros((len(vectors), 2))


class PastTheGate(Exception):
    """The region load got past its free-space gate to reading its file."""


async def ingest_case(case: Case) -> Dict[str, Any]:  # routers/datasets.py add_samples, before its transaction
    await seed(case)
    case.fill()
    case.mark()
    outcome, _ = await attempt(
        datasets.add_samples(1, {'samples': [{'filepath': 'g39-new.jpg', 'metadata': {'g39': 1}}]}, user=USER),
    )
    outcome['wrote'] = await count(case, "SELECT count(*) FROM samples WHERE filepath = 'g39-new.jpg'") == 1
    return outcome


async def embeddings_case(case: Case) -> Dict[str, Any]:  # routers/embeddings.py upload_embeddings, a bare acquire
    ids = await seed(case)
    case.fill()
    case.mark()
    outcome, _ = await attempt(
        embeddings.upload_embeddings(
            1,
            [embeddings.EmbeddingUpload(sample_id=i, vector=[0.5, 0.5, 0.5]) for i in ids],
            USER,
        ),
    )
    written = await count(case, "SELECT count(*) FROM embeddings WHERE dataset_id = 1 AND vector = '[0.5,0.5,0.5]'")
    outcome['wrote'] = written == len(ids)
    return outcome


async def patch_embeddings_case(case: Case) -> Dict[str, Any]:  # routers/embeddings.py upload_patch_embeddings
    ids = await seed(case)
    case.fill()
    case.mark()
    outcome, _ = await attempt(
        embeddings.upload_patch_embeddings(
            1,
            [embeddings.PatchEmbeddingUpload(sample_id=i, vector=[0.1, 0.2, 0.3], patch_scale='2x2') for i in ids],
            USER,
        ),
    )
    written = await count(case, "SELECT count(*) FROM embeddings WHERE field_name = 'clip_patch_2x2_r0c0'")
    outcome['wrote'] = written == len(ids)
    return outcome


async def hashes_case(case: Case) -> Dict[str, Any]:  # routers/hashes.py upload_hashes, a bare acquire
    ids = await seed(case)
    uploads = [hashes.HashUpload(sample_id=i, field_name='phash', hash_hex='ff' * 8) for i in ids]
    case.fill()
    case.mark()
    outcome, _ = await attempt(hashes.upload_hashes(1, uploads, USER))
    outcome['wrote'] = await count(case, "SELECT count(*) FROM sample_hashes WHERE field_name = 'phash'") == len(ids)
    return outcome


async def bulk_set_case(case: Case) -> Dict[str, Any]:  # routers/datasets.py bulk_set_metadata, a bare acquire
    ids = await seed(case)
    case.fill()
    case.mark()
    outcome, _ = await attempt(
        datasets.bulk_set_metadata(1, datasets.BulkSetRequest(sample_ids=ids, metadata={'g39': 1}), USER),
    )
    written = await count(case, "SELECT count(*) FROM samples WHERE metadata->>'g39' = '1'")
    outcome['wrote'] = written == len(ids)
    return outcome


async def bulk_job_case(case: Case) -> Dict[str, Any]:  # bulk_jobs.py, the job's own gate for each chunk
    ids = await seed(case)
    answer = await datasets.bulk_set_metadata(
        1,
        datasets.BulkSetRequest(sample_ids=ids, metadata={'g39': 2}, background=True),
        USER,
    )
    job_id = uuid.UUID(json.loads(answer.body)['job_id'])
    case.fill()
    case.mark()
    outcome = job_outcome(
        await run_job(case, job_id, {bulk_jobs.KIND: bulk_jobs.handler(case.pool)}, {bulk_jobs.KIND: bulk_jobs.POLICY}),
    )
    written = await count(case, "SELECT count(*) FROM samples WHERE metadata->>'g39' = '2'")
    outcome['wrote'] = written == len(ids)
    return outcome


async def version_case(case: Case) -> Dict[str, Any]:  # routers/versions.py create_version, before its transaction
    await seed(case)
    case.fill()
    case.mark()
    outcome, _ = await attempt(versions.create_version(1, versions.CreateVersionRequest(name='g39'), 'admin'))
    outcome['wrote'] = await count(case, "SELECT count(*) FROM dataset_versions WHERE name = 'g39'") == 1
    return outcome


async def revert_case(case: Case) -> Dict[str, Any]:  # routers/versions.py _restore_version, before its transaction
    ids = await seed(case)
    version = await versions.create_version(1, versions.CreateVersionRequest(name='g39-before'), 'admin')
    await datasets.bulk_set_metadata(1, datasets.BulkSetRequest(sample_ids=ids, metadata={'g39': 3}), USER)
    case.fill()
    case.mark()
    outcome, _ = await attempt(versions.revert_to_version(1, version['id'], user=USER))
    outcome['wrote'] = await count(case, "SELECT count(*) FROM samples WHERE metadata ? 'g39'") == 0
    return outcome


async def viz_rank_case(case: Case) -> Dict[str, Any]:  # routers/embeddings.py recompute_viz_rank, a bare acquire
    ids = await seed(case)
    await case.admin.execute(LAYOUT, ids)
    ranks = "SELECT count(*) FROM embedding_viz_rank WHERE dataset_id = 1 AND field_name = 'clip'"
    if await count(case, ranks):
        pytest.fail('precondition: the layout written by hand was ranked before the rebuild')
    case.fill()
    case.mark()
    outcome, _ = await attempt(embeddings.recompute_viz_rank(1, 'clip', full=True, user=USER))
    outcome['wrote'] = await count(case, ranks) == len(ids)
    return outcome


async def coordinates_case(case: Case) -> Dict[str, Any]:  # routers/embeddings.py upload_coordinates, IN a transaction
    ids = await seed(case)
    case.fill()
    case.mark()
    outcome, _ = await attempt(
        embeddings.upload_coordinates(
            1,
            'clip',
            [embeddings.CoordinateUpdate(sample_id=i, x=float(k), y=k / 3) for k, i in enumerate(ids)],
            USER,
        ),
    )
    outcome['wrote'] = await count(case, COORDINATES) == len(ids)
    return outcome


async def reduce_case(case: Case) -> Dict[str, Any]:  # routers/embeddings.py reduce_embeddings, IN a transaction
    case.monkeypatch.setitem(sys.modules, 'umap', types.SimpleNamespace(UMAP=FakeUMAP))
    ids = await seed(case)
    case.fill()
    case.mark()
    outcome, _ = await attempt(embeddings.reduce_embeddings(1, embeddings.ReduceRequest(field_name='clip'), USER))
    outcome['wrote'] = await count(case, COORDINATES) == len(ids)
    return outcome


async def restore_request_case(case: Case) -> Dict[str, Any]:  # index_actions.py submit_restore, IN a transaction
    await seed(case)
    await remove_gin(case)
    case.fill()
    case.mark()
    outcome, _ = await attempt(advisor_router.restore_index(GIN, wait=False, user=USER))
    queued = [
        row['id'] for row in await case.admin.fetch('SELECT id FROM jobs WHERE kind = $1', index_actions.RESTORE_KIND)
    ]
    linked = await case.admin.fetchval('SELECT restore_job_id FROM removed_indexes WHERE index_name = $1', GIN)
    outcome['restore_jobs'] = len(queued)
    outcome['wrote'] = len(queued) == 1 and linked == queued[0]
    return outcome


async def restore_job_case(case: Case) -> Dict[str, Any]:  # index_actions.py restore_handler, a bare acquire
    await seed(case)
    await remove_gin(case)
    job = await index_actions.submit_restore(case.admin, GIN, USER)  # by the superuser: the request is another case
    case.fill()
    case.mark()
    outcome = job_outcome(
        await run_job(
            case,
            job['id'],
            {index_actions.RESTORE_KIND: index_actions.restore_handler(case.pool)},
            {index_actions.RESTORE_KIND: index_actions.POLICY},
        ),
    )
    # In the case's schema: public holds the harness's own schema.sql, the same index included.
    back = await case.admin.fetchval("SELECT to_regclass(format('%I.%I', current_schema(), $1::text)) IS NOT NULL", GIN)
    outcome['wrote'] = bool(back)
    return outcome


async def follower_link(case: Case) -> int:
    """This instance as its own primary (the follower tests' setup): dataset 1 followed by a follower 'lab', the link
    to it here. The setup's stub of the mirror's gate is undone: the gate is the case."""
    from backend import follower_sync
    from backend.routers import followers
    from backend.tests import test_follower_sync as follower_tests

    # The module's own name for the gate, which the setup stubs (an import there, so read by name).
    gate = getattr(follower_sync, 'require_free_space')
    _, link_id = await follower_tests.setup(case.monkeypatch, case.db)
    case.monkeypatch.setattr(follower_sync, 'require_free_space', gate)
    follower = await case.admin.fetchval('SELECT id FROM followers')
    await followers.follow_dataset(follower, 1, followers.FollowOptions(), user=USER)
    return link_id


async def sync_once(case: Case, link_id: int) -> Dict[str, Any]:
    """One sync job of the link, queued as the product queues one and run through its handler: the job as it ended."""
    from backend import follower_sync

    await follower_sync.queue_sync(case.pool, link_id)
    job_id = await case.admin.fetchval(
        "SELECT id FROM jobs WHERE kind = $1 AND state = 'queued' ORDER BY created_at DESC LIMIT 1",
        follower_sync.KIND,
    )
    if job_id is None:
        pytest.fail('precondition: no sync job was queued')
    return await run_job(
        case,
        job_id,
        {follower_sync.KIND: follower_sync.handler(case.pool)},
        {follower_sync.KIND: follower_sync.POLICY},
    )


async def mirror_now(case: Case) -> Dict[str, Any]:
    """The mirror's row as the sync left it, with its samples and its vectors counted."""
    row = await case.admin.fetchrow(
        """SELECT dataset_id, state, last_error, failures, copy_total, cardinality(copy_blocks) AS blocks_left,
                  vector_fields, round(extract(epoch FROM retry_after - now()))::int AS retry_in_seconds
           FROM mirrors ORDER BY dataset_id DESC LIMIT 1""",
    )
    if row is None:
        return {'mirror': None, 'vectors': 0}
    mirror = dict(row)
    mirror['mirror_samples'] = await count(
        case,
        'SELECT count(*) FROM mirror_samples WHERE dataset_id = $1',
        mirror['dataset_id'],
    )
    mirror['vectors'] = await count(case, 'SELECT count(*) FROM embeddings WHERE dataset_id = $1', mirror['dataset_id'])
    return mirror


async def follower_sync_case(case: Case) -> Dict[str, Any]:  # follower_sync.py write_vectors, IN a publication
    await seed(case)
    link_id = await follower_link(case)
    case.fill()
    case.mark()
    outcome = job_outcome(await sync_once(case, link_id))
    mirror = await mirror_now(case)
    outcome['mirror'] = mirror
    # A mirror's failure is put on the mirror (note_failure) and the job goes on: it ends succeeded.
    if outcome['did'] == 'done' and mirror.get('last_error'):
        outcome['did'] = 'refused' if REFUSED in mirror['last_error'] else 'error'
    outcome['wrote'] = mirror.get('vectors') == 6 and not mirror.get('last_error')
    return outcome


async def patch_import_case(case: Case) -> Dict[str, Any]:  # patch_import.py, IN the step's publication
    from backend import patch_import
    from backend.tests import test_patch_import as patch_tests

    await seed(case)
    files = {
        patch_tests.PATH + 'info.json': json.dumps(patch_tests.INFO).encode(),
        patch_tests.PATH + 'a.parquet': patch_tests.parquet(
            [(f's3://images/img-{i}.jpg', patch_tests.tiles(i)) for i in range(3)],
        ),
    }
    case.monkeypatch.setattr(patch_import, 's3_client', AsyncMock(return_value=patch_tests.FakeS3(files)))
    answer = await embeddings.import_patch_vectors(
        1,
        embeddings.PatchVectorImport(prefix=patch_tests.PREFIX, build_indexes=False),
        user=USER,
    )
    job_id = uuid.UUID(json.loads(answer.body)['job_id'])
    case.fill()
    case.mark()
    outcome = job_outcome(
        await run_job(
            case,
            job_id,
            {patch_import.KIND: patch_import.handler(case.pool)},
            {patch_import.KIND: patch_import.POLICY},
        ),
    )
    written = await count(case, "SELECT count(*) FROM embeddings WHERE field_name LIKE 'clip_patch_4x4_%'")
    outcome['patch_vectors'] = written
    outcome['wrote'] = written == 3 * 16
    return outcome


async def placement_case(case: Case) -> Dict[str, Any]:  # map_placement.py _measure, through the placement job
    from backend import map_placement

    ids = await seed(case)
    # A layout of the six written by hand (an SDK layout, no re-fit state) and ranked: new samples are placed on it.
    await case.admin.execute(LAYOUT, ids)
    await case.admin.execute("SELECT recompute_viz_rank(1, 'clip', TRUE)")
    new_samples = [{'filepath': f's3://images/new-{i}.jpg', 'metadata': {'score': 9}} for i in range(2)]
    await datasets.add_samples(1, {'samples': new_samples}, user=USER)
    new = [
        row['id']
        for row in await case.admin.fetch(
            "SELECT id FROM samples WHERE dataset_id = 1 AND filepath LIKE 's3://images/new-%' ORDER BY id",
        )
    ]
    await embeddings.upload_embeddings(
        1,
        [embeddings.EmbeddingUpload(sample_id=i, vector=[1.0, 2.5, 0.5]) for i in new],
        USER,
    )
    waiting = await case.admin.fetch(
        "SELECT sample_id FROM embedding_projection_pending WHERE dataset_id = 1 AND field_name = 'clip'",
    )
    if sorted(row['sample_id'] for row in waiting) != new:
        pytest.fail(f'precondition: the samples waiting to be placed are {[dict(row) for row in waiting]}, not {new}')
    job_id = await case.admin.fetchval("SELECT id FROM jobs WHERE kind = $1 AND state = 'queued'", map_placement.KIND)
    if job_id is None:
        queued = await map_placement.schedule_placements(case.admin)
        job_id = queued[0]['id'] if queued else None
    if job_id is None:
        pytest.fail('precondition: no placement job was queued for the new samples')
    case.fill()
    case.mark()
    outcome = job_outcome(
        await run_job(
            case,
            job_id,
            {map_placement.KIND: map_placement.handler(case.pool)},
            {map_placement.KIND: map_placement.POLICY},
        ),
    )
    placed = await count(
        case,
        "SELECT count(*) FROM embedding_coordinates WHERE field_name = 'clip' AND sample_id = ANY($1::int[])",
        new,
    )
    outcome['placed'] = placed
    outcome['wrote'] = placed == len(new)
    return outcome


async def local_bulk_set_case(case: Case) -> Dict[str, Any]:  # routers/datasets.py _bulk_set_local, a bare acquire
    mirrored = [{'filepath': f's3://images/m-{i}.jpg', 'metadata': {'crop': 'corn'}} for i in range(3)]
    await datasets.add_samples(2, {'samples': mirrored}, user=USER)
    # Dataset 2 made a mirror as the local-field tests make one: its fields the primary's.
    await case.admin.execute('INSERT INTO mirrors (dataset_id, origin_dataset_id, feed_cursor) VALUES (2, 7, 0)')
    await case.admin.execute("UPDATE dataset_fields SET owner = 'primary' WHERE dataset_id = 2")
    ids = [row['id'] for row in await case.admin.fetch('SELECT id FROM samples WHERE dataset_id = 2 ORDER BY id')]
    case.fill()
    case.mark()
    outcome, _ = await attempt(
        datasets.bulk_set_metadata(2, datasets.BulkSetRequest(sample_ids=ids, metadata={'@local.g39': 1}), USER),
    )
    written = await count(case, "SELECT count(*) FROM samples WHERE dataset_id = 2 AND local_metadata->>'g39' = '1'")
    outcome['wrote'] = written == len(ids)
    return outcome


async def rank_case(case: Case) -> Dict[str, Any]:  # map_refit.py _before_rank, a bare acquire (called directly)
    await seed(case)
    await case.admin.execute("INSERT INTO embedding_map_state (dataset_id, field_name) VALUES (1, 'clip')")
    job_id = uuid.uuid4()
    case.fill()
    case.mark()
    outcome, _ = await attempt(map_refit._before_rank(case.pool, {'id': job_id}, 1, 'clip'))
    active = await case.admin.fetchval(
        "SELECT active_job_id FROM embedding_map_state WHERE dataset_id = 1 AND field_name = 'clip'",
    )
    outcome['wrote'] = active == job_id
    return outcome


async def regions_case(case: Case) -> Dict[str, Any]:  # regions.py handler, a bare acquire (called directly)
    def past_the_gate(boundary_set: Any) -> Optional[bytes]:
        raise PastTheGate(boundary_set.name)

    case.monkeypatch.setattr(regions, 'pinned_file', past_the_gate)
    case.fill()
    case.mark()
    job = {'id': uuid.uuid4(), 'args': {'set': next(iter(regions.SETS))}, 'created_by': None}
    outcome, _ = await attempt(regions.handler(case.pool)(job))
    if outcome.get('error') == 'PastTheGate':
        outcome['did'] = 'done'
    outcome['wrote'] = outcome['did'] == 'done'
    return outcome


async def status_case(case: Case) -> Dict[str, Any]:  # system_status.py collect, a bare acquire (db_volume_bytes)
    case.mark()
    outcome, value = await attempt(system_status.collect(case.db, {}, None))
    outcome['database_disk'] = value['database_disk'] if outcome['did'] == 'done' else None
    outcome.pop('answer', None)
    return outcome


# Where each gated call is (main), and how its refusal surfaces today.
INSIDE: Dict[str, Callable[[Case], Any]] = {
    'restore_request': restore_request_case,  # index_actions.py:266
    'follower_sync': follower_sync_case,  # follower_sync.py:662
    'patch_import': patch_import_case,  # patch_import.py:272
    'reduce': reduce_case,  # routers/embeddings.py:675
    'coordinates': coordinates_case,  # routers/embeddings.py:1917
}
OUTSIDE: Dict[str, Callable[[Case], Any]] = {
    'restore_job': restore_job_case,  # index_actions.py:569
    'rank': rank_case,  # map_refit.py:1302 (an internal, rule 5's pins only)
    'regions': regions_case,  # regions.py:966 (an internal, rule 5's pins only)
    'placement': placement_case,  # map_placement.py:208
    'bulk_job': bulk_job_case,  # bulk_jobs.py:980
    'hashes': hashes_case,  # routers/hashes.py:423
    'version': version_case,  # routers/versions.py:892
    'revert': revert_case,  # routers/versions.py:1831
    'patch_embeddings': patch_embeddings_case,  # routers/embeddings.py:376
    'embeddings': embeddings_case,  # routers/embeddings.py:429
    'viz_rank': viz_rank_case,  # routers/embeddings.py:2037
    'ingest': ingest_case,  # routers/datasets.py:9032
    'bulk_set': bulk_set_case,  # routers/datasets.py:9975
    'local_bulk_set': local_bulk_set_case,  # routers/datasets.py:10066
}
CALLERS = {**INSIDE, **OUTSIDE}  # system_status.py:348 is the Status page's own test
# How each refusal surfaces, as seen on main 915af7e9 (a failed job: with the type of its error).
REFUSAL = {
    **{name: 'HTTPException' for name in CALLERS},
    'bulk_job': 'failed job',
    'patch_import': 'failed job',
    'restore_job': 'failed job',
    'placement': 'failed job',
    'rank': 'MapRefitError',
    'regions': 'JobInsufficientStorage',
    'follower_sync': "the mirror's last_error",
}
JOB_ERROR = {
    'bulk_job': 'HTTPException',
    'patch_import': 'HTTPException',
    'restore_job': 'JobInsufficientStorage',
    'placement': 'HTTPException',
}


def refused_as_today(caller: str, outcome: Dict[str, Any]) -> Optional[str]:
    """What differs from today's refusal of `caller`, or None."""
    if outcome.get('did') != 'refused':
        return "not refused with the 507's words"
    form = REFUSAL[caller]
    if form == 'HTTPException':
        seen = (outcome.get('error'), outcome.get('status'))
        return None if seen == ('HTTPException', 507) else f'refused as {seen}, not as an HTTP 507'
    if form == 'failed job':
        error = outcome.get('job_error') or {}
        seen = (outcome.get('job_state'), error.get('type') if isinstance(error, dict) else error)
        return (
            None
            if seen == ('failed', JOB_ERROR[caller])
            else f'the job ended {seen}, not failed with {JOB_ERROR[caller]}'
        )
    if form == "the mirror's last_error":
        mirror = outcome.get('mirror') or {}
        if outcome.get('job_state') != 'succeeded' or REFUSED not in str(mirror.get('last_error')):
            return f"not on the mirror's last_error, with the job succeeded: {outcome.get('job_state')}, {mirror}"
        return None
    return None if outcome.get('error') == form else f"refused as {outcome.get('error')}, not as {form}"


# --- Controls: every driver kept reaches the gate --------------------------------------------------------------------


@requires_database
@pytest.mark.parametrize('room', [True, False], ids=['room', 'no room'])
@pytest.mark.parametrize('caller', list(CALLERS))
def test_control_as_a_superuser_each_driver_reaches_the_gate(run_case, caller, room):
    outcome = run_case('superuser', room, caller, CALLERS[caller])
    if room:
        assert outcome['did'] == 'done' and outcome['wrote'], (
            f'control: as a superuser with room, {caller} did not go through with its effect: {shown(outcome)}'
        )
        assert measured(outcome['gate']), f"control: as a superuser {caller}'s gate did not measure: {outcome['gate']}"
    else:
        problem = refused_as_today(caller, outcome)
        assert problem is None, f'control: as a superuser with no room, {caller}: {problem}: {shown(outcome)}'
        assert not outcome['wrote'], f'control: refused, {caller} still had its effect: {shown(outcome)}'


# --- Rule 3: L2 measures in the five callers inside a transaction ----------------------------------------------------


@requires_database
@pytest.mark.parametrize('room', [True, False], ids=['room', 'no room'])
@pytest.mark.parametrize('caller', list(INSIDE))
def test_rule3_l2_measures_in_the_callers_inside_a_transaction(run_case, caller, room):
    outcome = run_case('L2', room, caller, INSIDE[caller])
    if room:
        assert outcome['did'] == 'done' and outcome['wrote'], (
            f'rule 3: as L2 with room, {caller} did not go through with its effect: {shown(outcome)}'
        )
        assert measured(outcome['gate']), f"rule 3: as L2 {caller}'s gate did not measure: {outcome['gate']}"
    else:
        problem = refused_as_today(caller, outcome)
        assert problem is None, f'rule 3: as L2 with no room, {caller}: {problem}: {shown(outcome)}'
        assert not outcome['wrote'], f'rule 3: refused, {caller} still had its effect: {shown(outcome)}'


# --- Rule 4: the five callers inside a transaction go through as L0 and as L1 ----------------------------------------


@requires_database
@pytest.mark.parametrize('who', CANNOT_MEASURE)
@pytest.mark.parametrize('caller', list(INSIDE))
def test_rule4_each_caller_inside_a_transaction_goes_through_as_a_login_that_cannot_measure(run_case, caller, who):
    """The restore request queues its job; the mirror gets its vectors and no last_error; the patch import job
    succeeds with its vectors; reduce and the coordinates upload write their rows. The gate is skipped."""
    outcome = run_case(who, True, caller, INSIDE[caller])
    assert outcome['did'] == 'done' and outcome['wrote'], (
        f'rule 4: as {who}, {caller} did not go through with its effect: {shown(outcome)}'
    )
    assert not measured(outcome['gate']), f'rule 4: as {who} the gate is skipped: {outcome["gate"]}'


# The state the old fault leaves a mirror in, recorded on main 915af7e9 by rule 4's follower_sync as L0 and as L1 (each
# the same, and a job that ended succeeded: "1 mirror(s) failed; ..."): its next try waits 60 s.
OLD_FAULT = (
    'InFailedSQLTransactionError: current transaction is aborted, commands ignored until end of transaction block'
)
RECORDED = {
    'state': 'copying',
    'last_error': OLD_FAULT,
    'failures': 1,
    'vectors': 0,
    'mirror_samples': 0,
    'copy_total': 1,
    'blocks_left': 1,
    'vector_fields': [],
}
# The old fault, put back by hand for one try: the mirror's first vector write raises what the fault raised (25P02,
# with its words), in the same transaction (the copy step's own), whatever the check does.
OLD_FAULT_SQL = """
CREATE FUNCTION g39_old_fault() RETURNS trigger LANGUAGE plpgsql AS $g39$
BEGIN
    RAISE EXCEPTION USING ERRCODE = '25P02',
        MESSAGE = 'current transaction is aborted, commands ignored until end of transaction block';
END
$g39$;
CREATE TRIGGER g39_old_fault BEFORE INSERT OR UPDATE ON embeddings
    FOR EACH ROW WHEN (NEW.dataset_id <> 1) EXECUTE FUNCTION g39_old_fault();
"""
OLD_FAULT_GONE = 'DROP TRIGGER g39_old_fault ON embeddings; DROP FUNCTION g39_old_fault()'


@requires_database
@pytest.mark.parametrize('who', ('superuser', *CANNOT_MEASURE))
def test_rule4_d2_a_mirror_the_old_fault_left_behind_copies_its_vectors_at_its_next_try(run_case, who):
    """A mirror put, by its first try, into the state the old fault leaves it in on main (RECORDED), its wait for the
    next try then over (by hand): the next sync copies its vectors and the error clears. As a superuser (the gate
    measures) this is the scenario's own control."""

    async def scenario(case):
        await seed(case)
        link_id = await follower_link(case)
        await case.admin.execute(OLD_FAULT_SQL)
        first = job_outcome(await sync_once(case, link_id))
        await case.admin.execute(OLD_FAULT_GONE)
        left = await mirror_now(case)
        if {key: left.get(key) for key in RECORDED} != RECORDED or first['job_state'] != 'succeeded':
            pytest.fail(
                f'precondition: the first try did not leave the mirror as the old fault leaves it on main: {first}, '
                f'{left}; recorded {RECORDED}',
            )
        await case.admin.execute('UPDATE mirrors SET retry_after = now() WHERE dataset_id = $1', left['dataset_id'])
        case.mark()
        second = job_outcome(await sync_once(case, link_id))
        return {'first': first, 'left': left, 'second': second, 'mirror': await mirror_now(case)}

    outcome = run_case(who, True, 'mirror left by the old fault', scenario)
    mirror = outcome['mirror']
    assert outcome['second']['job_state'] == 'succeeded', f'rule 4 (D2): the next sync ended: {shown(outcome)}'
    assert mirror.get('vectors') == 6 and mirror.get('last_error') is None, (
        f'rule 4 (D2): as {who}, at its next try the mirror the old fault left behind did not copy its vectors and '
        f'clear its error: {shown(mirror)}'
    )


# --- Rule 5's pins: the callers outside a transaction, and the Status page -------------------------------------------


@requires_database
@pytest.mark.parametrize('who', CANNOT_MEASURE)
@pytest.mark.parametrize('caller', list(OUTSIDE))
def test_pin_rule5_each_caller_outside_a_transaction_goes_through_as_a_login_that_cannot_measure(run_case, caller, who):
    outcome = run_case(who, True, caller, OUTSIDE[caller])
    assert outcome['did'] == 'done' and outcome['wrote'], (
        f'rule 5: as {who}, {caller} did not go through with its effect: {shown(outcome)}'
    )
    assert not measured(outcome['gate']), f'rule 5: as {who} the gate is skipped: {outcome["gate"]}'


@requires_database
@pytest.mark.parametrize('who', WHO)
def test_pin_rule5_the_status_pages_answer_for_each_login(run_case, who):
    """unknown for L0 and L1; numbers for the superuser and L2 (the superuser's is this driver's control)."""
    outcome = run_case(who, True, 'status', status_case)
    disk = outcome['database_disk'] or {}
    seen = (disk.get('total_bytes'), disk.get('free_bytes'), disk.get('level'))
    if who in CANNOT_MEASURE:
        assert seen == (None, None, 'unknown'), f'rule 5: as {who} the Status page answers {shown(outcome)}'
    else:
        total, free, level = seen
        assert (
            isinstance(total, int) and isinstance(free, int) and 0 <= free <= total and level in ('ok', 'low', 'paused')
        ), f'rule 5: as {who} the Status page answers {shown(outcome)}'
