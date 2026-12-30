"""g33 spec: an index review survives a drop during its catalog read (contract DRAFT 2, sections 2 and 4).

Written from the contract by a writer who has not seen the build. Each overlap is forced by locks, never by timing:
the dropping transaction is held open on one connection, the review runs through the real queue
(index_advisor.handler, ServerWorker.run_once, the real POLICY) on another, and a third watches pg_locks and
pg_stat_activity until the dropping transaction blocks one of the review's backends (on whichever of its relations the
review reaches first), or until the review has reached the place the case names, and only then does the drop commit.
Each test asserts the wait or the placement it relied on; one whose overlap was not forced fails with "precondition",
which is never a pass.

Every connection these tests open counts no statistics (track_counts off): an index's scan counter moves only where a
test moves it, so two reviews of one catalog report the same thing.

This file: the review's own cases (rules 1 to 3), its pins (rules 6 and 8), rule 2's D6 (two reviews of one catalog
under forced plans of its reads) and rule 5's placed tests. The other file,
test_index_review_survives_drops_spec_actions.py, holds rule 3 through the product's own removal, rule 7 and the churn.
"""

import asyncio
import importlib
import inspect
import json
import os
import pprint
import re
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import AbstractSet, Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import asyncpg
import pytest

from backend.database import PLANNING, Database, init_connection

# --- What these tests lean on ---------------------------------------------------------------------------------------
# Every internal name is resolved through `lean`, so a build that moves one fails with the name and what it is for.
LEANS_ON: Dict[str, str] = {
    'backend.index_advisor.collect': (
        "collect(pool, dataset_id): the review's catalog read as its handler calls it (fixed for writer and builder); "
        'wrapped to keep each snapshot it returns'
    ),
    'backend.index_advisor._index_query': (
        '_index_query(has_last_scan, *, table_of=False): the text of the listing statement, called once for each '
        'read of the catalog (fixed for writer and builder); wrapped to number the reads, to know the listing when it '
        'is sent (a drop placed between the snapshot and the listing) and to inject an error into a read'
    ),
    'backend.index_advisor.handler': (
        "handler(pool): the review job's unit; given a pool that forwards everything to the real one and only observes"
    ),
    'backend.index_advisor.submit': 'submit(pool, dataset_id, user_id): queue a review (the system scope with None)',
    'backend.index_advisor.latest': "latest(connection, dataset_id): the panel's answer (last_failure, active_job)",
    'backend.index_advisor.KIND': "the review job's kind",
    'backend.index_advisor.POLICY': "the review job's policy: retried after 5 s, then 10 s; failed at the third",
    'backend.job_runner.ServerWorker': (
        "ServerWorker(pool, handlers, heartbeat_connect=, policies=, step_budget_seconds=) and run_once(): the queue's "
        'worker'
    ),
    'backend.job_heartbeat.heartbeat_connector': (
        "heartbeat_connector(dsn, server_settings=): the worker's lease connection"
    ),
    'backend.dataset_deletion.sweep_partitions': (
        "sweep_partitions(pool): the product's partition sweep; it takes each partition's connection with "
        'pool.acquire() and runs its DETACH, DROP and commit in one connection.transaction(), each sent with '
        'connection.execute(), where the forcing holds it; whatever it does in transactions before that one is let pass'
    ),
}
# Not names, also leaned on, each checked where it is used and failing with these words:
# - "snapshot['indexes']": collect's rows of the indexes it lists, each with name, table_name, definition, size_bytes,
#   keys, include and predicate (rule 2's "read whole" is checked there);
# - "the listing is sent": the text _index_query returns is sent, whole, through fetch, fetchrow, fetchval, execute or
#   prepare of a connection the review's handler took from its pool;
# - "the jobs table": state, attempt, failures, error, result, message, available_at, updated_at, started_at;
# - asyncpg's own: a lent connection is wrapped as an asyncpg.connection._ConnectionProxy, as asyncpg's pool wraps one;
# - a foreign-key reason's text, "<only index for | last index left for> foreign key <name> (" (rule 8 pins it whole);
# - the review's catalog reads run on connections its handler takes from the pool it is given (D6's plans are set
#   there).


def lean(dotted: str) -> Any:
    module, _, name = dotted.rpartition('.')
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError):
        pytest.fail(f'internal moved: {dotted} ({LEANS_ON.get(dotted, "named in the header")})')


def advisor(name: str) -> Any:
    return lean(f'backend.index_advisor.{name}')


requires_database = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL test database',
)
ADMIN: Dict[str, Any] = {'id': 1, 'role': 'admin', 'username': 'admin'}
SCHEMA_SQL = Path(__file__).resolve().parents[1] / 'db' / 'schema.sql'
SECTIONS = ('possibly_unused', 'too_new', 'building', 'needed')
TIMES = {'reviewed_at', 'stats_since', 'history_since', 'observed_since', 'last_scan', 'removed_at', 'telemetry_since'}
WAIT_LIMIT_SECONDS = 60
SWEPT = 5  # the deleted dataset whose partition the sweep drops
FIELD_INDEX = "CREATE INDEX idx_samples_meta_1_score ON samples (((metadata ->> 'score')::float8)) WHERE dataset_id = 1"
SAMPLES_INDEX = 'CREATE INDEX g33_samples_extra ON samples (filepath, dataset_id)'

# The test's own helpers, made in its schema: a marked read reports itself (NOTICE) and may raise an injected error;
# a drop that commits from inside its own backend the moment another backend waits for its lock (for a reader whose
# lock timeout is 100 ms, which no round trip should be trusted with).
HELPERS_SQL = """
CREATE FUNCTION g33_spec_read(read_no int, code text, message text) RETURNS boolean
LANGUAGE plpgsql VOLATILE AS $g33$
DECLARE
    vxid text;
BEGIN
    SELECT l.virtualxid INTO vxid FROM pg_locks l
    WHERE l.locktype = 'virtualxid' AND l.pid = pg_backend_pid() AND l.granted LIMIT 1;
    RAISE NOTICE 'g33-read %', json_build_object(
        'read', read_no, 'vxid', vxid, 'pid', pg_backend_pid(), 'snapshot', pg_current_snapshot()::text,
        'transaction_started', transaction_timestamp(), 'raises', code);
    IF code IS NOT NULL THEN
        RAISE EXCEPTION USING ERRCODE = code, MESSAGE = message;
    END IF;
    RETURN TRUE;
END
$g33$;

CREATE TABLE g33_spec_waits (statement text, waiter int, mode text);

CREATE PROCEDURE g33_spec_drop_when_waited(statement text, targets oid[], seconds float8)
LANGUAGE plpgsql AS $g33$
DECLARE
    stop timestamptz := clock_timestamp() + seconds * interval '1 second';
    waiter int;
    waiter_mode text;
BEGIN
    EXECUTE statement;
    LOOP
        SELECT l.pid, l.mode INTO waiter, waiter_mode FROM pg_locks l
        WHERE l.locktype = 'relation' AND l.relation = ANY(targets) AND NOT l.granted AND l.pid <> pg_backend_pid()
        LIMIT 1;
        EXIT WHEN waiter IS NOT NULL OR clock_timestamp() > stop;
    END LOOP;
    IF waiter IS NULL THEN
        ROLLBACK;
    ELSE
        COMMIT;
    END IF;
    INSERT INTO g33_spec_waits (statement, waiter, mode) VALUES (statement, waiter, waiter_mode);
END
$g33$;
"""


def report(case: str, **facts: Any) -> None:
    """One line per forced case in the log: what was forced and what the job did."""
    print('G33 ' + json.dumps({'case': case, **facts}, default=str, sort_keys=True))


# --- The database ---------------------------------------------------------------------------------------------------


def _literal(value: Optional[str]) -> str:
    return 'NULL::text' if value is None else "'" + value.replace("'", "''") + "'"


class Reads:
    """index_advisor._index_query, wrapped. Each text it returns for a catalog read (table_of false) is kept and
    numbered; when asked it is marked (the read reports itself in a NOTICE) or made to raise an injected error."""

    def __init__(self, real: Callable[..., str], namespace: str):
        self.real = real
        self.namespace = namespace
        self.texts: List[str] = []
        self.mark = False
        self.inject: Dict[int, Tuple[str, str]] = {}

    def __call__(self, has_last_scan: Any, *args: Any, **kwargs: Any) -> str:
        text = self.real(has_last_scan, *args, **kwargs)
        if kwargs.get('table_of'):
            return text
        number = len(self.texts) + 1
        if self.mark or self.inject:
            code, message = self.inject.get(number, (None, None))
            text = (
                f'SELECT * FROM ({text}) AS g33_listing WHERE (SELECT "{self.namespace}".g33_spec_read({number}, '
                f'{_literal(code)}, {_literal(message)}))'
            )
        self.texts.append(text)
        return text


@dataclass
class Spec:
    db: Database
    dsn: str
    namespace: str
    reads: Reads
    snapshots: List[Any] = field(default_factory=list)
    side: List[Any] = field(default_factory=list)
    tasks: List[Any] = field(default_factory=list)
    pools: List[Any] = field(default_factory=list)
    roles: List[str] = field(default_factory=list)

    @property
    def settings(self) -> Dict[str, str]:
        return {'search_path': f'{self.namespace},public', 'track_counts': 'off', **PLANNING}

    async def connect(self, **settings: str) -> Any:
        """A connection of the test's own (a dropper, a watcher, a holder), closed when the test ends."""
        connection = await asyncpg.connect(self.dsn, server_settings={**self.settings, **settings})
        await init_connection(connection)
        self.side.append(connection)
        return connection

    def task(self, coroutine: Any) -> Any:
        task = asyncio.ensure_future(coroutine)
        self.tasks.append(task)
        return task


@pytest.fixture
def spec_database(monkeypatch):
    """A schema of its own, from schema.sql, with datasets 1 and 2 (as the registry fixture makes them), the helpers
    above, and the review's catalog read wrapped (Reads; collect keeps its snapshots)."""

    def run(scenario):
        async def execute():
            dsn = os.environ['FRIDGE_TEST_POSTGRES_DSN']
            admin = await asyncpg.connect(dsn)
            namespace = 'g33_spec_' + uuid.uuid4().hex
            database = Database()
            spec = Spec(database, dsn, namespace, Reads(advisor('_index_query'), namespace))
            try:
                await admin.execute('CREATE EXTENSION IF NOT EXISTS postgis; CREATE EXTENSION IF NOT EXISTS vector')
                await admin.execute(f'CREATE SCHEMA {namespace}')
                database.pool = await asyncpg.create_pool(
                    dsn,
                    min_size=1,
                    max_size=12,
                    init=init_connection,
                    server_settings={**spec.settings, 'statement_timeout': '30000'},
                )
                await database.execute(SCHEMA_SQL.read_text())
                await database.execute(
                    'INSERT INTO datasets (id, name, is_global, everyone_level) '
                    "VALUES (1, 'training', TRUE, 3), (2, 'other', TRUE, 3)",
                )
                await database.execute(HELPERS_SQL)
                module = importlib.import_module('backend.index_advisor')
                monkeypatch.setattr(module, '_index_query', spec.reads)
                collect = advisor('collect')

                async def keeping(*args, **kwargs):
                    snapshot = await collect(*args, **kwargs)
                    spec.snapshots.append(snapshot)
                    return snapshot

                monkeypatch.setattr(module, 'collect', keeping)
                monkeypatch.setattr(importlib.import_module('backend.routers.index_advisor'), 'db', database)
                await scenario(spec)
            finally:
                for task in spec.tasks:
                    task.cancel()
                if spec.tasks:
                    await asyncio.gather(*spec.tasks, return_exceptions=True)
                for connection in spec.side:
                    connection.terminate()
                for pool in spec.pools:
                    try:
                        await asyncio.wait_for(pool.close(), 30)
                    except (asyncio.TimeoutError, TimeoutError):
                        pool.terminate()
                if database.pool is not None:
                    try:
                        await asyncio.wait_for(database.pool.close(), 30)
                    except (asyncio.TimeoutError, TimeoutError):
                        database.pool.terminate()
                await admin.execute(f'DROP SCHEMA IF EXISTS {namespace} CASCADE')
                for role in spec.roles:
                    await admin.execute(f'DROP OWNED BY {role}')
                    await admin.execute(f'DROP ROLE {role}')
                await admin.close()

        asyncio.run(execute())

    return run


