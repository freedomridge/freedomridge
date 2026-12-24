"""The free-space probe (backend/diskspace.py db_volume_bytes) against the test database, as each kind of login.

It never changes the state of its caller's transaction, whichever way it fails: afterwards the caller is in the same
transaction (the same virtual transaction), its next statement runs and its writes are kept; a caller outside a
transaction is outside one afterwards. A login that may not run it is sent nothing the server refuses and is left
with nothing in its session; whoever may run it measures, in a transaction begun by a raw BEGIN too.

The logins, made for each test and dropped at its end:
- superuser: the test database's own login;
- L0: not a superuser and a member of no predefined role;
- L1: L0 plus pg_read_all_settings (which pg_monitor carries);
- L2: L0 plus pg_read_all_settings and pg_execute_server_program, with the TEMP right on the database;
- no_temp: L2 without the TEMP right (PUBLIC's TEMP right on the database is revoked for that test, and given back).

What a login is sent is read from asyncpg's query logger on its connection: every statement, and the error the server
answered it with, if any.
"""

import asyncio
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional

import asyncpg
import pytest
from fastapi import HTTPException

from backend import diskspace
from backend.diskspace import db_volume_bytes, require_free_space

pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL test database',
)

GRANTS = {
    'L0': (),
    'L1': ('GRANT pg_read_all_settings TO {role}',),
    'L2': (
        'GRANT pg_read_all_settings, pg_execute_server_program TO {role}',
        'GRANT TEMP ON DATABASE {database} TO {role}',
    ),
    'no_temp': ('GRANT pg_read_all_settings, pg_execute_server_program TO {role}',),
}
RIGHTS = """
    SELECT r.rolsuper AS superuser,
           pg_has_role(r.oid, 'pg_read_all_settings', 'USAGE') AS reads_all_settings,
           pg_has_role(r.oid, 'pg_execute_server_program', 'USAGE') AS runs_server_programs,
           has_database_privilege(r.oid, current_database(), 'TEMP') AS makes_temp_tables
    FROM pg_roles r WHERE r.rolname = $1"""
EXPECTED_RIGHTS = {
    'L0': (False, False, False, True),
    'L1': (False, True, False, True),
    'L2': (False, True, True, True),
    'no_temp': (False, True, True, False),
}
MAY_NOT_MEASURE = ('L0', 'L1', 'no_temp')
MAY_MEASURE = ('superuser', 'L2')
# outside: autocommit; transaction: asyncpg's transaction(); raw_begin: a BEGIN statement, as routers/versions.py
# begins its snapshot; nested: inside an asyncpg savepoint, as follower_sync's isolated() step runs.
PLACES = ('outside', 'transaction', 'raw_begin', 'nested')
LEFT_BEHIND = "SELECT count(*) FROM pg_class WHERE relname = '_fridge_df' AND relnamespace = pg_my_temp_schema()"
SKIPPED = 'skipping the gate'
TRANSACTION_STATEMENTS = ('BEGIN', 'COMMIT', 'ROLLBACK', 'SAVEPOINT', 'RELEASE')
VIRTUAL_TRANSACTION = "SELECT virtualxid FROM pg_locks WHERE pid = pg_backend_pid() AND locktype = 'virtualxid'"


def error_text(error: Optional[BaseException]) -> Optional[str]:
    return None if error is None else f'{type(error).__name__}: {error}'


def same_transaction(before: Optional[str], after: Optional[str]) -> bool:
    """The caller's transaction afterwards is the one it had before (not one begun again)."""
    return before is not None and re.fullmatch(r'\d+/\d+', before) is not None and after == before


class Login:
    """A login's connection, and what it has sent."""

    def __init__(self, connection: Any):
        self.connection = connection
        self._sent: List[Any] = []
        connection.add_query_logger(self._sent.append)

    async def sent(self) -> List[Dict[str, Any]]:
        """Every statement sent so far, with the server's error if it refused it. asyncpg hands a statement to its
        query loggers with call_soon, so this lets the callbacks already scheduled run first."""
        flushed = asyncio.Event()
        asyncio.get_running_loop().call_soon(flushed.set)
        await flushed.wait()
        return [{'query': ' '.join(r.query.split()), 'refused': error_text(r.exception)} for r in self._sent]

    async def probe(self) -> Dict[str, Any]:
        """db_volume_bytes on this connection: its answer, the statements it sent and, in a transaction, the
        caller's transaction before and after it."""
        inside = self.connection.is_in_transaction()
        facts: Dict[str, Any] = {'transaction_before': await self.transaction() if inside else None}
        before = len(await self.sent())
        facts['volume'] = await db_volume_bytes(self.connection)
        facts['sent'] = (await self.sent())[before:]
        facts['transaction_after'] = await self.transaction() if inside else None
        return facts

    async def transaction(self) -> Optional[str]:
        """The caller's virtual transaction (every transaction holds a lock on its own), or the error reading it."""
        try:
            return await self.connection.fetchval(VIRTUAL_TRANSACTION)
        except asyncpg.PostgresError as error:
            return error_text(error)

    async def write(self, n: int) -> Optional[str]:
        """A write of the caller's: None when it ran, else the error."""
        return await self.run('INSERT INTO written VALUES ($1)', n)

    async def run(self, query: str, *args: Any) -> Optional[str]:
        """A statement of the caller's: None when it ran, else the error."""
        try:
            await self.connection.execute(query, *args)
            return None
        except asyncpg.PostgresError as error:
            return error_text(error)

    async def read(self) -> Optional[str]:
        """A read of the caller's: None when it ran, else the error."""
        try:
            await self.connection.fetchval('SELECT count(*) FROM written')
            return None
        except asyncpg.PostgresError as error:
            return error_text(error)

    async def kept(self) -> List[int]:
        return [row['n'] for row in await self.connection.fetch('SELECT n FROM written ORDER BY n')]


@asynccontextmanager
async def caller_transaction(connection: Any, place: str, readonly: bool = False) -> AsyncIterator[None]:
    """The caller's transaction, begun and committed as `place` says (outside: none)."""
    if place == 'outside':
        yield
    elif place == 'transaction':
        async with connection.transaction(readonly=readonly):
            yield
    elif place == 'nested':
        async with connection.transaction(readonly=readonly):
            async with connection.transaction():
                yield
    else:
        await connection.execute('BEGIN READ ONLY' if readonly else 'BEGIN ISOLATION LEVEL REPEATABLE READ')
        try:
            yield
        except BaseException:
            await connection.execute('ROLLBACK')
            raise
        await connection.execute('COMMIT')


def quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@pytest.fixture
def as_login(caplog):
    """Runs `body(login)` on a fresh connection of `who`, with a table `written` (n int) of the test's own on its
    search path. Returns the gate's log lines."""
    caplog.set_level(logging.INFO, logger='fridge.disk')

    def run(who: str, body: Callable[[Login], Awaitable[None]]) -> List[str]:
        async def execute() -> None:
            dsn = os.environ['FRIDGE_TEST_POSTGRES_DSN']
            admin = await asyncpg.connect(dsn)
            suffix = uuid.uuid4().hex[:12]
            schema, role = f'g39b_{suffix}', f'g39b_login_{suffix}'
            made_role = revoked_temp = False
            connection = None
            try:
                database = quoted(await admin.fetchval('SELECT current_database()'))
                await admin.execute(f'CREATE SCHEMA {schema}; CREATE TABLE {schema}.written (n int)')
                login = dsn
                if who != 'superuser':
                    password = uuid.uuid4().hex
                    await admin.execute(
                        f"CREATE ROLE {role} LOGIN PASSWORD '{password}' "
                        'NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS',
                    )
                    made_role = True
                    for grant in GRANTS[who]:
                        await admin.execute(grant.format(role=role, database=database))
                    await admin.execute(f'GRANT USAGE ON SCHEMA {schema} TO {role}')
                    await admin.execute(f'GRANT SELECT, INSERT ON {schema}.written TO {role}')
                    if who == 'no_temp':
                        await admin.execute(f'REVOKE TEMP ON DATABASE {database} FROM PUBLIC')
                        revoked_temp = True
                    rights = tuple(await admin.fetchrow(RIGHTS, role))
                    assert rights == EXPECTED_RIGHTS[who], f'precondition: {role} holds {rights}'
                    host = dsn.split('://', 1)[1].rpartition('@')[2]
                    login = f'postgres://{role}:{password}@{host}'
                connection = await asyncpg.connect(login, server_settings={'search_path': schema})
                superuser = await connection.fetchval("SELECT current_setting('is_superuser')")
                assert (superuser == 'on') == (who == 'superuser'), f'precondition: is_superuser {superuser}'
                await body(Login(connection))
            finally:
                if connection is not None and not connection.is_closed():
                    if connection.is_in_transaction():
                        await connection.execute('ROLLBACK')
                    await connection.execute('DISCARD TEMP')
                    await connection.close()
                if revoked_temp:
                    await admin.execute(f'GRANT TEMP ON DATABASE {database} TO PUBLIC')
                await admin.execute(f'DROP SCHEMA IF EXISTS {schema} CASCADE')
                if made_role:
                    await admin.execute(f'DROP OWNED BY {role}')
                    await admin.execute(f'DROP ROLE {role}')
                await admin.close()

        caplog.clear()
        asyncio.run(execute())
        return [record.getMessage() for record in caplog.records if record.name == 'fridge.disk']

    return run