# --- Observing what the review does ---------------------------------------------------------------------------------


class Observed:
    """A pool that forwards everything to the real one and only observes. It notes the backends its borrowers take
    (`pids`), counts the catalog reads' listing statements as they are sent (`listings`), keeps the NOTICEs of marked
    reads (`notices`), and runs the test's `before` and `after` hooks around a listing, or raises `fault(number)`
    instead of sending one; `every` runs before each statement a borrower sends. A hook never fails the review: what
    goes wrong in one is kept in `hook_errors`."""

    def __init__(
        self,
        pool: Any,
        reads: Reads,
        *,
        before: Any = None,
        after: Any = None,
        fault: Any = None,
        every: Any = None,
    ):
        self.pool = pool
        self.reads = reads
        self.before = before
        self.after = after
        self.fault = fault
        self.every = every
        self.pids: List[int] = []
        self.listings = 0
        self.notices: List[Dict[str, Any]] = []
        self.hook_errors: List[BaseException] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self.pool, name)

    def acquire(self, **options: Any) -> Any:
        return _Lent(self, self.pool.acquire(**options))

    async def release(self, connection: Any, **options: Any) -> Any:
        if isinstance(connection, _Watched):
            connection = connection.unwatch()
        return await self.pool.release(connection, **options)

    async def fetch(self, query: str, *args: Any, **options: Any) -> Any:
        async with self.acquire() as connection:
            return await connection.fetch(query, *args, **options)

    async def fetchrow(self, query: str, *args: Any, **options: Any) -> Any:
        async with self.acquire() as connection:
            return await connection.fetchrow(query, *args, **options)

    async def fetchval(self, query: str, *args: Any, **options: Any) -> Any:
        async with self.acquire() as connection:
            return await connection.fetchval(query, *args, **options)

    async def execute(self, query: str, *args: Any, **options: Any) -> Any:
        async with self.acquire() as connection:
            return await connection.execute(query, *args, **options)

    def watch(self, connection: Any) -> '_Watched':
        pid = connection.get_server_pid()
        if pid not in self.pids:
            self.pids.append(pid)
        return _Watched(self, connection)

    def notice(self, connection: Any, message: Any) -> None:
        text = getattr(message, 'message', '') or ''
        if text.startswith('g33-read '):
            self.notices.append(json.loads(text[len('g33-read ') :]))

    def is_listing(self, query: Any) -> bool:
        return isinstance(query, str) and any(text in query for text in self.reads.texts)

    async def hook(self, hook: Any, connection: Any, number: int) -> None:
        if hook is None:
            return
        try:
            await hook(connection, number)
        except Exception as error:
            self.hook_errors.append(error)

    def reads_seen(self) -> List[Dict[str, Any]]:
        """Each marked read once, in order (a read's NOTICE comes once, or once for each row it was evaluated on)."""
        seen: Dict[int, Dict[str, Any]] = {}
        for notice in self.notices:
            seen.setdefault(notice['read'], notice)
        return [seen[number] for number in sorted(seen)]


class _Watched(asyncpg.connection._ConnectionProxy):
    """A connection the observed pool lent: everything is forwarded; a listing statement goes through the hooks. It is
    an asyncpg connection proxy (the base asyncpg gives its own pool's proxies), so the product's
    isinstance(…, asyncpg.Connection) holds for it as for any connection a pool lends."""

    def __init__(self, owner: Observed, connection: Any):
        self._owner = owner
        self._connection = connection
        connection.add_log_listener(owner.notice)

    def unwatch(self) -> Any:
        with suppress(Exception):
            self._connection.remove_log_listener(self._owner.notice)
        return self._connection

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    async def _send(self, method: str, query: Any, *args: Any, **options: Any) -> Any:
        owner = self._owner
        await owner.hook(owner.every, self._connection, 0)
        if not owner.is_listing(query):
            return await getattr(self._connection, method)(query, *args, **options)
        owner.listings += 1
        number = owner.listings
        await owner.hook(owner.before, self._connection, number)
        fault = owner.fault(number) if owner.fault is not None else None
        if fault is not None:
            raise fault
        result = await getattr(self._connection, method)(query, *args, **options)
        await owner.hook(owner.after, self._connection, number)
        return result

    async def fetch(self, query: Any, *args: Any, **options: Any) -> Any:
        return await self._send('fetch', query, *args, **options)

    async def fetchrow(self, query: Any, *args: Any, **options: Any) -> Any:
        return await self._send('fetchrow', query, *args, **options)

    async def fetchval(self, query: Any, *args: Any, **options: Any) -> Any:
        return await self._send('fetchval', query, *args, **options)

    async def execute(self, query: Any, *args: Any, **options: Any) -> Any:
        return await self._send('execute', query, *args, **options)

    async def prepare(self, query: Any, *args: Any, **options: Any) -> Any:
        return await self._send('prepare', query, *args, **options)


class _Lent:
    """pool.acquire()'s answer, as a context manager or awaited, lending a watched connection."""

    def __init__(self, owner: Any, context: Any):
        self._owner = owner
        self._context = context
        self._lent: Any = None

    async def __aenter__(self) -> Any:
        self._lent = self._owner.watch(await self._context.__aenter__())
        return self._lent

    async def __aexit__(self, *exc: Any) -> Any:
        if self._lent is not None:
            self._lent.unwatch()
        return await self._context.__aexit__(*exc)

    def __await__(self) -> Any:
        return self._lend().__await__()

    async def _lend(self) -> Any:
        return self._owner.watch(await self._context)


# The first statement of the transaction that detaches and drops: the DETACH, or a lock on the tables it needs. A lock
# on the partition alone (embeddings_d5) is not one.
DETACHES = re.compile(r'\bDETACH\b|\bLOCK\b.*\b(embeddings|samples)\b', re.IGNORECASE | re.DOTALL)


class SweepHold:
    """A pool for dataset_deletion.sweep_partitions that forwards everything and holds the transaction in which the
    sweep detaches and drops a partition, known by what it sends and not by its place among the sweep's transactions.
    `at='detach'`: just before the first statement that asks for the tables of the DETACH, the transaction takes the
    partition's lock and waits there; the sweep's own locks, DETACH, DROP and commit follow once `go` is set.
    `at='commit'`: it waits just before the commit that follows its DROP TABLE."""

    def __init__(self, pool: Any, *, at: str, partition: str):
        self.pool = pool
        self.at = at
        self.partition = partition
        self.dropped = False
        self.reached = asyncio.Event()
        self.go = asyncio.Event()
        self.pid: Optional[int] = None

    async def pause(self, connection: Any) -> None:
        self.pid = connection.get_server_pid()
        self.reached.set()
        await self.go.wait()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.pool, name)

    def acquire(self, **options: Any) -> Any:
        return _Lent(self, self.pool.acquire(**options))

    async def release(self, connection: Any, **options: Any) -> Any:
        if isinstance(connection, _SweepConnection):
            connection = connection.unwatch()
        return await self.pool.release(connection, **options)

    def watch(self, connection: Any) -> '_SweepConnection':
        return _SweepConnection(self, connection)


class _SweepConnection:
    def __init__(self, hold: SweepHold, connection: Any):
        self._hold = hold
        self._connection = connection

    def unwatch(self) -> Any:
        return self._connection

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    async def execute(self, query: str, *args: Any, **options: Any) -> Any:
        if self._hold.at == 'detach' and not self._hold.reached.is_set() and DETACHES.search(query):
            await self._connection.execute(f'LOCK TABLE "{self._hold.partition}" IN ACCESS EXCLUSIVE MODE')
            await self._hold.pause(self._connection)
        status = await self._connection.execute(query, *args, **options)
        if 'DROP TABLE' in query.upper() and self._hold.partition in query:
            self._hold.dropped = True
        return status

    def transaction(self, **options: Any) -> '_HeldTransaction':
        return _HeldTransaction(self._hold, self._connection, self._connection.transaction(**options))


class _HeldTransaction:
    def __init__(self, hold: SweepHold, connection: Any, transaction: Any):
        self._hold = hold
        self._connection = connection
        self._transaction = transaction

    def __getattr__(self, name: str) -> Any:
        return getattr(self._transaction, name)

    async def start(self) -> None:
        await self._transaction.start()

    async def commit(self) -> None:
        if self._hold.at == 'commit' and self._hold.dropped:
            await self._hold.pause(self._connection)
        await self._transaction.commit()

    async def rollback(self) -> None:
        await self._transaction.rollback()

    async def __aenter__(self) -> '_HeldTransaction':
        await self.start()
        return self

    async def __aexit__(self, kind: Any, error: Any, trace: Any) -> None:
        if kind is None:
            await self.commit()
        else:
            await self.rollback()


# --- Running reviews through the queue ------------------------------------------------------------------------------


@dataclass
class Running:
    job_id: Any
    observed: Observed
    task: Any


def make_worker(spec: Spec, handlers: Dict[str, Any], policies: Dict[str, Any], **options: Any) -> Any:
    connector = lean('backend.job_heartbeat.heartbeat_connector')
    return lean('backend.job_runner.ServerWorker')(
        spec.db.pool,
        handlers,
        heartbeat_connect=connector(spec.dsn, server_settings=spec.settings),
        policies=policies,
        **options,
    )


async def start_review(spec: Spec, dataset_id: Optional[int], **observing: Any) -> Running:
    """Queue a review of the scope (or join the one queued) and start one slice of the queue's worker on it."""
    observed = Observed(spec.db.pool, spec.reads, **observing)
    kind = advisor('KIND')
    worker = make_worker(spec, {kind: advisor('handler')(observed)}, {kind: advisor('POLICY')})
    job, _ = await advisor('submit')(spec.db.pool, dataset_id, ADMIN['id'])
    return Running(job['id'], observed, spec.task(worker.run_once()))


async def job_row(spec: Spec, job_id: Any) -> Dict[str, Any]:
    row = await spec.db.fetchrow('SELECT * FROM jobs WHERE id = $1', job_id)
    assert row is not None, f'the jobs table has no row for job {job_id}'
    return dict(row)


async def quiet_review(spec: Spec, dataset_id: Optional[int]) -> Dict[str, Any]:
    running = await start_review(spec, dataset_id)
    await running.task
    job = await job_row(spec, running.job_id)
    if job['state'] != 'succeeded':
        pytest.fail(f'precondition: a quiet review of the catalog did not succeed: {job["state"]} {job["error"]}')
    return job


async def panel(spec: Spec, dataset_id: Optional[int]) -> Dict[str, Any]:
    async with spec.db.pool.acquire() as connection:
        return await advisor('latest')(connection, dataset_id)


def ended(task: Any) -> str:
    if not task.done():
        return 'still running'
    if task.cancelled():
        return 'cancelled'
    error = task.exception()
    return 'returned' if error is None else f'raised {type(error).__name__}: {error}'


async def until(watcher: Any, query: str, *args: Any, task: Any = None, what: str) -> Dict[str, Any]:
    """The first row `query` returns, polled on the watcher's own connection (database state, no sleeping). Fails
    "precondition" when `task` ends first, or when nothing comes within WAIT_LIMIT_SECONDS."""
    deadline = time.monotonic() + WAIT_LIMIT_SECONDS
    while True:
        row = await watcher.fetchrow(query, *args)
        if row is not None:
            return dict(row)
        if task is not None and task.done():
            pytest.fail(f'precondition: {what}: it never happened, and the task ended ({ended(task)})')
        if time.monotonic() > deadline:
            pytest.fail(f'precondition: {what}: not within {WAIT_LIMIT_SECONDS} s')


async def waits_on(watcher: Any, pids: Callable[[], Iterable[int]], holder: Optional[int], task: Any, what: str):
    """The first lock wait of one of the reader's backends `pids()` that the backend `holder` blocks: pid, relation,
    mode. Whichever of the holder's relations the reader reaches first (the dropped table or one of its indexes, a
    table the sweep's DETACH and DROP locked, the swept partition itself): which one comes first follows the plan of
    the reader's statement and the catalog's physical order, which a test does not choose. Fails "precondition" when
    the reader ends first, naming every wait the holder blocked meanwhile, or after WAIT_LIMIT_SECONDS."""
    if holder is None:
        pytest.fail(f'precondition: {what}: no holder to wait on')
    deadline = time.monotonic() + WAIT_LIMIT_SECONDS
    blocked: Dict[Tuple[int, str, str], Dict[str, Any]] = {}
    while True:
        mine = set(pids())
        rows = await watcher.fetch(
            """SELECT l.pid, l.locktype, l.relation::bigint AS relation, l.relation::regclass::text AS name, l.mode
               FROM pg_locks l WHERE NOT l.granted AND $1 = ANY(pg_blocking_pids(l.pid))""",
            holder,
        )
        for row in rows:
            if row['pid'] in mine and row['locktype'] == 'relation':
                return {key: row[key] for key in ('pid', 'relation', 'name', 'mode')}
            blocked.setdefault((row['pid'], row['locktype'], str(row['name'])), dict(row))
        if task.done():
            pytest.fail(
                f'precondition: {what}: it ended without waiting ({ended(task)}); its backends {sorted(mine)}; the '
                f'waits the holder {holder} blocked meanwhile: {list(blocked.values())}',
            )
        if time.monotonic() > deadline:
            pytest.fail(f'precondition: {what}: no such wait within {WAIT_LIMIT_SECONDS} s')


# The errors a read waiting on a held drop ends with when its own limit runs out first (its lock timeout, a statement
# timeout, a client timeout): the drop committed too late for the overlap, which was then not forced.
TIMED_OUT = ('LockNotAvailableError', 'QueryCanceledError', 'TimeoutError')


def not_timed_out(error: Any, what: str) -> None:
    """A held overlap is forced only if the reader still waits when the drop commits: a reader that ended at its own
    timeout fails "precondition", never a rule."""
    if isinstance(error, dict):
        kind = error.get('type')
    elif isinstance(error, BaseException):
        kind = type(error).__name__
    else:
        kind = error  # the error's type name, or None
    if kind in TIMED_OUT:
        pytest.fail(f'precondition: {what}: the read ended at its own timeout before the drop committed: {error}')


async def snapshot_held(watcher: Any, pid: int) -> Dict[str, Any]:
    """The review's backend between two statements of its transaction, holding a snapshot: where a drop is placed
    "between the review's snapshot and its listing". Raises (for the hook to keep) otherwise."""
    row = await watcher.fetchrow(
        'SELECT state, backend_xmin::text AS xmin FROM pg_stat_activity WHERE pid = $1',
        pid,
    )
    if row is None or row['state'] != 'idle in transaction' or row['xmin'] is None:
        raise AssertionError(
            "precondition: the review's transaction holds no snapshot when its listing is about to be sent: "
            f'{dict(row) if row is not None else "no such backend"}',
        )
    return {'review_pid': pid, 'review_state': row['state'], 'review_xmin': row['xmin']}


def placed_or_fail(observed: Observed, placed: Dict[str, Any], what: str) -> None:
    if observed.hook_errors:
        error = observed.hook_errors[0]
        text = str(error)
        pytest.fail(
            text if text.startswith('precondition') else f'precondition: {what}: {type(error).__name__}: {text}',
        )
    if observed.listings == 0:
        pytest.fail(
            "precondition: the listing (the text index_advisor._index_query returns) was never sent through a "
            "connection of the review's pool",
        )
    if not placed.get('done'):
        pytest.fail(f'precondition: {what}: not done before the listing was sent')


# --- What a review lists --------------------------------------------------------------------------------------------