def refused(sent: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [statement for statement in sent if statement['refused']]


@pytest.mark.parametrize('place', PLACES)
@pytest.mark.parametrize('who', MAY_NOT_MEASURE)
def test_a_login_that_may_not_measure_is_refused_nothing_and_its_callers_transaction_goes_on(as_login, who, place):
    facts: Dict[str, Any] = {}

    async def body(login: Login) -> None:
        connection = login.connection
        async with caller_transaction(connection, place):
            facts['before'] = await login.write(1)
            facts.update(await login.probe())
            facts['in_transaction'] = connection.is_in_transaction()
            facts['next'] = await login.write(2)
        facts['kept'] = await login.kept()
        facts['left_behind'] = await connection.fetchval(LEFT_BEHIND)

    lines = as_login(who, body)
    assert facts['before'] is None, facts
    assert facts['volume'] is None, facts
    assert refused(facts['sent']) == [], f'{who} {place}: the server refused a statement: {facts}'
    assert facts['next'] is None, f"{who} {place}: the caller's next statement failed: {facts}"
    assert facts['kept'] == [1, 2], f"{who} {place}: the caller's writes were not kept: {facts}"
    assert facts['left_behind'] == 0, f'{who} {place}: _fridge_df was left in the session: {facts}'
    assert facts['in_transaction'] == (place != 'outside'), facts
    if place == 'outside':
        assert [statement['query'].split()[0] for statement in facts['sent']] == ['SELECT'], facts
    else:
        assert same_transaction(facts['transaction_before'], facts['transaction_after']), facts
        queries = [statement['query'] for statement in facts['sent']]
        assert queries[0].startswith('SAVEPOINT') and queries[-1].startswith('RELEASE SAVEPOINT'), facts
        assert len(queries) == 3, facts
    assert any(SKIPPED in line for line in lines), lines


@pytest.mark.parametrize('place', PLACES)
@pytest.mark.parametrize('who', MAY_MEASURE)
def test_whoever_may_measure_measures_and_its_callers_transaction_goes_on(as_login, who, place):
    facts: Dict[str, Any] = {}

    async def body(login: Login) -> None:
        connection = login.connection
        async with caller_transaction(connection, place):
            facts['before'] = await login.write(1)
            facts.update(await login.probe())
            facts['in_transaction'] = connection.is_in_transaction()
            facts['next'] = await login.write(2)
        facts['kept'] = await login.kept()

    as_login(who, body)
    volume = facts['volume']
    assert volume is not None, f'{who} {place}: the probe did not measure: {facts}'
    total, free = volume
    assert total >= free > 0, facts
    assert refused(facts['sent']) == [], f'{who} {place}: the server refused a statement: {facts}'
    assert facts['next'] is None, f"{who} {place}: the caller's next statement failed: {facts}"
    assert facts['kept'] == [1, 2], f"{who} {place}: the caller's writes were not kept: {facts}"
    assert facts['in_transaction'] == (place != 'outside'), facts
    if place == 'outside':
        opened = [s for s in facts['sent'] if s['query'].upper().startswith(TRANSACTION_STATEMENTS)]
        assert opened == [], f'{who}: the probe opened a transaction of its own outside one: {facts}'
    else:
        assert same_transaction(facts['transaction_before'], facts['transaction_after']), facts


@pytest.mark.parametrize('place', ('transaction', 'raw_begin'))
def test_in_a_read_only_transaction_the_probe_gives_up_and_the_transaction_goes_on(as_login, place):
    """A superuser in a READ ONLY transaction: the server refuses the probe's CREATE TEMP TABLE there."""
    facts: Dict[str, Any] = {}

    async def body(login: Login) -> None:
        async with caller_transaction(login.connection, place, readonly=True):
            facts['before'] = await login.read()
            facts.update(await login.probe())
            facts['next'] = await login.read()

    lines = as_login('superuser', body)
    assert facts['before'] is None, facts
    assert facts['volume'] is None, facts
    assert [s['query'].split()[0] for s in refused(facts['sent'])] == ['CREATE'], facts
    assert facts['next'] is None, f"{place}: the caller's next statement failed: {facts}"
    assert same_transaction(facts['transaction_before'], facts['transaction_after']), facts
    assert any(SKIPPED in line for line in lines), lines


@pytest.mark.parametrize('place', ('transaction', 'raw_begin', 'nested'))
def test_a_probe_cut_off_by_the_callers_statement_timeout_leaves_the_transaction_usable(as_login, place):
    """A superuser whose transaction has a statement timeout, while the probe hangs (as `df` would on a stuck volume):
    here a trigger on the session's _fridge_df sleeps far past the timeout, so the COPY is cancelled."""
    facts: Dict[str, Any] = {}

    async def body(login: Login) -> None:
        connection = login.connection
        await connection.execute(
            'CREATE TEMP TABLE _fridge_df (line TEXT); '
            'CREATE FUNCTION pg_temp.g39b_hang() RETURNS trigger LANGUAGE plpgsql '
            'AS $$ BEGIN PERFORM pg_sleep(600); RETURN NEW; END $$; '
            'CREATE TRIGGER g39b_hang BEFORE INSERT ON _fridge_df FOR EACH ROW EXECUTE FUNCTION pg_temp.g39b_hang()',
        )
        async with caller_transaction(connection, place):
            facts['before'] = await login.write(1)
            await connection.execute("SET LOCAL statement_timeout = '1s'")
            facts.update(await login.probe())
            facts['next'] = await login.run('SET LOCAL statement_timeout = 0') or await login.write(2)
        facts['kept'] = await login.kept()

    lines = as_login('superuser', body)
    assert facts['before'] is None, facts
    assert facts['volume'] is None, facts
    cut = refused(facts['sent'])
    assert len(cut) == 1 and cut[0]['refused'].startswith('QueryCanceledError'), facts
    assert facts['next'] is None, f"{place}: the caller's next statement failed: {facts}"
    assert facts['kept'] == [1, 2], f"{place}: the caller's writes were not kept: {facts}"
    assert same_transaction(facts['transaction_before'], facts['transaction_after']), facts
    assert any(SKIPPED in line for line in lines), lines


@pytest.mark.parametrize('room', ('room', 'no_room'))
@pytest.mark.parametrize('who', ('superuser', 'L0', 'L1'))
def test_the_gate_in_a_transaction(as_login, monkeypatch, who, room):
    """require_free_space in a caller's transaction: with no room a superuser is refused with the 507 and its
    transaction still runs; L0 and L1 are not refused (the gate is skipped) and their transaction runs."""
    facts: Dict[str, Any] = {}
    if room == 'no_room':
        monkeypatch.setattr(diskspace, 'HEADROOM_BYTES', 1 << 60)  # more than any disk

    async def body(login: Login) -> None:
        async with caller_transaction(login.connection, 'transaction'):
            facts['before'] = await login.write(1)
            facts['transaction_before'] = await login.transaction()
            try:
                await require_free_space(login.connection, 0, 'a test write')
                facts['gate'] = 'passed'
            except HTTPException as error:
                facts['gate'] = f'{error.status_code}: {error.detail}'
            facts['transaction_after'] = await login.transaction()
            facts['next'] = await login.write(2)
        facts['kept'] = await login.kept()

    as_login(who, body)
    if who == 'superuser' and room == 'no_room':
        assert facts['gate'].startswith('507: Not enough free disk on the database volume for a test write'), facts
    else:
        assert facts['gate'] == 'passed', facts
    assert facts['next'] is None, f"{who}: the caller's next statement failed: {facts}"
    assert facts['kept'] == [1, 2], f"{who}: the caller's writes were not kept: {facts}"
    assert same_transaction(facts['transaction_before'], facts['transaction_after']), facts


def test_an_object_without_the_connections_transaction_state_fails_at_the_caller():
    """Something that is not an asyncpg connection (no is_in_transaction) raises at the caller: it is not taken for
    a login that may not measure, so it never answers None ("skipping the gate"). Nothing is sent to it."""

    class NotAConnection:
        async def fetchval(self, query: str, *args: Any) -> Any:
            raise AssertionError(f'nothing may be sent: {query}')

        async def execute(self, query: str, *args: Any) -> Any:
            raise AssertionError(f'nothing may be sent: {query}')

    with pytest.raises(AttributeError):
        asyncio.run(db_volume_bytes(NotAConnection()))
    with pytest.raises(AttributeError):
        asyncio.run(require_free_space(NotAConnection(), 0, 'a test write'))