def listed(review: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    for section in SECTIONS:
        entries += (review or {}).get(section) or []
    for pair in (review or {}).get('overlapping') or []:
        entries += [pair['redundant'], pair['kept']]
    return entries


def normalized(value: Any, namespace: str) -> Any:
    """A review with its times shown only as there or not, and the test's schema name as {schema}."""
    if isinstance(value, dict):
        return {
            key: (None if item is None else '<time>') if key in TIMES else normalized(item, namespace)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [normalized(item, namespace) for item in value]
    if isinstance(value, str):
        return value.replace(namespace, '{schema}')
    return value


def comparable(review: Dict[str, Any], namespace: str, without: AbstractSet[str] = frozenset()) -> Dict[str, Any]:
    """What two reviews of one catalog report alike: everything but sizes (a size is read from the present, and the
    queue's own tables grow between two reviews) and the indexes named in `without`."""

    def entry(item):
        return {key: value for key, value in item.items() if key != 'size_bytes'}

    normal = normalized(review, namespace)
    for section in SECTIONS:
        if section in normal:
            normal[section] = [entry(item) for item in normal[section] if item['name'] not in without]
    if 'overlapping' in normal:
        normal['overlapping'] = sorted(
            (
                {**pair, 'redundant': entry(pair['redundant']), 'kept': entry(pair['kept'])}
                for pair in normal['overlapping']
                if pair['redundant']['name'] not in without and pair['kept']['name'] not in without
            ),
            key=lambda pair: (pair['redundant']['name'], pair['kept']['name']),
        )
    return normal


def differences(expected: Any, actual: Any, path: str = '') -> List[str]:
    if isinstance(expected, dict) and isinstance(actual, dict):
        found = []
        for key in sorted(set(expected) | set(actual), key=str):
            if key not in actual:
                found.append(f'{path}.{key}: missing')
            elif key not in expected:
                found.append(f'{path}.{key}: not expected ({actual[key]!r})')
            else:
                found += differences(expected[key], actual[key], f'{path}.{key}')
        return found
    if isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            names = [item.get('name') if isinstance(item, dict) else item for item in actual]
            wanted = [item.get('name') if isinstance(item, dict) else item for item in expected]
            return [f'{path}: {len(actual)} items, expected {len(expected)} ({names} against {wanted})']
        found = []
        for index, (left, right) in enumerate(zip(expected, actual)):
            found += differences(left, right, f'{path}[{index}]')
        return found
    return [] if expected == actual else [f'{path}: {actual!r}, expected {expected!r}']


def whole_problems(snapshot: Any) -> List[str]:
    """Rule 2 on collect's snapshot: every listed index was read whole (its definition, its size, the text of every
    key and included column, and its predicate when it is partial)."""
    try:
        rows = snapshot['indexes']
    except (KeyError, TypeError):
        pytest.fail("internal moved: snapshot['indexes'] (collect's rows of the indexes it lists)")
    problems = []
    for row in rows:
        missing = []
        definition = row.get('definition')
        if not isinstance(definition, str):
            missing.append('definition')
        if not isinstance(row.get('size_bytes'), int):
            missing.append('size')
        keys, include = row.get('keys'), row.get('include')
        if not isinstance(keys, list) or not keys or not all(isinstance(key, str) for key in keys):
            missing.append('keys')
        if not isinstance(include, list) or not all(isinstance(column, str) for column in include):
            missing.append('include')
        if isinstance(definition, str) and (' WHERE ' in definition) != isinstance(row.get('predicate'), str):
            missing.append('predicate')
        if missing:
            problems.append(f"{row.get('name')} on {row.get('table_name')}: {', '.join(missing)} not read")
    return problems


@dataclass
class Gone:
    tables: Dict[str, int]
    indexes: Dict[str, int]


async def gone_of(spec: Spec, *, tables: Sequence[str] = (), indexes: Sequence[str] = ()) -> Gone:
    """The tables and indexes a case drops (every index of a dropped table among them), with their OIDs."""
    table_rows = await spec.db.fetch(
        """SELECT relname, oid::bigint AS oid FROM pg_class
           WHERE relname = ANY($1::text[]) AND relnamespace = current_schema()::regnamespace""",
        list(tables),
    )
    found = {row['relname']: row['oid'] for row in table_rows}
    index_rows = await spec.db.fetch(
        """SELECT c.relname, c.oid::bigint AS oid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
           WHERE c.relnamespace = current_schema()::regnamespace
             AND (c.relname = ANY($1::text[]) OR i.indrelid = ANY($2::oid[]))""",
        list(indexes),
        list(found.values()),
    )
    gone = Gone(found, {row['relname']: row['oid'] for row in index_rows})
    assert set(gone.tables) == set(tables) and set(indexes) <= set(gone.indexes), f'setup: {gone}'
    return gone


async def assert_survived(
    spec: Spec,
    running: Running,
    dataset_id: Optional[int],
    gone: Gone,
    first_snapshot: int,
    case: str,
    *,
    without: AbstractSet[str] = frozenset(),
) -> Dict[str, Any]:
    """Rules 1 to 3 for a review that overlapped a drop: it succeeded at its first try; it lists no index of what was
    dropped, and every other index as a quiet review of the same catalog lists it; every index it listed was read
    whole; it kept no observation of a dropped index and closed no removal; the panel shows no failure."""
    job = await job_row(spec, running.job_id)
    reads = running.observed.reads_seen()
    report(
        case,
        state=job['state'],
        attempt=job['attempt'],
        failures=job['failures'],
        error=job['error'],
        listings_sent=running.observed.listings,
        reads=len(reads) or None,
    )
    not_timed_out(job['error'], case)
    assert job['state'] == 'succeeded' and job['attempt'] == 1 and job['failures'] == 0, (
        f"rule 1: the review must succeed at its first try; it ended {job['state']} at attempt {job['attempt']} with "
        f"failures {job['failures']}: {job['error']}"
    )
    review = job['result']
    shown = [
        (item['name'], item['table'])
        for item in listed(review)
        if item['name'] in gone.indexes or item['table'] in gone.tables
    ]
    assert not shown, f'rule 2: the review lists indexes of what was dropped: {shown}'
    snapshots = spec.snapshots[first_snapshot:]
    assert snapshots, "precondition: index_advisor.collect was not called by the review's handler"
    problems = [problem for snapshot in snapshots for problem in whole_problems(snapshot)]
    assert not problems, f'rule 2: indexes not read whole were listed: {problems}'
    kept = await spec.db.fetch(
        'SELECT index_oid::bigint AS oid, index_name FROM index_observations WHERE index_oid = ANY($1::oid[])',
        list(gone.indexes.values()),
    )
    assert not kept, f'rule 3: the review kept observations of dropped indexes: {[dict(row) for row in kept]}'
    closed = await spec.db.fetch('SELECT index_name, closed_note FROM removed_indexes WHERE closed_at IS NOT NULL')
    assert not closed, f'rule 3: the review closed removal records: {[dict(row) for row in closed]}'
    state = await panel(spec, dataset_id)
    assert state['last_failure'] is None and state['active_job'] is None, f'rule 1: the panel shows {state}'
    quiet = await quiet_review(spec, dataset_id)
    found = differences(
        comparable(quiet['result'], spec.namespace, without),
        comparable(review, spec.namespace, without),
    )
    assert not found, f'rule 1: the review differs from a quiet review of the same catalog: {found[:12]}'
    return review


async def assert_skipped(spec: Spec, running: Running, case: str) -> None:
    """Rule 8 kept: a review of a deleted dataset is skipped, whatever its catalog read met."""
    job = await job_row(spec, running.job_id)
    report(case, state=job['state'], attempt=job['attempt'], failures=job['failures'], error=job['error'])
    not_timed_out(job['error'], case)
    assert job['state'] == 'succeeded' and job['attempt'] == 1 and job['failures'] == 0, (
        f"rules 1 and 8: the review of the deleted dataset must be skipped at its first try; it ended {job['state']} "
        f"at attempt {job['attempt']} with failures {job['failures']}: {job['error']}"
    )
    assert job['message'] == 'Index review skipped: the dataset was deleted', f'rule 8: {job["message"]!r}'
    assert job['result'] == {'scope': 'dataset', 'dataset_id': SWEPT, 'skipped': 'The dataset was deleted'}
    state = await panel(spec, SWEPT)
    assert state['last_failure'] is None and state['active_job'] is None, f'rule 1: the panel shows {state}'


async def swept_partition(spec: Spec, *, hnsw: bool) -> Gone:
    """A deleted dataset's emptied partition, waiting for the sweep (with a partial HNSW index, or only its primary
    key and unique index), and dataset 1's field index for the dataset scope to list."""
    await spec.db.execute(
        "INSERT INTO datasets (id, name, is_global, everyone_level) VALUES ($1, 'g33-swept', TRUE, 3)",
        SWEPT,
    )
    if hnsw:
        await spec.db.execute(
            f'CREATE INDEX hnsw_emb_d{SWEPT}_clip ON embeddings_d{SWEPT} '
            "USING hnsw ((vector::vector(2)) vector_cosine_ops) WHERE field_name = 'clip'",
        )
    await spec.db.execute('DELETE FROM datasets WHERE id = $1', SWEPT)
    await spec.db.execute(FIELD_INDEX)
    return await gone_of(spec, tables=[f'embeddings_d{SWEPT}'])


async def reached(hold: SweepHold, sweep: Any, what: str) -> None:
    waiting = asyncio.ensure_future(hold.reached.wait())
    done, _ = await asyncio.wait({waiting, sweep}, timeout=WAIT_LIMIT_SECONDS, return_when=asyncio.FIRST_COMPLETED)
    if waiting not in done:
        waiting.cancel()
        pytest.fail(f'precondition: {what}: the sweep never got there ({ended(sweep)})')


SCOPES: Dict[str, Optional[int]] = {'system': None, 'dataset': 1, 'swept dataset': SWEPT}


# --- The internals ---------------------------------------------------------------------------------------------------


def test_the_internals_these_tests_lean_on_are_where_the_header_says():
    for dotted in LEANS_ON:
        lean(dotted)
    listing = inspect.signature(advisor('_index_query'))
    first = next(iter(listing.parameters.values()))
    assert first.name == 'has_last_scan' and first.kind in (first.POSITIONAL_ONLY, first.POSITIONAL_OR_KEYWORD), (
        'internal moved: backend.index_advisor._index_query (its first argument is has_last_scan)'
    )
    table_of = listing.parameters.get('table_of')
    assert table_of is not None and table_of.kind == table_of.KEYWORD_ONLY and table_of.default is False, (
        'internal moved: backend.index_advisor._index_query (table_of is keyword-only, default False)'
    )
    assert list(inspect.signature(advisor('collect')).parameters)[:2] == ['pool', 'dataset_id'], (
        'internal moved: backend.index_advisor.collect (collect(pool, dataset_id))'
    )
    text = advisor('_index_query')(True)
    assert isinstance(text, str) and text.lstrip().upper().startswith(('SELECT', 'WITH')), (
        'internal moved: backend.index_advisor._index_query (it returns the text of the listing statement)'
    )


# --- Rules 1 to 3: the forced cases ---------------------------------------------------------------------------------

DROP_TABLE_INDEXES = {
    'plain-column': 'CREATE INDEX g33_gone_idx ON g33_gone (v)',
    'expression': 'CREATE INDEX g33_gone_idx ON g33_gone ((v * 2))',
    'partial': 'CREATE INDEX g33_gone_idx ON g33_gone (v) WHERE v > 0',
}


@requires_database
@pytest.mark.parametrize('kind', list(DROP_TABLE_INDEXES))
def test_a_review_survives_a_table_dropped_while_its_listing_waits_for_the_table(spec_database, kind):
    """A plain DROP TABLE, held: the review waits on the table inside its index's row, then the drop commits."""

    async def scenario(spec):
        await spec.db.execute('CREATE TABLE g33_gone (v int)')
        await spec.db.execute(DROP_TABLE_INDEXES[kind])
        gone = await gone_of(spec, tables=['g33_gone'])
        dropper, watcher = await spec.connect(), await spec.connect()
        await dropper.execute('BEGIN')
        await dropper.execute('DROP TABLE g33_gone')
        first = len(spec.snapshots)
        running = await start_review(spec, None)
        waited = await waits_on(
            watcher,
            lambda: running.observed.pids,
            dropper.get_server_pid(),
            running.task,
            'the review waits on g33_gone or its index',
        )
        await dropper.execute('COMMIT')
        await running.task
        report(f'drop table, {kind} index: forced', waited=waited)
        await assert_survived(spec, running, None, gone, first, f'drop table, {kind} index')

    spec_database(scenario)


@requires_database
@pytest.mark.parametrize('hnsw', [True, False], ids=['partial HNSW index', 'only its keys'])
@pytest.mark.parametrize('scope', list(SCOPES))
def test_a_review_survives_the_sweep_dropping_a_partition_while_the_listing_is_under_way(spec_database, scope, hnsw):
    """The product's sweep (its real DETACH, DROP and commit) is under way with the listing: the transaction that
    detaches and drops takes the partition's lock first, the review waits on the partition, and then the sweep goes on
    and commits. Where the sweep drops the partition's vector index in a step before, that index has gone when the
    review begins, and the two kinds of partition differ in nothing but that."""

    async def scenario(spec):
        gone = await swept_partition(spec, hnsw=hnsw)
        partition = f'embeddings_d{SWEPT}'
        watcher = await spec.connect()
        hold = SweepHold(spec.db.pool, at='detach', partition=partition)
        sweep = spec.task(lean('backend.dataset_deletion.sweep_partitions')(hold))
        await reached(hold, sweep, 'the sweep holds the partition and is about to detach it')
        first = len(spec.snapshots)
        running = await start_review(spec, SCOPES[scope])
        waited = await waits_on(
            watcher,
            lambda: running.observed.pids,
            hold.pid,
            running.task,
            f'the review waits on {partition}',
        )
        hold.go.set()
        dropped = await sweep
        assert dropped == [partition], f'precondition: the sweep dropped {dropped}, not [{partition!r}]'
        await running.task
        case = f'sweep mid-listing, {"partial HNSW" if hnsw else "keys only"}, {scope} scope'
        report(f'{case}: forced', waited=waited, sweep_pid=hold.pid)
        if scope == 'swept dataset':
            await assert_skipped(spec, running, case)
        else:
            await assert_survived(spec, running, SCOPES[scope], gone, first, case)

    spec_database(scenario)


@requires_database
@pytest.mark.parametrize('scope', ['system', 'dataset'])
def test_a_review_survives_the_sweep_committing_while_the_review_waits_on_its_tables(spec_database, scope):
    """The product's sweep held at the commit of its DETACH and DROP before the review starts: the review waits on a
    table those locked (samples, by the contract), then the sweep commits."""

    async def scenario(spec):
        gone = await swept_partition(spec, hnsw=True)
        partition = f'embeddings_d{SWEPT}'
        watcher = await spec.connect()
        hold = SweepHold(spec.db.pool, at='commit', partition=partition)
        sweep = spec.task(lean('backend.dataset_deletion.sweep_partitions')(hold))
        await reached(hold, sweep, 'the sweep holds its DETACH and DROP at its commit')
        held = await watcher.fetch(
            """SELECT l.relation::bigint AS oid, c.relname FROM pg_locks l JOIN pg_class c ON c.oid = l.relation
               WHERE l.pid = $1 AND l.locktype = 'relation' AND l.granted AND l.mode = 'AccessExclusiveLock'
                 AND c.relkind IN ('r', 'p') AND NOT (c.relname = ANY($2::text[]))""",
            hold.pid,
            list(gone.tables),
        )
        tables = {row['relname']: row['oid'] for row in held}
        assert 'samples' in tables, f'precondition: the held sweep does not hold samples: {sorted(tables)}'
        first = len(spec.snapshots)
        running = await start_review(spec, SCOPES[scope])
        waited = await waits_on(
            watcher,
            lambda: running.observed.pids,
            hold.pid,
            running.task,
            f'the review waits on a relation the sweep holds (it holds {sorted(tables)} and {partition})',
        )
        hold.go.set()
        dropped = await sweep
        assert dropped == [partition], f'precondition: the sweep dropped {dropped}, not [{partition!r}]'
        await running.task
        case = f'sweep held at its commit, {scope} scope'
        report(f'{case}: forced', waited=waited, sweep_holds=sorted(tables))
        await assert_survived(spec, running, SCOPES[scope], gone, first, case)

    spec_database(scenario)


@requires_database
def test_a_review_survives_a_plain_drop_index_of_a_samples_index(spec_database):
    """A plain DROP INDEX of a samples index, held: the review waits on samples, then the drop commits."""

    async def scenario(spec):
        await spec.db.execute(SAMPLES_INDEX)
        gone = await gone_of(spec, indexes=['g33_samples_extra'])
        dropper, watcher = await spec.connect(), await spec.connect()
        await dropper.execute('BEGIN')
        await dropper.execute('DROP INDEX g33_samples_extra')
        first = len(spec.snapshots)
        running = await start_review(spec, None)
        waited = await waits_on(
            watcher,
            lambda: running.observed.pids,
            dropper.get_server_pid(),
            running.task,
            'the review waits on samples or g33_samples_extra',
        )
        await dropper.execute('COMMIT')
        await running.task
        report('drop index of a samples index: forced', waited=waited)
        await assert_survived(spec, running, None, gone, first, 'drop index of a samples index')

    spec_database(scenario)


@requires_database
def test_a_review_survives_a_plain_drop_index_of_a_tables_only_index(spec_database):
    """A plain DROP INDEX of a table's only index, held: the review waits on that table inside that index's own row,
    then the drop commits."""

    async def scenario(spec):
        await spec.db.execute('CREATE TABLE g33_only (v int); CREATE INDEX g33_only_v ON g33_only (v)')
        gone = await gone_of(spec, indexes=['g33_only_v'])
        dropper, watcher = await spec.connect(), await spec.connect()
        await dropper.execute('BEGIN')
        await dropper.execute('DROP INDEX g33_only_v')
        first = len(spec.snapshots)
        running = await start_review(spec, None)
        waited = await waits_on(
            watcher,
            lambda: running.observed.pids,
            dropper.get_server_pid(),
            running.task,
            'the review waits on g33_only (its only index is g33_only_v)',
        )
        await dropper.execute('COMMIT')
        await running.task
        report("drop index of a table's only index: forced", waited=waited)
        await assert_survived(spec, running, None, gone, first, "drop index of a table's only index")

    spec_database(scenario)


@requires_database
def test_a_review_survives_drop_index_concurrently_between_its_snapshot_and_its_listing(spec_database):
    """DROP INDEX CONCURRENTLY runs to its end after the review's transaction took its snapshot and before the
    listing is sent."""

    async def scenario(spec):
        await spec.db.execute(SAMPLES_INDEX)
        gone = await gone_of(spec, indexes=['g33_samples_extra'])
        dropper, watcher = await spec.connect(), await spec.connect()
        placed: Dict[str, Any] = {}

        async def between(connection, number):
            if number != 1:
                return
            placed.update(await snapshot_held(watcher, connection.get_server_pid()))
            await dropper.execute('DROP INDEX CONCURRENTLY g33_samples_extra')
            placed['done'] = await watcher.fetchval("SELECT to_regclass('g33_samples_extra') IS NULL")

        first = len(spec.snapshots)
        running = await start_review(spec, None, before=between)
        await running.task
        placed_or_fail(running.observed, placed, 'DROP INDEX CONCURRENTLY between the snapshot and the listing')
        report('drop index concurrently between snapshot and listing: placed', **placed)
        await assert_survived(spec, running, None, gone, first, 'drop index concurrently between snapshot and listing')

    spec_database(scenario)


INVALID_AND_PAUSED = """
    SELECT a.wait_event FROM pg_stat_activity a JOIN pg_index i ON i.indexrelid = $2
    WHERE a.pid = $1 AND a.wait_event_type = 'Lock' AND a.wait_event = 'virtualxid' AND NOT i.indisvalid"""


@requires_database
def test_a_review_survives_drop_index_concurrently_paused_at_its_snapshot_and_finished_before_its_listing(
    spec_database,
):
    """The review's snapshot is taken while DROP INDEX CONCURRENTLY is paused with the index marked invalid (it waits
    for a reader of samples); the reader ends and the drop finishes before the listing is sent."""

    async def scenario(spec):
        await spec.db.execute(SAMPLES_INDEX)
        gone = await gone_of(spec, indexes=['g33_samples_extra'])
        holder, dic, watcher = await spec.connect(), await spec.connect(), await spec.connect()
        await holder.execute('BEGIN')
        await holder.execute('LOCK TABLE samples IN ACCESS SHARE MODE')
        drop = spec.task(dic.execute('DROP INDEX CONCURRENTLY g33_samples_extra'))
        paused = await until(
            watcher,
            INVALID_AND_PAUSED,
            dic.get_server_pid(),
            gone.indexes['g33_samples_extra'],
            task=drop,
            what='DROP INDEX CONCURRENTLY paused with the index invalid',
        )
        placed: Dict[str, Any] = {'paused': paused}

        async def between(connection, number):
            if number != 1:
                return
            placed.update(await snapshot_held(watcher, connection.get_server_pid()))
            placed['still_paused'] = await watcher.fetchrow(
                INVALID_AND_PAUSED,
                dic.get_server_pid(),
                gone.indexes['g33_samples_extra'],
            )
            if placed['still_paused'] is None:
                raise AssertionError('precondition: the drop was no longer paused when the snapshot had been taken')
            await holder.execute('ROLLBACK')
            await drop
            placed['done'] = await watcher.fetchval("SELECT to_regclass('g33_samples_extra') IS NULL")

        first = len(spec.snapshots)
        running = await start_review(spec, None, before=between)
        await running.task
        placed_or_fail(running.observed, placed, 'the paused DROP INDEX CONCURRENTLY finished before the listing')
        case = 'drop index concurrently paused at the snapshot, finished before the listing'
        report(f'{case}: placed', **{key: value for key, value in placed.items() if key != 'still_paused'})
        await assert_survived(spec, running, None, gone, first, case)

    spec_database(scenario)


# --- Pins: expected to pass on main ---------------------------------------------------------------------------------

BUILD_PHASES = {
    # A writer holds the table: CREATE INDEX CONCURRENTLY waits at its first wait, the index neither ready nor valid.
    'not ready': ('BEGIN', 'LOCK TABLE g33_build IN ROW EXCLUSIVE MODE', False),
    # An older snapshot: it waits for that snapshot after its build, the index ready and not valid.
    'ready, not valid': ('BEGIN ISOLATION LEVEL REPEATABLE READ', 'SELECT 1', True),
}


@requires_database
@pytest.mark.parametrize('phase', list(BUILD_PHASES))
def test_pin_a_review_beside_a_concurrent_index_build(spec_database, phase):
    async def scenario(spec):
        await spec.db.execute('CREATE TABLE g33_build (v int); INSERT INTO g33_build VALUES (1), (2), (3)')
        begin, hold, ready = BUILD_PHASES[phase]
        holder, builder, watcher = await spec.connect(), await spec.connect(), await spec.connect()
        await holder.execute(begin)
        await holder.execute(hold)
        build = spec.task(builder.execute('CREATE INDEX CONCURRENTLY g33_build_v ON g33_build (v)'))
        paused = await until(
            watcher,
            """SELECT i.indisready AS ready, i.indisvalid AS valid FROM pg_stat_activity a
               JOIN pg_class c ON c.relname = 'g33_build_v' AND c.relnamespace = current_schema()::regnamespace
               JOIN pg_index i ON i.indexrelid = c.oid
               WHERE a.pid = $1 AND a.wait_event_type = 'Lock' AND a.wait_event = 'virtualxid'
                 AND i.indisready = $2 AND NOT i.indisvalid""",
            builder.get_server_pid(),
            ready,
            task=build,
            what=f'CREATE INDEX CONCURRENTLY paused, {phase}',
        )
        running = await start_review(spec, None)
        await running.task
        job = await job_row(spec, running.job_id)
        report(f'pin: beside a build, {phase}', paused=paused, state=job['state'], error=job['error'])
        assert job['state'] == 'succeeded' and job['attempt'] == 1 and job['failures'] == 0, job['error']
        building = [item for item in job['result']['building'] if item['name'] == 'g33_build_v']
        assert building and building[0]['valid'] is False, f"rule 8: the build is listed as building: {building}"
        assert (await panel(spec, None))['last_failure'] is None
        await holder.execute('COMMIT')
        await build
        quiet = await quiet_review(spec, None)
        found = differences(
            comparable(quiet['result'], spec.namespace, {'g33_build_v'}),
            comparable(job['result'], spec.namespace, {'g33_build_v'}),
        )
        assert not found, f'rule 8: beside a build the review differs from a quiet one: {found[:12]}'

    spec_database(scenario)


@requires_database
def test_pin_a_drop_held_past_the_lock_timeout_goes_to_the_queue_as_today(spec_database):
    """55P03 after the read's 5 s lock timeout: queued again with failures 1 and 2 (after 5 s, then 10 s), failed at
    the third; each attempt waits one lock timeout (no read again inside the job). The queue's delays are not waited
    out: the job's available_at is moved."""

    async def scenario(spec):
        await spec.db.execute('CREATE TABLE g33_gone (v int); CREATE INDEX g33_gone_idx ON g33_gone (v)')
        dropper, watcher = await spec.connect(), await spec.connect()
        await dropper.execute('BEGIN')
        await dropper.execute('DROP TABLE g33_gone')
        job_id = None
        for attempt in (1, 2, 3):
            started = time.monotonic()
            running = await start_review(spec, None)
            assert job_id in (None, running.job_id), 'the retry must be the same job'
            job_id = running.job_id
            await waits_on(
                watcher,
                lambda: running.observed.pids,
                dropper.get_server_pid(),
                running.task,
                'the review waits on g33_gone or its index',
            )
            await running.task
            seconds = time.monotonic() - started
            job = await job_row(spec, job_id)
            delay = (job['available_at'] - job['updated_at']).total_seconds()
            report('pin: lock timeout', attempt=attempt, seconds=round(seconds, 2), state=job['state'], delay=delay)
            assert job['error']['type'] == 'LockNotAvailableError', job['error']
            assert 'lock timeout' in job['error']['message'], job['error']
            assert seconds >= 4.9, f'rule 8: one 5 s lock timeout per attempt; {seconds:.1f} s'
            listings = running.observed.listings  # counted, not timed: a second read would wait a second timeout
            assert listings == 1, f'rule 8: no read again inside the job; {listings} listings were sent'
            assert job['failures'] == attempt and job['attempt'] == attempt, (job['failures'], job['attempt'])
            state = await panel(spec, None)
            if attempt < 3:
                assert job['state'] == 'queued', job['state']
                assert abs(delay - 5 * 2 ** (attempt - 1)) < 0.5, f"rule 8: the queue's delay is {delay} s"
                assert state['active_job'] is not None and state['active_job']['state'] == 'queued', state
                await spec.db.execute('UPDATE jobs SET available_at = clock_timestamp() WHERE id = $1', job_id)
            else:
                assert job['state'] == 'failed', job['state']
                assert state['active_job'] is None and state['last_failure'] is not None, state
                assert state['last_failure']['message'] == 'canceling statement due to lock timeout', state
        await dropper.execute('ROLLBACK')

    spec_database(scenario)


@requires_database
def test_pin_rule6_and_rule8_a_review_reads_with_todays_timeouts_and_holds_no_table_lock_after_its_listing(
    spec_database,
):
    """No lock is added: once its listing has returned, the review's open transaction holds no lock on any table of
    the schema, and a DROP TABLE of a table it listed does not wait for it. Its read keeps the 5 s lock timeout and
    the 60 s statement timeout, in one repeatable-read, read-only transaction."""

    async def scenario(spec):
        await spec.db.execute('CREATE TABLE g33_bystander (v int); CREATE INDEX g33_bystander_v ON g33_bystander (v)')
        watcher, dropper = await spec.connect(), await spec.connect()
        seen: Dict[str, Any] = {}

        async def before(connection, number):
            if number == 1:
                seen['settings'] = dict(
                    await connection.fetchrow(
                        """SELECT current_setting('lock_timeout') AS lock_timeout,
                                  current_setting('statement_timeout') AS statement_timeout,
                                  current_setting('transaction_isolation') AS isolation,
                                  current_setting('transaction_read_only') AS read_only""",
                    ),
                )

        async def after(connection, number):
            if number != 1:
                return
            pid = connection.get_server_pid()
            locks = await watcher.fetch(
                """SELECT c.relname, l.mode FROM pg_locks l JOIN pg_class c ON c.oid = l.relation
                   WHERE l.pid = $1 AND l.locktype = 'relation' AND c.relkind IN ('r', 'p')
                     AND c.relnamespace = current_schema()::regnamespace""",
                pid,
            )
            seen['locks'] = [dict(row) for row in locks]
            await dropper.execute("SET lock_timeout = '2s'")
            await dropper.execute('DROP TABLE g33_bystander')
            seen['in_transaction'] = (
                await watcher.fetchval('SELECT state FROM pg_stat_activity WHERE pid = $1', pid)
            ) == 'idle in transaction'
            seen['done'] = True

        running = await start_review(spec, None, before=before, after=after)
        await running.task
        assert not running.observed.hook_errors, f'rule 6: {running.observed.hook_errors}'
        placed_or_fail(running.observed, seen, 'the drop beside the open review')
        report('pin: rule 6 and rule 8 timeouts', **seen)
        assert seen['in_transaction'], "precondition: the review's transaction had ended after its listing"
        assert seen['locks'] == [], f"rule 6: the review holds table locks after its listing: {seen['locks']}"
        assert seen['settings'] == {
            'lock_timeout': '5s',
            'statement_timeout': '1min',
            'isolation': 'repeatable read',
            'read_only': 'on',
        }, f"rule 8: {seen['settings']}"
        job = await job_row(spec, running.job_id)
        assert job['state'] == 'succeeded', job['error']

    spec_database(scenario)


# A fixed catalog, one of each kind of index the listing reads: plain, two keys, expression, partial, INCLUDE, sort
# options, unique, a foreign key's only index, a primary key, a field index of dataset 1 and a partial HNSW index.
FIXED_CATALOG = f"""
CREATE TABLE g33_fixed (k int, v int, w text, x int);
INSERT INTO g33_fixed VALUES (1, 10, 'a', 1), (2, 20, 'b', 2), (3, 30, 'c', 3);
CREATE INDEX g33_fixed_k ON g33_fixed (k);
CREATE INDEX g33_fixed_kv ON g33_fixed (k, v);
CREATE INDEX g33_fixed_expr ON g33_fixed ((v * 2));
CREATE INDEX g33_fixed_part ON g33_fixed (v) WHERE x > 0;
CREATE INDEX g33_fixed_incl ON g33_fixed (w) INCLUDE (x);
CREATE INDEX g33_fixed_desc ON g33_fixed (v DESC NULLS LAST);
CREATE UNIQUE INDEX g33_fixed_uniq ON g33_fixed (x);
CREATE TABLE g33_fixed_child (id int PRIMARY KEY, fixed_x int REFERENCES g33_fixed (x));
CREATE INDEX g33_fixed_child_x ON g33_fixed_child (fixed_x);
{FIELD_INDEX};
CREATE INDEX hnsw_emb_d1_clip ON embeddings_d1 USING hnsw ((vector::vector(2)) vector_cosine_ops)
    WHERE field_name = 'clip';
"""
PINNED_TABLES = {'g33_fixed', 'g33_fixed_child'}
PINNED_NAMES = {'idx_samples_meta_1_score', 'hnsw_emb_d1_clip'}
PINNED_KEYS = ('scope', 'dataset_id', 'window_days', 'idle_days_required', 'missing_core', 'suggested', 'recreated')
# Recorded on main 86c1dd73 (PostgreSQL 18.6) by this test: what a quiet review reports for the fixed catalog (times
# shown only as there or not, the test's schema as {schema}).
EXPECTED_QUIET: Dict[str, Any] = {
    'system': {
        'scope': 'system',
        'dataset_id': None,
        'window_days': 7,
        'idle_days_required': 14,
        'missing_core': [],
        'recreated': [],
        'possibly_unused': [],
        'too_new': [
            {
                'name': 'g33_fixed_desc',
                'table': 'g33_fixed',
                'kind': 'other',
                'method': 'btree',
                'dataset_id': None,
                'field': None,
                'orphan': False,
                'definition': 'CREATE INDEX g33_fixed_desc ON {schema}.g33_fixed USING btree (v DESC NULLS LAST)',
                'size_bytes': 16384,
                'scans': 0,
                'last_scan': None,
                'observed_since': '<time>',
                'valid': True,
                'needed': [],
            },
            {
                'name': 'g33_fixed_expr',
                'table': 'g33_fixed',
                'kind': 'other',
                'method': 'btree',
                'dataset_id': None,
                'field': None,
                'orphan': False,
                'definition': 'CREATE INDEX g33_fixed_expr ON {schema}.g33_fixed USING btree (((v * 2)))',
                'size_bytes': 16384,
                'scans': 0,
                'last_scan': None,
                'observed_since': '<time>',
                'valid': True,
                'needed': [],
            },
            {
                'name': 'g33_fixed_incl',
                'table': 'g33_fixed',
                'kind': 'other',
                'method': 'btree',
                'dataset_id': None,
                'field': None,
                'orphan': False,
                'definition': 'CREATE INDEX g33_fixed_incl ON {schema}.g33_fixed USING btree (w) INCLUDE (x)',
                'size_bytes': 16384,
                'scans': 3,
                'last_scan': '<time>',
                'observed_since': '<time>',
                'valid': True,
                'needed': [],
            },
            {
                'name': 'g33_fixed_k',
                'table': 'g33_fixed',
                'kind': 'other',
                'method': 'btree',
                'dataset_id': None,
                'field': None,
                'orphan': False,
                'definition': 'CREATE INDEX g33_fixed_k ON {schema}.g33_fixed USING btree (k)',
                'size_bytes': 16384,
                'scans': 0,
                'last_scan': None,
                'observed_since': '<time>',
                'valid': True,
                'needed': [],
            },
            {
                'name': 'g33_fixed_kv',
                'table': 'g33_fixed',
                'kind': 'other',
                'method': 'btree',
                'dataset_id': None,
                'field': None,
                'orphan': False,
                'definition': 'CREATE INDEX g33_fixed_kv ON {schema}.g33_fixed USING btree (k, v)',
                'size_bytes': 16384,
                'scans': 0,
                'last_scan': None,
                'observed_since': '<time>',
                'valid': True,
                'needed': [],
            },
            {
                'name': 'g33_fixed_part',
                'table': 'g33_fixed',
                'kind': 'other',
                'method': 'btree',
                'dataset_id': None,
                'field': None,
                'orphan': False,
                'definition': 'CREATE INDEX g33_fixed_part ON {schema}.g33_fixed USING btree (v) WHERE (x > 0)',
                'size_bytes': 16384,
                'scans': 0,
                'last_scan': None,
                'observed_since': '<time>',
                'valid': True,
                'needed': [],
            },
            {
                'name': 'hnsw_emb_d1_clip',
                'table': 'embeddings_d1',
                'kind': 'ann',
                'method': 'hnsw',
                'dataset_id': 1,
                'field': 'clip',
                'orphan': False,
                'definition': 'CREATE INDEX hnsw_emb_d1_clip ON {schema}.embeddings_d1 USING hnsw '
                '(((vector)::vector(2)) vector_cosine_ops) WHERE (field_name = '
                "'clip'::text)",
                'size_bytes': 16384,
                'scans': 0,
                'last_scan': None,
                'observed_since': '<time>',
                'valid': True,
                'needed': [],
            },
        ],
        'building': [],
        'needed': [
            {
                'name': 'g33_fixed_child_pkey',
                'table': 'g33_fixed_child',
                'kind': 'core',
                'method': 'btree',
                'dataset_id': None,
                'field': None,
                'orphan': False,
                'definition': 'CREATE UNIQUE INDEX g33_fixed_child_pkey ON {schema}.g33_fixed_child USING btree (id)',
                'size_bytes': 8192,
                'scans': 0,
                'last_scan': None,
                'observed_since': '<time>',
                'valid': True,
                'needed': ['primary key'],
            },
            {
                'name': 'g33_fixed_child_x',
                'table': 'g33_fixed_child',
                'kind': 'other',
                'method': 'btree',
                'dataset_id': None,
                'field': None,
                'orphan': False,
                'definition': 'CREATE INDEX g33_fixed_child_x ON {schema}.g33_fixed_child USING btree (fixed_x)',
                'size_bytes': 8192,
                'scans': 0,
                'last_scan': None,
                'observed_since': '<time>',
                'valid': True,
                'needed': [
                    'only index for foreign key g33_fixed_child_fixed_x_fkey (fixed_x → g33_fixed): '
                    'without it, deleting a g33_fixed row scans g33_fixed_child',
                ],
            },
            {
                'name': 'g33_fixed_uniq',
                'table': 'g33_fixed',
                'kind': 'other',
                'method': 'btree',
                'dataset_id': None,
                'field': None,
                'orphan': False,
                'definition': 'CREATE UNIQUE INDEX g33_fixed_uniq ON {schema}.g33_fixed USING btree (x)',
                'size_bytes': 16384,
                'scans': 0,
                'last_scan': None,
                'observed_since': '<time>',
                'valid': True,
                'needed': ['enforces uniqueness'],
            },
        ],
        'overlapping': [
            {
                'redundant': {
                    'name': 'g33_fixed_k',
                    'table': 'g33_fixed',
                    'kind': 'other',
                    'method': 'btree',
                    'dataset_id': None,
                    'field': None,
                    'orphan': False,
                    'definition': 'CREATE INDEX g33_fixed_k ON {schema}.g33_fixed USING btree (k)',
                    'size_bytes': 16384,
                    'scans': 0,
                    'last_scan': None,
                    'observed_since': '<time>',
                    'valid': True,
                    'needed': [],
                },
                'kept': {
                    'name': 'g33_fixed_kv',
                    'table': 'g33_fixed',
                    'kind': 'other',
                    'method': 'btree',
                    'dataset_id': None,
                    'field': None,
                    'orphan': False,
                    'definition': 'CREATE INDEX g33_fixed_kv ON {schema}.g33_fixed USING btree (k, v)',
                    'size_bytes': 16384,
                    'scans': 0,
                    'last_scan': None,
                    'observed_since': '<time>',
                    'valid': True,
                    'needed': [],
                },
                'rule': 'prefix',
                'reason': 'Its columns (k) lead g33_fixed_kv (k, v), which serves the same searches '
                '(reading a larger index)',
            },
        ],
    },
    'dataset': {
        'scope': 'dataset',
        'dataset_id': 1,
        'window_days': 7,
        'idle_days_required': 14,
        'suggested': [],
        'recreated': [],
        'possibly_unused': [],
        'too_new': [
            {
                'name': 'idx_samples_meta_1_score',
                'table': 'samples',
                'kind': 'field',
                'method': 'btree',
                'dataset_id': 1,
                'field': 'score',
                'orphan': False,
                'definition': 'CREATE INDEX idx_samples_meta_1_score ON {schema}.samples USING btree '
                "((((metadata ->> 'score'::text))::double precision)) WHERE (dataset_id = "
                '1)',
                'size_bytes': 8192,
                'scans': 0,
                'last_scan': None,
                'observed_since': '<time>',
                'valid': True,
                'needed': [],
            },
        ],
        'building': [],
        'overlapping': [],
    },
}


def pinned(review: Dict[str, Any], namespace: str) -> Dict[str, Any]:
    def mine(item):
        return item['table'] in PINNED_TABLES or item['name'] in PINNED_NAMES

    normal = normalized(review, namespace)
    found: Dict[str, Any] = {key: normal[key] for key in PINNED_KEYS if key in normal}
    for section in SECTIONS:
        if section in normal:
            found[section] = [item for item in normal[section] if mine(item)]
    found['overlapping'] = [pair for pair in normal['overlapping'] if mine(pair['redundant']) or mine(pair['kept'])]
    return found


@requires_database
def test_pin_rule8_a_quiet_review_reports_what_main_reported(spec_database):
    """Byte for byte, for a catalog nobody is changing: the fixed catalog's indexes as main listed them (same indexes,
    same order, same numbers), and every index of the schema listed once, in name order, with its live definition."""

    async def scenario(spec):
        await spec.db.execute(FIXED_CATALOG)
        scanner = await spec.connect(track_counts='on')
        await scanner.execute('SET enable_seqscan = off; SET enable_bitmapscan = off')
        for _ in range(3):
            await scanner.fetchval("SELECT count(*) FROM g33_fixed WHERE w = 'a'")
        await scanner.execute('SELECT pg_stat_force_next_flush()')
        await scanner.fetchval('SELECT 1')  # the flush happens once the backend goes idle, before this is read
        scans = await scanner.fetchval(
            "SELECT idx_scan FROM pg_stat_user_indexes WHERE indexrelname = 'g33_fixed_incl' "
            'AND schemaname = current_schema()',
        )
        assert scans == 3, f'precondition: the fixed catalog scanned g33_fixed_incl {scans} times, not 3'
        system = (await quiet_review(spec, None))['result']
        dataset = (await quiet_review(spec, 1))['result']
        actual = {'system': pinned(system, spec.namespace), 'dataset': pinned(dataset, spec.namespace)}
        found = differences(EXPECTED_QUIET, actual)
        assert not found, f'rule 8: a quiet review differs from main: {found[:20]}; it reports now:\n' + pprint.pformat(
            actual,
            width=116,
            sort_dicts=False,
        )
        rows = await spec.db.fetch(
            """SELECT c.relname, t.relname AS table_name, pg_get_indexdef(c.oid) AS definition
               FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_class t ON t.oid = i.indrelid
               WHERE c.relnamespace = current_schema()::regnamespace""",
        )
        live = {row['relname']: row['definition'] for row in rows if row['relname'] != 'idx_samples_meta_1_score'}
        names = []
        for section in SECTIONS:
            section_names = [item['name'] for item in system[section]]
            assert section_names == sorted(section_names), f'rule 8: {section} is not in name order'
            names += section_names
            for item in system[section]:
                assert item['definition'] == live.get(item['name']), f"rule 8: {item['name']}'s definition"
        assert sorted(names) == sorted(live), (
            'rule 8: the system review lists every index of the schema once: '
            f'missing {sorted(set(live) - set(names))}, twice or unknown {sorted(set(names) - set(live))}'
        )

    spec_database(scenario)


# --- Rule 2 (D6): two reviews of one catalog are equal, the order of an index's reasons included ---------------------

NO_INDEX_SCANS = {'enable_indexscan': 'off', 'enable_bitmapscan': 'off', 'enable_indexonlyscan': 'off'}
# Plans of the review's catalog reads, forced through planner settings on the review's own connections (a pool of its
# own; the queue keeps the test's pool). On main 86c1dd73 (PostgreSQL 18.6) the foreign-key read gave one table's keys
# in their catalog rows' physical order, in name order (index scans only, and as configured once the session's catalog
# statistics had changed: embedding_projection_pending's ..._fk_1, ..._fk_2, ..._fkey, an order also seen unforced) or
# in the order of the tables they reference, by plan; the open removals came in four different orders.
PLANS: Dict[str, Dict[str, str]] = {
    'as configured': {},
    'index scans only': {'enable_seqscan': 'off', 'enable_bitmapscan': 'off'},
    'no index scans': NO_INDEX_SCANS,
    'nested loops over seq scans': {'enable_hashjoin': 'off', 'enable_mergejoin': 'off', **NO_INDEX_SCANS},
    'merge joins only': {'enable_hashjoin': 'off', 'enable_nestloop': 'off'},
    'hash joins only': {'enable_mergejoin': 'off', 'enable_nestloop': 'off'},
}
# A table whose one index is the only index for three foreign keys, made in the order m, z, a, and m then renamed n: by
# OID n, z, a; by name a, n, z; and the rename moves n's catalog row after the others'. And a key into a partitioned
# table, which PostgreSQL copies onto the referencing table once per partition of the referenced table (the case seen:
# a parent's key and its copies), named within 63 characters so that the copies (…_fk_1, …_fk_2) sort before the
# parent's key (…_fkey), as the schema's own embedding_projection_pending keys do.
D6_CATALOG = """
CREATE TABLE g33_d6_pa (x int PRIMARY KEY);
CREATE TABLE g33_d6_pb (x int PRIMARY KEY);
CREATE TABLE g33_d6_pc (x int PRIMARY KEY);
CREATE TABLE g33_d6_child (id int PRIMARY KEY, x int);
CREATE INDEX g33_d6_child_x ON g33_d6_child (x);
ALTER TABLE g33_d6_child ADD CONSTRAINT g33_d6_fk_m FOREIGN KEY (x) REFERENCES g33_d6_pa (x);
ALTER TABLE g33_d6_child ADD CONSTRAINT g33_d6_fk_z FOREIGN KEY (x) REFERENCES g33_d6_pb (x);
ALTER TABLE g33_d6_child ADD CONSTRAINT g33_d6_fk_a FOREIGN KEY (x) REFERENCES g33_d6_pc (x);
ALTER TABLE g33_d6_child RENAME CONSTRAINT g33_d6_fk_m TO g33_d6_fk_n;
CREATE TABLE g33_d6_part (k int PRIMARY KEY) PARTITION BY LIST (k);
CREATE TABLE g33_d6_part_1 PARTITION OF g33_d6_part FOR VALUES IN (1);
CREATE TABLE g33_d6_part_2 PARTITION OF g33_d6_part FOR VALUES IN (2);
CREATE TABLE g33_d6_referencing_child_with_quite_a_long_name_for_truncation (k int);
CREATE INDEX g33_d6_long_k ON g33_d6_referencing_child_with_quite_a_long_name_for_truncation (k);
ALTER TABLE g33_d6_referencing_child_with_quite_a_long_name_for_truncation
    ADD FOREIGN KEY (k) REFERENCES g33_d6_part (k);
"""
# The indexes whose reasons the test reports, with how many foreign keys each is the only index for.
D6_INDEXES = {'g33_d6_child_x': 3, 'g33_d6_long_k': 3, 'idx_embedding_projection_pending_dataset': 4}
FOREIGN_KEY_REASON = re.compile(r'^(only index for|last index left for) foreign key (\S+) \(')
# Open removal records of indexes that are back (re-created outside the advisor), made in this order; the first is then
# changed, so by name, by id and in physical order the records come in three different orders.
D6_REMOVALS = ('g33_d6_rc', 'g33_d6_rb', 'g33_d6_ra')


@dataclass
class AppRole:
    """An application role as a managed PostgreSQL gives one (D8): not a superuser, not a member of pg_read_all_data,
    every right on its own schema and that schema's objects, nothing beyond PUBLIC's elsewhere. `pool`: its own, for
    the queue's statements; `settings`: what its connections carry (the test's, less track_counts, which only a
    superuser may set: the role has it off as a session default instead)."""

    name: str
    dsn: str
    settings: Dict[str, str]
    pool: Any


async def application_role(spec: Spec) -> AppRole:
    """A login role made for the test, with rights on the test's schema and its objects only; dropped at the end."""
    name = 'g33_app_' + uuid.uuid4().hex[:12]
    password = uuid.uuid4().hex
    await spec.db.execute(
        f"CREATE ROLE {name} LOGIN PASSWORD '{password}' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS",
    )
    spec.roles.append(name)
    # A session default, not a right: its connections count no statistics, as every connection of these tests.
    await spec.db.execute(f'ALTER ROLE {name} SET track_counts = off')
    await spec.db.execute(
        f'GRANT USAGE, CREATE ON SCHEMA {spec.namespace} TO {name}; '
        f'GRANT ALL ON ALL TABLES IN SCHEMA {spec.namespace} TO {name}; '
        f'GRANT ALL ON ALL SEQUENCES IN SCHEMA {spec.namespace} TO {name}; '
        f'GRANT ALL ON ALL ROUTINES IN SCHEMA {spec.namespace} TO {name}',
    )
    facts = dict(
        await spec.db.fetchrow(
            """SELECT r.rolsuper AS superuser, r.rolbypassrls AS bypasses_rls,
                      pg_has_role(r.oid, 'pg_read_all_data', 'MEMBER') AS reads_all_data,
                      has_schema_privilege(r.oid, 'pg_toast', 'USAGE') AS uses_pg_toast
               FROM pg_roles r WHERE r.rolname = $1""",
            name,
        ),
    )
    assert not any(facts.values()), f'precondition: the application role {name} holds more than D8 gives it: {facts}'
    host = spec.dsn.split('://', 1)[1].rpartition('@')[2]
    dsn = f'postgres://{name}:{password}@{host}'
    settings = {key: value for key, value in spec.settings.items() if key != 'track_counts'}
    pool = await asyncpg.create_pool(
        dsn,
        min_size=1,
        max_size=6,
        init=init_connection,
        server_settings={**settings, 'statement_timeout': '30000'},
    )
    spec.pools.append(pool)
    async with pool.acquire() as connection:
        seen = dict(
            await connection.fetchrow(
                """SELECT current_user::text AS current_user, session_user::text AS session_user,
                          current_setting('is_superuser') AS is_superuser,
                          current_setting('track_counts') AS track_counts""",
            ),
        )
    expected = {'current_user': name, 'session_user': name, 'is_superuser': 'off', 'track_counts': 'off'}
    assert seen == expected, f"precondition: the role's own connections are not as D8's role: {seen}"
    return AppRole(name, dsn, settings, pool)


class InForce:
    """Run before every statement a borrower of an observed pool sends: who sends it, and which of a plan's settings
    (and track_counts) are in force on that connection right then."""

    def __init__(self, user: str, plan: Dict[str, str]):
        self.expected: Dict[str, str] = {'current_user': user, 'track_counts': 'off', **plan}
        self.statements = 0
        self.wrong: List[Dict[str, Any]] = []

    async def __call__(self, connection: Any, number: int) -> None:
        names = [name for name in self.expected if name != 'current_user']
        row = await connection.fetchrow(
            """SELECT current_user::text AS user,
                      ARRAY(SELECT current_setting(n) FROM unnest($1::text[]) WITH ORDINALITY AS s(n, o) ORDER BY o)
                          AS settings""",
            names,
        )
        actual = {'current_user': row['user'], **dict(zip(names, row['settings']))}
        self.statements += 1
        if actual != self.expected:
            self.wrong.append({'pid': connection.get_server_pid(), **actual})

    def problem(self) -> Optional[str]:
        if self.statements == 0:
            return 'no statement was seen'
        if self.wrong:
            return f'{len(self.wrong)} of {self.statements} statements ran otherwise: {self.wrong[:3]}'
        return None


async def planned_review(
    spec: Spec,
    dataset_id: Optional[int],
    plan: Dict[str, str],
    role: Optional[AppRole] = None,
) -> Dict[str, Any]:
    """A review through the queue whose handler gets a pool of its own with `plan`'s planner settings, as `role` (the
    queue's statements on the role's pool too) or as the test's superuser. Every statement the handler sends, on every
    connection it takes, is checked to run as that user with those settings; one that did not fails "precondition".
    The review's job row, with `reads`: how many catalog reads it made (listings sent through the handler's pool, and
    listing texts index_advisor._index_query gave), one each unless a read was made again."""
    dsn, settings = (role.dsn, role.settings) if role is not None else (spec.dsn, spec.settings)
    queue = role.pool if role is not None else spec.db.pool
    user = role.name if role is not None else await spec.db.fetchval('SELECT current_user::text')
    pool = await asyncpg.create_pool(
        dsn,
        min_size=1,
        max_size=4,
        init=init_connection,
        server_settings={**settings, **plan},
    )
    in_force = InForce(user, plan)
    observed = Observed(pool, spec.reads, every=in_force)
    texts = len(spec.reads.texts)
    try:
        kind = advisor('KIND')
        worker = lean('backend.job_runner.ServerWorker')(
            queue,
            {kind: advisor('handler')(observed)},
            heartbeat_connect=lean('backend.job_heartbeat.heartbeat_connector')(dsn, server_settings=settings),
            policies={kind: advisor('POLICY')},
        )
        job, _ = await advisor('submit')(queue, dataset_id, ADMIN['id'])
        await worker.run_once()
    finally:
        await pool.close()
    problem = in_force.problem()
    placed_or_fail(
        observed,
        {'done': problem is None},
        f"the review's statements run as {in_force.expected}: {problem}",
    )
    row = await job_row(spec, job['id'])
    row['reads'] = {'listings': observed.listings, 'listing_texts': len(spec.reads.texts) - texts}
    return row


def succeeded(job: Dict[str, Any], what: str) -> Dict[str, Any]:
    """The result of a review that must succeed for the test to say anything (a superuser's, under a plan)."""
    if job['state'] != 'succeeded':
        pytest.fail(f'precondition: {what} did not succeed: {job["state"]} {job["error"]}')
    return job['result']


def foreign_key_reasons(item: Dict[str, Any]) -> List[Tuple[str, str]]:
    """(how, key name) of each of an index's foreign-key reasons, in the order the review gives them."""
    return [(match.group(1), match.group(2)) for match in map(FOREIGN_KEY_REASON.match, item['needed']) if match]


@requires_database
def test_rule2_d6_an_indexs_foreign_key_reasons_come_in_key_oid_order_under_every_plan_of_the_reads(spec_database):
    """Two reviews of one catalog are equal, the order of an index's "needed" reasons included: under every plan of
    the catalog reads, an index's foreign-key reasons come in the order of the keys' pg_constraint.oid (a parent's key
    before its partitions' copies), and every review equals the review with the plans as configured."""

    async def scenario(spec):
        await spec.db.execute(D6_CATALOG)
        keys = await spec.db.fetch(
            """SELECT t.relname AS table_name, k.conname AS name, k.oid::bigint AS oid
               FROM pg_constraint k JOIN pg_class t ON t.oid = k.conrelid
               WHERE k.contype = 'f' AND t.relnamespace = current_schema()::regnamespace ORDER BY k.oid""",
        )
        oid_of = {(key['table_name'], key['name']): key['oid'] for key in keys}
        child = [key['name'] for key in keys if key['table_name'] == 'g33_d6_child']
        assert child == ['g33_d6_fk_n', 'g33_d6_fk_z', 'g33_d6_fk_a'] != sorted(child), (
            f"precondition: g33_d6_child's keys by OID are {child}, not n, z, a (whose names sort otherwise)"
        )
        reviews = {
            name: succeeded(await planned_review(spec, None, plan), f'a review with {plan}')
            for name, plan in PLANS.items()
        }
        problems: List[str] = []
        orders: Dict[str, Dict[str, List[str]]] = {}
        for name, review in reviews.items():
            for item in {entry['name']: entry for entry in listed(review)}.values():
                reasons = foreign_key_reasons(item)
                if item['name'] in D6_INDEXES:
                    orders.setdefault(item['name'], {})[name] = [key for _, key in reasons]
                for how in sorted({how for how, _ in reasons}):
                    given = [key for kind, key in reasons if kind == how]
                    unknown = [key for key in given if (item['table'], key) not in oid_of]
                    by_oid = sorted(given, key=lambda key: oid_of.get((item['table'], key), 0))
                    if unknown or given != by_oid:
                        problems.append(
                            f"{name}: {item['name']} gives its keys ({how}) in the order {given}, not by "
                            f'pg_constraint.oid {by_oid}'
                            + (f' (keys not in the catalog: {unknown})' if unknown else ''),
                        )
        report('rule 2 (D6): foreign-key reasons under each plan', orders=orders)
        configured = {item['name']: item for item in listed(reviews['as configured'])}
        listed_keys = {
            name: len(foreign_key_reasons(configured[name])) if name in configured else None for name in D6_INDEXES
        }
        assert listed_keys == D6_INDEXES, (
            f'precondition: the review as configured lists these indexes with {listed_keys} foreign keys each, not '
            f'{D6_INDEXES}'
        )
        reference = comparable(reviews['as configured'], spec.namespace)
        for name, review in reviews.items():
            found = differences(reference, comparable(review, spec.namespace))
            if found:
                problems.append(f'{name}: differs from the review as configured: {found[:4]}')
        assert not problems, f'rule 2 (D6): {len(problems)} problems: {problems[:12]}'

    spec_database(scenario)


@requires_database
def test_rule2_d6_the_removals_a_review_closes_are_listed_in_one_order_under_every_plan_of_the_reads(spec_database):
    """Every other read whose row order reaches a review's result is read in a fixed order too: three open removal
    records of indexes that are back (re-created outside the advisor), made again the same way before each review, are
    listed in the review's `recreated` in one order under every plan of the catalog reads."""

    async def scenario(spec):
        await spec.db.execute(
            'CREATE TABLE g33_d6_back (v int); '
            + '; '.join(f'CREATE INDEX {name} ON g33_d6_back (v)' for name in sorted(D6_REMOVALS)),
        )
        lists: Dict[str, List[str]] = {}
        layouts: Dict[str, List[str]] = {}
        for name, plan in PLANS.items():
            # Made again in an empty table: the records' ids, names and physical order are alike before each review.
            await spec.db.execute('TRUNCATE removed_indexes RESTART IDENTITY')
            for index in D6_REMOVALS:
                await spec.db.execute(
                    """INSERT INTO removed_indexes (index_name, table_name, definition, kind, dropped_at)
                       VALUES ($1, 'g33_d6_back', pg_get_indexdef(to_regclass($1)), 'other', clock_timestamp())""",
                    index,
                )
            await spec.db.execute("UPDATE removed_indexes SET reason = 'g33' WHERE index_name = $1", D6_REMOVALS[0])
            layouts[name] = [
                row['index_name'] for row in await spec.db.fetch('SELECT index_name FROM removed_indexes ORDER BY ctid')
            ]
            review = succeeded(await planned_review(spec, None, plan), f'a review with {plan}')
            lists[name] = [item['index_name'] for item in review['recreated']]
        report('rule 2 (D6): re-created removals under each plan', recreated=lists, physical_order=layouts)
        assert sorted(lists['as configured']) == sorted(D6_REMOVALS), (
            f"precondition: the review as configured lists {lists['as configured']} as re-created, not {D6_REMOVALS}"
        )
        assert len({tuple(names) for names in lists.values()}) == 1, (
            f'rule 2 (D6): the reviews list the re-created removals in different orders: {lists}'
        )

    spec_database(scenario)


# --- Rule 2 (D8): the catalog read as an application role, under every plan -----------------------------------------


def unordered(review: Dict[str, Any], namespace: str) -> Dict[str, Any]:
    """comparable(), with each index's reasons and the re-created removals taken as sets: their order is D6's."""
    normal = comparable(review, namespace)
    entries = [item for section in SECTIONS for item in normal.get(section) or []]
    entries += [entry for pair in normal.get('overlapping') or [] for entry in (pair['redundant'], pair['kept'])]
    for item in entries:
        item['needed'] = sorted(item['needed'])
    if 'recreated' in normal:
        normal['recreated'] = sorted(normal['recreated'], key=lambda item: item['index_name'])
    return normal


ONE_READ = {'listings': 1, 'listing_texts': 1}


@requires_database
@pytest.mark.parametrize('scope', ['system', 'dataset'])
def test_rule2_d8_a_review_as_an_application_role_equals_a_superusers_under_every_plan_of_the_reads(
    spec_database,
    scope,
):
    """D8: as a role that is not a superuser, not a member of pg_read_all_data and has no USAGE on pg_toast, with every
    right on its own schema only, the review succeeds at its first try under every plan of its catalog reads, reading
    the catalog once (a first read refused to the role cannot hide behind rule 5's read again), and reports what a
    superuser's review of the same catalog under the same plan reports (the order of an index's reasons aside: that is
    D6's); the superuser's review reads once too, so that the two are compared like for like."""

    async def scenario(spec):
        await spec.db.execute(D6_CATALOG)
        await spec.db.execute(FIELD_INDEX)
        role = await application_role(spec)
        dataset_id = SCOPES[scope]
        problems: List[str] = []
        outcomes: Dict[str, Any] = {}
        for name, plan in PLANS.items():
            reference = await planned_review(spec, dataset_id, plan)
            mine = succeeded(reference, f"a superuser's review with {plan}")
            assert reference['reads'] == ONE_READ, (
                f"precondition: a superuser's review with {plan} read the catalog {reference['reads']}, not once"
            )
            theirs = await planned_review(spec, dataset_id, plan, role=role)
            outcomes[name] = {key: theirs[key] for key in ('state', 'attempt', 'failures', 'error', 'reads')}
            if theirs['reads'] != ONE_READ:
                problems.append(f"{name}: as {role.name} the review read the catalog {theirs['reads']}, not once")
            if theirs['state'] != 'succeeded' or theirs['attempt'] != 1 or theirs['failures'] != 0:
                problems.append(
                    f"{name}: as {role.name} the review ended {theirs['state']} at attempt {theirs['attempt']} with "
                    f"failures {theirs['failures']}: {theirs['error']}",
                )
                continue
            found = differences(unordered(mine, spec.namespace), unordered(theirs['result'], spec.namespace))
            if found:
                problems.append(f"{name}: as {role.name} the review differs from a superuser's: {found[:4]}")
        report(f'rule 2 (D8): a review as an application role, {scope} scope', role=role.name, outcomes=outcomes)
        assert not problems, f'rule 2 (D8): {len(problems)} problems: {problems[:8]}'

    spec_database(scenario)


# --- Rule 5: the backstop, through errors injected into the catalog read ---------------------------------------------

INJECTED = 'g33 injected error'


def assert_new_transactions(reads: List[Dict[str, Any]]) -> None:
    vxids = [read['vxid'] for read in reads]
    assert None not in vxids and len(set(vxids)) == len(vxids), (
        f'rule 5: each read runs in a new transaction; the reads ran in {vxids}'
    )


@requires_database
@pytest.mark.parametrize('code', ['XX000', '42P01'])
def test_rule5_a_non_transient_error_in_the_first_read_is_read_again_in_a_new_transaction(spec_database, code):
    async def scenario(spec):
        spec.reads.inject = {1: (code, INJECTED)}
        first = len(spec.snapshots)
        running = await start_review(spec, None)
        await running.task
        job = await job_row(spec, running.job_id)
        reads = running.observed.reads_seen()
        report(f'rule 5, {code} in read 1', state=job['state'], error=job['error'], reads=reads)
        assert reads and reads[0]['raises'] == code, f'precondition: the injected error was not raised: {reads}'
        assert job['state'] == 'succeeded' and job['attempt'] == 1 and job['failures'] == 0, (
            f"rule 5: the review must succeed at its next read; it ended {job['state']}: {job['error']}"
        )
        assert [read['read'] for read in reads] == [1, 2], f'rule 5: reads {[read["read"] for read in reads]}'
        assert_new_transactions(reads)
        assert not [problem for snapshot in spec.snapshots[first:] for problem in whole_problems(snapshot)]
        quiet = await quiet_review(spec, None)
        found = differences(comparable(quiet['result'], spec.namespace), comparable(job['result'], spec.namespace))
        assert not found, f'rule 5: the read again differs from a quiet review: {found[:12]}'

    spec_database(scenario)


@requires_database
def test_rule5_errors_in_the_first_two_reads_are_read_again_and_the_third_read_succeeds(spec_database):
    async def scenario(spec):
        spec.reads.inject = {1: ('XX000', INJECTED), 2: ('XX000', INJECTED)}
        running = await start_review(spec, None)
        await running.task
        job = await job_row(spec, running.job_id)
        reads = running.observed.reads_seen()
        report('rule 5, XX000 in reads 1 and 2', state=job['state'], error=job['error'], reads=reads)
        assert reads and reads[0]['raises'] == 'XX000', f'precondition: the injected error was not raised: {reads}'
        assert job['state'] == 'succeeded' and job['attempt'] == 1 and job['failures'] == 0, (
            f"rule 5: the review must succeed at its third read; it ended {job['state']}: {job['error']}"
        )
        assert [read['read'] for read in reads] == [1, 2, 3], f'rule 5: reads {[read["read"] for read in reads]}'
        assert_new_transactions(reads)

    spec_database(scenario)


@requires_database
def test_rule5_errors_in_three_reads_fail_the_job_with_the_errors_own_message(spec_database):
    async def scenario(spec):
        spec.reads.inject = {number: ('XX000', INJECTED) for number in (1, 2, 3, 4)}
        running = await start_review(spec, None)
        await running.task
        job = await job_row(spec, running.job_id)
        reads = running.observed.reads_seen()
        report('rule 5, XX000 in every read', state=job['state'], error=job['error'], reads=reads)
        assert reads and reads[0]['raises'] == 'XX000', f'precondition: the injected error was not raised: {reads}'
        assert len(reads) <= 3, f'rule 5: at most three reads in all, not {len(reads)}'
        assert_new_transactions(reads)
        assert job['state'] == 'failed' and job['failures'] == 1, (job['state'], job['failures'])
        assert job['error']['type'] == 'InternalServerError' and job['error']['message'] == INJECTED, (
            f"rule 5: the job's failure is the error itself, with its own message: {job['error']}"
        )
        assert (await panel(spec, None))['last_failure']['message'] == INJECTED

    spec_database(scenario)


TRANSIENT = {'55P03': 'LockNotAvailableError', '40001': 'SerializationError'}


@requires_database
@pytest.mark.parametrize('code', list(TRANSIENT))
def test_rule5_a_transient_error_goes_to_the_queue_as_today_without_a_read_again(spec_database, code):
    async def scenario(spec):
        spec.reads.inject = {1: (code, INJECTED)}
        running = await start_review(spec, None)
        await running.task
        job = await job_row(spec, running.job_id)
        reads = running.observed.reads_seen()
        delay = (job['available_at'] - job['updated_at']).total_seconds()
        report(f'rule 5, transient {code}', state=job['state'], error=job['error'], reads=reads, delay=delay)
        assert reads and reads[0]['raises'] == code, f'precondition: the injected error was not raised: {reads}'
        assert [read['read'] for read in reads] == [1], f'rule 5: no read again inside the job; reads {reads}'
        assert job['state'] == 'queued' and job['failures'] == 1, (job['state'], job['failures'])
        assert job['error']['type'] == TRANSIENT[code] and job['error']['message'] == INJECTED, job['error']
        assert abs(delay - 5) < 0.5, f"rule 5: the queue's delay is {delay} s, not 5 s"
        await spec.db.execute('UPDATE jobs SET available_at = clock_timestamp() WHERE id = $1', running.job_id)
        again = await start_review(spec, None)
        assert again.job_id == running.job_id
        await again.task
        job = await job_row(spec, running.job_id)
        assert job['state'] == 'succeeded' and job['attempt'] == 2 and job['failures'] == 1, job['error']

    spec_database(scenario)


@requires_database
def test_rule5_a_python_error_raised_in_the_read_is_not_caught_nor_read_again(spec_database):
    async def scenario(spec):
        running = await start_review(
            spec,
            None,
            fault=lambda number: TypeError('g33 injected python error') if number == 1 else None,
        )
        await running.task
        job = await job_row(spec, running.job_id)
        report('rule 5, a Python error', state=job['state'], error=job['error'], listings=running.observed.listings)
        assert running.observed.listings >= 1, (
            "precondition: the listing (the text index_advisor._index_query returns) was never sent through a "
            "connection of the review's pool"
        )
        assert running.observed.listings == 1, f'rule 5: a Python error is not read again ({running.observed.listings})'
        assert job['state'] == 'failed' and job['failures'] == 1, (job['state'], job['failures'])
        assert job['error'] == {'type': 'TypeError', 'message': 'g33 injected python error'}, job['error']

    spec_database(scenario)
