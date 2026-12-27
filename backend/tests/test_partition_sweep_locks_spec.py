"""g56 spec: the clean-up of a deleted dataset takes its locks before it does anything.

The contract's rules 1, 2 and 5, and its sections 2d and 2e.

Written from the contract by a writer who has not seen the build. The sweep is called as the job service calls it, on
the real schema, with a deleted dataset's partition emptied by its deletion job. The other side is a request's own
statements in a transaction on a connection of its own.

How an order is placed (rule 1): the request runs its first statement; the sweep starts; its session is looked at until
it is seen waiting for the request's lock; then the request's second statement is sent. The sweep waits 100 ms only, so
a look can miss it, or the statement can come too late. A try counts only when it is shown that the statement came while
the sweep waited: the request was seen waiting for the sweep, or the statement had ended and the sweep was still in the
same wait. Any other try is undone and made again, TRIES times; after that the test fails and says that it could not
place the order. Nothing is placed by a sleep.

How the sweep is looked at between its statements (rule 2): the connections of the pool it is given send everything
through one object of asyncpg's (their protocol), which is wrapped: `before` and `after` run around whatever is sent,
BEGIN and COMMIT too, whichever methods the sweep calls. The locks are read from a second session. That object is
private to asyncpg: a test that leans on the hooks fails, in words of its own, when they did not see the sweep's
transaction (`Scene.watched_sweep`).

How much the sweep reads (sections 2d, 2e): in blocks, never in time. The sweep's own session is asked, inside its
transaction, how many blocks of a table it has read (pg_stat_get_xact_blocks_fetched), after the BEGIN and after each
later statement: what lies between is its own reading, whatever else goes on in the server.

A sweep nobody is in the way of can still give up: under its locks each statement has a short limit, and a slow machine
can pass it. And it leaves a partition whose rows another session's snapshot keeps from its vacuum, which the server's
own ANALYZE of some table can do at any moment. So where a test asks for a drop it goes through partition_sweep_helpers,
and where it waits for the sweep to come to some place it lets it come again (`rounds`).
"""

import asyncio
import os
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Dict, FrozenSet, Iterator, List, NoReturn, Optional, Sequence, Set, Tuple

import asyncpg
import pytest

from backend import dataset_deletion, index_jobs
from backend.database import PLANNING, init_connection
from backend.routers import datasets
from backend.routers.datasets import DatasetCreate
from backend.tests import test_field_registry_postgres
from backend.tests.partition_sweep_helpers import dropped_by_the_sweep, in_one_sweep
from backend.tests.test_dataset_deletion import finish
from backend.tests.test_field_registry_postgres import USER, ingest

registry_database = test_field_registry_postgres.registry_database
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')

TRIES = 40
SWEEPS = 5
ROUNDS_SECONDS = 30
CEILING_SECONDS = 240  # of one test: only for failing clearly
# The sweep asks for five tables' locks, each for 100 ms at most: a request may wait half a second for it. Twenty times
# that, so that only a sweep that keeps its locks breaks it, not a slow machine.
LONGEST_WAIT_SECONDS = 10
TABLES = ('samples', 'embeddings', 'embedding_coordinates', 'embedding_projection_pending')
# For the sessions that make and look, not for the sweep's. Parallel workers share memory in a segment as large as the
# statement may use (64 MB for an index), and the tests' server may have no more than that for everybody. The app builds
# its vector indexes without them too.
NO_WORKERS = {'max_parallel_maintenance_workers': '0', 'max_parallel_workers_per_gather': '0'}
READING = frozenset({'AccessShareLock'})
# A statement that takes one of the four: whatever words a sweep finds for the rest, it cannot do without these.
ASKS_FOR_THEM = re.compile(rf'\bDETACH\b|\bDROP TABLE\b|\bLOCK\b.*\b({"|".join(TABLES)})\b', re.IGNORECASE)
# What each lock keeps others from taking (PostgreSQL's table of conflicting lock modes).
_WRITERS = {'ShareLock', 'ShareRowExclusiveLock', 'ExclusiveLock', 'AccessExclusiveLock'}
BLOCKS = {
    'AccessShareLock': {'AccessExclusiveLock'},
    'RowShareLock': {'ExclusiveLock', 'AccessExclusiveLock'},
    'RowExclusiveLock': _WRITERS,
    'ShareUpdateExclusiveLock': _WRITERS | {'ShareUpdateExclusiveLock'},
    'ShareLock': (_WRITERS - {'ShareLock'}) | {'RowExclusiveLock', 'ShareUpdateExclusiveLock'},
    'ShareRowExclusiveLock': _WRITERS | {'RowExclusiveLock', 'ShareUpdateExclusiveLock'},
    'ExclusiveLock': _WRITERS | {'RowShareLock', 'RowExclusiveLock', 'ShareUpdateExclusiveLock'},
    'AccessExclusiveLock': _WRITERS
    | {'AccessShareLock', 'RowShareLock', 'RowExclusiveLock', 'ShareUpdateExclusiveLock'},
}

# --- The request's statements, all on dataset 1; each write with a question that is true once it is stored ----------
READ_SAMPLES = 'SELECT count(*) FROM samples WHERE dataset_id = 1'
READ_VECTORS = 'SELECT count(*) FROM embeddings WHERE dataset_id = 1'
READ_POINTS = "SELECT sample_id, x, y FROM embedding_coordinates WHERE dataset_id = 1 AND field_name = 'clip'"
READ_WAITING = 'SELECT sample_id FROM embedding_projection_pending WHERE dataset_id = 1'
TAKE_WAITING = f'{READ_WAITING} FOR SHARE SKIP LOCKED'
WRITE_SAMPLES = """UPDATE samples SET metadata = metadata || '{"beside": 1}' WHERE dataset_id = 1"""
WRITE_VECTORS = """INSERT INTO embeddings (dataset_id, sample_id, field_name, vector)
    SELECT 1, id, 'beside', '[1,0]' FROM samples WHERE dataset_id = 1"""
WRITE_POINTS = """INSERT INTO embedding_coordinates (sample_id, field_name, x, y)
    SELECT id, 'clip', 9, 9 FROM samples WHERE dataset_id = 1
    ON CONFLICT (sample_id, field_name) DO UPDATE SET x = EXCLUDED.x, y = EXCLUDED.y"""
WRITE_WAITING = 'DELETE FROM embedding_projection_pending WHERE dataset_id = 1'
STORED = {
    WRITE_SAMPLES: "SELECT count(*) = 3 FROM samples WHERE dataset_id = 1 AND metadata ->> 'beside' = '1'",
    WRITE_VECTORS: "SELECT count(*) = 3 FROM embeddings WHERE dataset_id = 1 AND field_name = 'beside'",
    WRITE_POINTS: 'SELECT count(*) = 3 FROM embedding_coordinates WHERE dataset_id = 1 AND x = 9',
    WRITE_WAITING: 'SELECT count(*) = 0 FROM embedding_projection_pending WHERE dataset_id = 1',
}

# --- What a second session sees -------------------------------------------------------------------------------------
# A wait of one of the sweep's sessions ($1) for a lock that the session $2 stands in the way of.
SWEEP_WAITS = """SELECT l.relation::regclass::text AS relation, l.mode, l.waitstart FROM pg_locks l
    WHERE l.pid = ANY($1::int[]) AND NOT l.granted AND l.waitstart IS NOT NULL
      AND $2::int = ANY(pg_blocking_pids(l.pid))"""
# A wait of the session $2 for a lock that one of the sweep's sessions ($1) stands in the way of.
WAITS_FOR_THE_SWEEP = """SELECT l.relation::regclass::text AS relation, l.mode FROM pg_locks l
    WHERE l.pid = $2::int AND NOT l.granted AND pg_blocking_pids(l.pid) && $1::int[]"""
# The locks held on the schema's tables, by table.
HELD = """SELECT c.relname, array_agg(DISTINCT l.mode) AS modes FROM pg_locks l JOIN pg_class c ON c.oid = l.relation
    WHERE l.pid = ANY($1::int[]) AND l.granted AND l.locktype = 'relation' AND c.relkind IN ('r', 'p')
      AND c.relnamespace = current_schema()::regnamespace GROUP BY c.relname"""
CATALOG = {
    'tables': """SELECT c.relname, c.oid, c.relkind::text, c.relispartition, pg_get_expr(c.relpartbound, c.oid)
        FROM pg_class c WHERE c.relnamespace = current_schema()::regnamespace""",
    'attached': """SELECT i.inhrelid::regclass::text, i.inhparent::regclass::text, i.inhdetachpending
        FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
        WHERE c.relnamespace = current_schema()::regnamespace""",
    'constraints': """SELECT k.conname, k.oid, k.conrelid::regclass::text, k.confrelid::regclass::text, k.conparentid,
               k.convalidated, pg_get_constraintdef(k.oid)
        FROM pg_constraint k WHERE k.connamespace = current_schema()::regnamespace""",
    'triggers': """SELECT t.tgname, t.oid, t.tgrelid::regclass::text, t.tgconstrrelid::regclass::text, t.tgparentid,
               t.tgconstraint, t.tgenabled::text
        FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
        WHERE c.relnamespace = current_schema()::regnamespace""",
    **{table: f'SELECT t::text FROM {table} t' for table in TABLES},
}


def rounds(least: int) -> Iterator[int]:
    """1, 2, 3 and so on: so many at least, and for ROUNDS_SECONDS. What spoils one round (a statement past its limit,
    another session's snapshot of a moment) can last for several quick ones."""
    until, number = time.monotonic() + ROUNDS_SECONDS, 0
    while number < least or time.monotonic() < until:
        number += 1
        yield number


class Passing:
    """Stands in for the object through which an asyncpg connection sends everything: passes every call on, with the
    scene's `before` and `after` around each one that sends a statement. They get the object itself, on which the
    sweep's own session can be asked something (`there`)."""

    SENDS = {'query', 'bind_execute', 'bind_execute_many', 'bind', 'execute', 'copy_in', 'copy_out'}

    def __init__(self, scene: 'Scene', connection: Any):
        self._scene = scene
        self._connection = connection
        self._protocol = connection._protocol

    def __getattr__(self, name: str) -> Any:
        member = getattr(self._protocol, name)
        if name not in self.SENDS:
            return member

        async def send(*args: Any, **kwargs: Any) -> Any:
            statement = args[0] if args else kwargs['state']
            sql = ' '.join((statement if isinstance(statement, str) else statement.query).split())
            self._scene.sent.append(sql)
            self._scene.limit = kwargs['timeout'] if 'timeout' in kwargs else args[-1]
            if self._scene.before is not None:
                await self._scene.before(self._protocol, sql)
            hear = self._scene.hear
            if hear is not None:  # for this statement only: a connection goes back to its pool without listeners
                self._connection.add_log_listener(hear)
            try:
                answer = await member(*args, **kwargs)
            finally:
                if hear is not None:
                    self._connection.remove_log_listener(hear)
            if self._scene.after is not None:
                await self._scene.after(self._protocol, sql)
            return answer

        return send


async def counted(protocol: Any, sql: str) -> int:
    """How many rows `sql` finds, asked on the sweep's own session and in its transaction. A plain query is answered
    with its tag alone ("SELECT 3")."""
    return int((await protocol.query(sql, None)).split()[-1])


async def there(protocol: Any, sql: str) -> bool:
    return await counted(protocol, sql) > 0


class Scene:
    """Datasets 1 and 2 with samples, vectors and points; the partition of a deleted dataset, emptied by its deletion
    job; the sweep's pool; and a connection each for the request, for a holder of locks and for the looks."""

    request: Any
    holder: Any
    watcher: Any
    settings: Dict[str, str]  # of the sweep's sessions, and of the three with NO_WORKERS besides
    pool: Any = None
    partition: str
    without_it: Dict[str, List[Tuple]]  # the database (see `state`) before the deleted dataset was made

    def __init__(self, database: Any):
        self.database = database
        self.before: Any = None
        self.after: Any = None
        self.hear: Any = None  # called with the connection and each message of the server's while a statement runs
        self.sent: List[str] = []  # what went through `Passing`, in order
        self.limit: Optional[float] = None  # the seconds that asyncpg was given for the last of them
        self.unknown: List[str] = []  # the methods `Passing` wraps that asyncpg's object does not have
        self.pids: List[int] = []  # every session the sweep's pool ever had
        self.tasks: List[Any] = []
        self._looking = asyncio.Lock()

    async def open_pool(self, **more: str) -> None:
        """The pool that the sweep is given; again, with more settings, in place of the one before."""

        async def prepare(connection: Any) -> None:
            await init_connection(connection)
            self.pids.append(connection.get_server_pid())
            self.unknown = sorted(name for name in Passing.SENDS if not hasattr(connection._protocol, name))
            connection._protocol = Passing(self, connection)

        if self.pool is not None:
            self.pool.terminate()
        self.pool = await asyncpg.create_pool(
            os.environ['FRIDGE_TEST_POSTGRES_DSN'],
            min_size=1,
            max_size=3,
            init=prepare,
            server_settings={**self.settings, **more},
        )

    def task(self, coroutine: Any) -> Any:
        self.tasks.append(asyncio.ensure_future(coroutine))
        return self.tasks[-1]

    async def look(self, sql: str, *args: Any) -> List[Any]:
        async with self._looking:
            return await self.watcher.fetch(sql, *args)

    async def seen(self, sql: str, *args: Any, until: Any) -> Optional[Dict[str, Any]]:
        """The first row `sql` finds, looked for again and again until the task `until` has ended: None then."""
        while True:
            ended = until.done()
            rows = await self.look(sql, *args)
            if rows:
                return dict(rows[0])
            if ended:
                return None

    async def sweep(self) -> List[str]:
        return await dataset_deletion.sweep_partitions(self.pool)

    async def watched_sweep(self, before: Any = None, after: Any = None, idle: bool = False) -> List[str]:
        """A sweep with the hooks around what it sends; every test that leans on them runs it here. Hooks that stay
        silent see no fault either, so however the sweep ended this fails, unless they saw a BEGIN and a statement
        after it. A sweep that may leave everything as it is (`idle`) need not begin anything: any statement will do,
        and its test goes on to a sweep that is watched and does drop."""
        self.sent.clear()
        self.before, self.after = before, after
        try:
            return await self.sweep()
        finally:
            self.before = self.after = None
            seen = any(
                sql.upper().startswith('BEGIN') and not then.upper().startswith(('COMMIT', 'ROLLBACK'))
                for sql, then in zip(self.sent, self.sent[1:])
            )
            assert (seen or idle and self.sent) and not self.unknown, (
                'THE HOOKS DID NOT SEE THE SWEEP (nothing is said about the rule): no BEGIN with a statement after it, '
                'or a method they wrap is gone. The pinned asyncpg may have changed under this test (Passing.SENDS). '
                f'Gone: {self.unknown}; seen: {self.sent}'
            )

    async def held(self, pids: List[int]) -> Dict[str, FrozenSet[str]]:
        return {row['relname']: frozenset(row['modes']) for row in await self.look(HELD, pids)}

    async def attached(self) -> bool:
        return bool(await self.look(attached(self.partition)))

    async def state(self) -> Dict[str, List[Tuple]]:
        """The schema's tables, partitions, constraints and triggers, and the four tables' rows."""
        return {name: sorted((tuple(row) for row in await self.look(sql)), key=repr) for name, sql in CATALOG.items()}

    async def is_as(self, before: Dict[str, List[Tuple]]) -> None:
        now = await self.state()
        differs = {
            name: {
                'gone': [row for row in rows if row not in now[name]],
                'new': [row for row in now[name] if row not in rows],
            }
            for name, rows in before.items()
            if rows != now[name]
        }
        assert not differs, f'the database is not as it was: {differs}'

    async def drops(self, sweep: Any = None, but: Sequence[int] = ()) -> None:
        """Nobody is in the way now, and the partition goes. `sweep` is another way to sweep than the scene's own."""
        dropped = await dropped_by_the_sweep(sweep or self.sweep, self.database, self.partition, but)
        assert dropped == [self.partition], f'the sweep dropped {dropped}'
        assert not await self.look(f"SELECT 1 WHERE to_regclass('{self.partition}') IS NOT NULL")

    async def sweep_on_the_other_pool(self) -> List[str]:
        """The sweep gives its pool a second for a connection. A new one, in place of one that a test broke, can take
        longer on a slow machine; this pool has its connections."""
        return await dataset_deletion.sweep_partitions(self.database.pool)

    async def cleaned_up(self, dropped: List[str]) -> None:
        """What a sweep beside a request may leave: the partition dropped, or still there for the next one."""
        if not dropped:
            await self.drops()
        else:
            assert dropped == [self.partition], f'the sweep beside the request dropped {dropped}'


def attached(partition: str) -> str:
    return f"SELECT 1 FROM pg_inherits WHERE inhrelid = to_regclass('{partition}') AND NOT inhdetachpending"


def outcome(task: Any) -> str:
    if not task.done():
        return 'still running'
    if task.cancelled():
        return 'cancelled'
    return repr(task.exception() or task.result())


@asynccontextmanager
async def staged(database: Any) -> AsyncIterator[Scene]:
    scene = Scene(database)
    search_path = await database.fetchval('SHOW search_path')
    scene.settings = {'search_path': search_path, 'statement_timeout': '30000', **PLANNING}
    connections = []
    try:
        for _ in range(3):
            dsn = os.environ['FRIDGE_TEST_POSTGRES_DSN']
            connections.append(await asyncpg.connect(dsn, server_settings={**scene.settings, **NO_WORKERS}))
        scene.request, scene.holder, scene.watcher = connections
        await scene.open_pool()
        for dataset_id, count in ((1, 3), (2, 2)):
            ids = (await ingest([{}] * count, dataset_id=dataset_id, prefix=f'kept-{dataset_id}'))['ids']
            await add_vectors(database, dataset_id, ids)
            await add_points(database, ids[1:])  # the first one waits for its place on the map
        scene.without_it = await scene.state()
        # The fixture's datasets have explicit ids: the sequence starts past them.
        await database.execute("SELECT setval(pg_get_serial_sequence('datasets', 'id'), 10)")
        scene.partition = await deleted_dataset(database, 'gone', vectors=2)
        assert await scene.attached(), 'the deleted dataset left no partition for the sweep'
        yield scene
    finally:
        for task in scene.tasks:
            task.cancel()
        await asyncio.gather(*scene.tasks, return_exceptions=True)
        for connection in connections:
            connection.terminate()
        if scene.pool is not None:
            scene.pool.terminate()


async def deleted_dataset(database: Any, name: str, vectors: int) -> str:
    """The partition that a dataset with so many vectors leaves behind when its deletion job is done."""
    dataset_id = (await datasets.create_dataset(DatasetCreate(name=name), user=USER))['id']
    if vectors:
        ids = (await ingest([{}] * vectors, dataset_id=dataset_id, prefix=name))['ids']
        await add_vectors(database, dataset_id, ids)
        await add_points(database, ids[1:])
    await dataset_deletion.submit(database.pool, dataset_id, USER['id'])
    await finish(database)
    return f'embeddings_d{dataset_id}'


async def add_vectors(database: Any, dataset_id: int, ids: List[int]) -> None:
    await database.execute(
        "INSERT INTO embeddings (dataset_id, sample_id, field_name, vector) "
        "SELECT $1, id, 'clip', '[1,0]' FROM unnest($2::int[]) id",
        dataset_id,
        ids,
    )


async def add_points(database: Any, ids: List[int]) -> None:
    await database.execute(
        "INSERT INTO embedding_coordinates (sample_id, field_name, x, y) "
        "SELECT id, 'clip', 1, 2 FROM unnest($1::int[]) id",
        ids,
    )


def run(registry_database: Any, body: Any) -> None:
    async def scenario(database: Any) -> None:
        async with asyncio.timeout(CEILING_SECONDS), staged(database) as scene:
            await body(scene)

    registry_database(scenario)


def cannot_place(what: str) -> NoReturn:
    pytest.fail(f'COULD NOT PLACE THE ORDER (nothing is said about the rule): {what}; load {os.getloadavg()}')


# --- Rule 1: the sweep never makes another request fail -------------------------------------------------------------


async def beside_a_waiting_sweep(scene: Scene, first: str, second: str) -> Optional[Dict[str, Any]]:
    """The request runs `first`, the sweep comes and waits for it, the request runs `second` and commits. None when it
    could not be shown that `second` came while the sweep waited: all is as before then, the partition too."""
    request = scene.request
    transaction = request.transaction()
    await transaction.start()
    await request.execute(first)
    sweep = scene.task(scene.sweep())
    waits = (SWEEP_WAITS, scene.pids, request.get_server_pid())
    wait = await scene.seen(*waits, until=sweep)
    if wait is None:
        await transaction.rollback()
        assert await sweep == [], 'the sweep dropped the partition past a lock the request held'
        return None
    asked_at = time.monotonic()
    asked = scene.task(request.execute(second))
    behind = await scene.seen(WAITS_FOR_THE_SWEEP, scene.pids, request.get_server_pid(), until=asked)
    await asyncio.wait([asked])
    seconds = time.monotonic() - asked_at
    error = asked.exception()
    if error is not None:
        await transaction.rollback()
        await asyncio.wait([sweep])
        pytest.fail(
            f'RULE 1: the request failed beside the sweep: {type(error).__name__}: {error}\nIt had run {first!r}; the '
            f'sweep waited for {wait["mode"]} on {wait["relation"]}; it asked {second!r}. The sweep: {outcome(sweep)}',
        )
    if behind is None and wait not in [dict(row) for row in await scene.look(*waits)]:
        await transaction.rollback()
        assert await sweep == [], 'the sweep dropped the partition past a lock the request held'
        return None
    await transaction.commit()
    return {'dropped': await sweep, 'seconds': seconds, 'wait': wait, 'behind': behind}


@pytest.mark.parametrize(
    ('first', 'second'),
    [
        pytest.param(READ_SAMPLES, WRITE_SAMPLES, id='1-reads-samples-then-writes-samples'),
        pytest.param(WRITE_SAMPLES, WRITE_VECTORS, id='2-writes-samples-then-vectors'),
        pytest.param(WRITE_VECTORS, WRITE_SAMPLES, id='3-writes-vectors-then-samples'),
        pytest.param(READ_VECTORS, WRITE_SAMPLES, id='4-reads-vectors-then-writes-samples'),
        pytest.param(READ_POINTS, WRITE_POINTS, id='6-reads-points-then-writes-points'),
        # The fourth of the tables the rule names: as map placement uses it, and as the plainest read and write.
        pytest.param(TAKE_WAITING, WRITE_POINTS, id='7-takes-waiting-samples-then-writes-points'),
        pytest.param(READ_WAITING, WRITE_WAITING, id='8-reads-waiting-samples-then-removes-them'),
    ],
)
def test_rule_1_a_request_the_sweep_waits_for_goes_through(registry_database, request, first, second):
    async def body(scene):
        for number in rounds(TRIES):
            answer = await beside_a_waiting_sweep(scene, first, second)
            if answer is not None:
                break
        else:
            cannot_place(f'in {number} tries the second statement never came while the sweep waited for the request')
        print(f'\nG56 {request.node.callspec.id}: placed at try {number}, load {os.getloadavg()[0]:.1f}: {answer}')
        assert answer['seconds'] < LONGEST_WAIT_SECONDS, f'the request waited {answer["seconds"]:.1f} s for the sweep'
        assert (await scene.look(STORED[second]))[0][0], 'the request went through, and its write is not stored'
        await scene.cleaned_up(answer['dropped'])

    run(registry_database, body)


@pytest.mark.parametrize(
    'second',
    [
        pytest.param(WRITE_SAMPLES, id='5-samples'),
        pytest.param(WRITE_VECTORS, id='5-vectors'),
        pytest.param(WRITE_POINTS, id='5-points'),
    ],
)
def test_rule_1_a_request_that_holds_nothing_goes_through(registry_database, second):
    """The sweep has nothing to wait for here, so it is stopped by the test, once it has a lock on `samples`, until the
    request is seen waiting for it (or has written without waiting), and goes on with the request behind it."""

    async def body(scene):
        holds, go_on = asyncio.Event(), asyncio.Event()

        async def stop_with_locks(protocol, sql):
            held = await scene.held([protocol.get_server_pid()])
            if not holds.is_set() and held.get('samples', READING) != READING:
                holds.set()
                await go_on.wait()

        transaction = scene.request.transaction()
        await transaction.start()
        await scene.request.execute('SELECT 1')
        for _ in rounds(SWEEPS):
            sweep = scene.task(scene.watched_sweep(after=stop_with_locks))
            await asyncio.wait([sweep, scene.task(holds.wait())], return_when=asyncio.FIRST_COMPLETED)
            if holds.is_set():
                break
            assert await sweep == [], 'the sweep dropped the partition, and no look saw it hold `samples`'
        else:
            cannot_place('every sweep gave up before it had `samples`')
        asked = scene.task(scene.request.execute(second))
        await scene.seen(WAITS_FOR_THE_SWEEP, scene.pids, scene.request.get_server_pid(), until=asked)
        went_on_at = time.monotonic()
        go_on.set()
        await asyncio.wait([asked])
        seconds = time.monotonic() - went_on_at
        error = asked.exception()
        assert error is None, f'RULE 1: the request failed beside the sweep: {type(error).__name__}: {error}'
        await transaction.commit()
        assert seconds < LONGEST_WAIT_SECONDS, f'the request waited {seconds:.1f} s for the sweep'
        assert (await scene.look(STORED[second]))[0][0], 'the request went through, and its write is not stored'
        await scene.cleaned_up(await sweep)

    run(registry_database, body)


# --- Rule 2: every lock before any change ---------------------------------------------------------------------------


@dataclass
class Look:
    """What the sweep's session holds after a statement of its, by table; and what that session answers then."""

    sql: str
    transaction: int  # the first, the second it began
    held: Dict[str, FrozenSet[str]]
    attached: bool
    limited: bool

    def __str__(self) -> str:
        held = '; '.join(f'{table}: {named(modes)}' for table, modes in sorted(self.held.items()))
        return f'({self.transaction}) {self.sql} -> {held}'


def named(modes: FrozenSet[str]) -> str:
    return ' + '.join(sorted(modes))


def changes(held: Dict[str, FrozenSet[str]]) -> bool:
    """Whether one of the locks is more than a plain read takes."""
    return any(modes != READING for modes in held.values())


def blocks(modes: FrozenSet[str]) -> set:
    return set().union(*(BLOCKS[mode] for mode in modes))


def look_at_a_sweep(registry_database: Any, judge: Any) -> None:
    """Runs a sweep nobody is in the way of and looks after each of its statements that left it with locks on the
    schema's tables. `judge` gets the looks at the transaction that drops the partition, the place in them of the first
    statement that took more than a reader's lock, and the partition's name. A lock is kept until the transaction ends,
    so the last look is what the commit finds. A transaction before that one (section 2d's first) may lock the
    partition alone, under the same short limit."""

    async def body(scene):
        looks: List[Look] = []

        async def after(protocol, sql):
            held = await scene.held([protocol.get_server_pid()])
            if held:
                still_there = await there(protocol, attached(scene.partition))
                limited = await there(protocol, "SELECT 1 WHERE current_setting('lock_timeout') = '100ms'")
                transaction = sum(sent.upper().startswith('BEGIN') for sent in scene.sent)
                looks.append(Look(sql, transaction, held, still_there, limited))

        async def sweep():
            looks.clear()
            return await scene.watched_sweep(after=after)

        await scene.drops(sweep)
        print('\nG56 the locks after each statement of the sweep:', *looks, sep='\n  ')
        assert looks, 'the sweep dropped the partition, and no look after its statements saw a lock'
        for look in looks:
            if look.transaction != looks[-1].transaction and changes(look.held):
                more = {table for table, modes in look.held.items() if modes != READING} - {scene.partition}
                assert not more, f'RULE 2: before the transaction that drops the partition, {look.sql!r} locked {more}'
                assert look.limited, f'RULE 2: {look.sql!r} did not run under a lock_timeout of 100 ms'
        looks = [look for look in looks if look.transaction == looks[-1].transaction]
        first = next((place for place, look in enumerate(looks) if changes(look.held)), None)
        assert first is not None, 'the sweep dropped the partition, and no look saw it hold more than a reader does'
        judge(looks, first, scene.partition)

    run(registry_database, body)


def test_rule_2a_no_lock_is_raised_or_taken_after_the_first(registry_database):
    """A plain read of a table the sweep does not change (is the dataset there again?) may come later."""

    def judge(looks, first, partition):
        begun: Dict[str, FrozenSet[str]] = {}  # each table's locks when the sweep first held one on it
        faults = []
        for place, look in enumerate(looks):
            for table, modes in look.held.items():
                if table not in begun:
                    begun[table] = modes
                    if place > first and modes != READING:
                        faults.append(f'{table}: nothing at the start, {named(modes)} after {look.sql!r}')
                elif not blocks(modes) <= blocks(begun[table]):
                    faults.append(f'{table}: {named(begun[table])} first, {named(modes)} after {look.sql!r}')
        assert not faults, f'RULE 2: locks taken or raised after the first ({looks[first].sql!r}): {faults}'

    look_at_a_sweep(registry_database, judge)


def test_rule_2b_no_other_datasets_partition_is_locked(registry_database):
    def judge(looks, first, partition):
        others = {
            table: look.sql
            for look in looks
            for table in look.held
            if re.fullmatch(r'embeddings_d\d+', table) and table != partition
        }
        assert not others, f"RULE 2: the sweep of {partition} locked other datasets' partitions: {others}"

    look_at_a_sweep(registry_database, judge)


def test_rule_2b_a_sweep_gets_through_while_other_datasets_partitions_are_held(registry_database):
    """As an index build on one holds it, for as long as it runs; here with the strongest lock, so that a sweep that
    only reads one would wait as well."""

    async def body(scene):
        async with scene.holder.transaction():
            await scene.holder.execute('LOCK TABLE embeddings_d1, embeddings_d2 IN ACCESS EXCLUSIVE MODE')
            await scene.drops(but=[scene.holder.get_server_pid()])  # begun after the rows were deleted

    run(registry_database, body)


def test_rule_2c_the_first_lock_names_every_table_and_waits_no_longer_than_today(registry_database):
    def judge(looks, first, partition):
        missing = {*TABLES, partition} - set(looks[first].held)
        assert not missing, f'RULE 2: {looks[first].sql!r} left out {missing}'
        assert looks[first].limited, 'RULE 2: the locks were not asked for under a lock_timeout of 100 ms'

    look_at_a_sweep(registry_database, judge)


def test_rule_2d_nothing_is_changed_by_the_statement_that_takes_the_first_lock(registry_database):
    """Were the locks and the change one statement, no look could come between them, and 2a and 2c would say nothing."""

    def judge(looks, first, partition):
        assert looks[first].attached, (
            'RULE 2: the statement that took the first lock detached the partition as well.\n'
            f'After it: {looks[first]}\nAt the end: {looks[-1]}'
        )

    look_at_a_sweep(registry_database, judge)


@pytest.mark.parametrize('held', [*TABLES, 'its partition'])
def test_rule_2_a_sweep_that_does_not_get_a_lock_gives_up_and_changes_nothing(registry_database, held):
    """Any reader is in its way. The holder lets go only after the sweep has answered, so it always outlasts it."""

    async def body(scene):
        before = await scene.state()
        table = scene.partition if held == 'its partition' else held
        async with scene.holder.transaction():
            await scene.holder.execute(f'LOCK TABLE ONLY {table} IN ACCESS SHARE MODE')
            assert await scene.sweep() == []
            assert await scene.held(scene.pids) == {}, 'the sweep gave up and still holds locks'
            assert await scene.attached()
            await scene.is_as(before)
        await scene.drops()

    run(registry_database, body)


# --- Rule 5: what stays ---------------------------------------------------------------------------------------------


def test_rule_5_a_sweep_that_got_its_locks_leaves_the_database_as_if_the_dataset_had_never_been(registry_database):
    """The other datasets' partitions, keys, triggers, vectors, samples and points, against a state from before the
    deleted dataset was made."""

    async def body(scene):
        await scene.drops()
        await scene.is_as(scene.without_it)

    run(registry_database, body)


def test_rule_5_a_sweep_stopped_while_it_waits_leaves_the_partition_whole(registry_database):
    async def body(scene):
        before = await scene.state()
        async with scene.holder.transaction():
            await scene.holder.execute('LOCK TABLE samples IN ACCESS SHARE MODE')
            for number in rounds(TRIES):
                sweep = scene.task(scene.sweep())
                wait = await scene.seen(SWEEP_WAITS, scene.pids, scene.holder.get_server_pid(), until=sweep)
                sweep.cancel()
                await asyncio.wait([sweep])
                if wait is not None and sweep.cancelled():
                    break
            else:
                cannot_place(f'in {number} tries the sweep was never stopped while it waited')
            print(f'\nG56 stopped at try {number}, load {os.getloadavg()[0]:.1f}: {wait}')
            await scene.is_as(before)
        while await scene.held(scene.pids):  # its session may still be undoing what it did
            pass
        await scene.drops(scene.sweep_on_the_other_pool)

    run(registry_database, body)


def test_rule_5_a_sweep_that_dies_before_its_commit_leaves_the_partition_whole(registry_database):
    """Its session is ended when it is about to commit the drop. Had the partition been detached in a transaction of its
    own, it would be left detached, where no sweep finds it."""

    async def body(scene):
        before = await scene.state()
        ended: List[int] = []

        async def end_the_session(protocol, sql):
            if sql.upper().startswith(('COMMIT', 'END')) and not await there(
                protocol,
                f"SELECT 1 WHERE to_regclass('{scene.partition}') IS NOT NULL",
            ):
                ended.append(protocol.get_server_pid())
                assert (await scene.look('SELECT pg_terminate_backend($1, 20000)', ended[-1]))[0][0]

        for _ in rounds(SWEEPS):
            sweep = scene.task(scene.watched_sweep(before=end_the_session))
            await asyncio.wait([sweep])
            if isinstance(sweep.exception(), AssertionError):
                await sweep  # a check of this file's failed in it: that is not the end of the session
            if ended:
                break
            assert await sweep == [], 'the sweep dropped the partition, and was not seen at its commit'
        else:
            cannot_place('every sweep gave up before a commit with the partition dropped')
        assert await scene.attached(), f'the partition is not attached any more; the sweep: {outcome(sweep)}'
        await scene.is_as(before)
        assert sweep.exception() is not None or sweep.result() == [], 'the sweep says it dropped the partition'
        await scene.drops(scene.sweep_on_the_other_pool)

    run(registry_database, body)


# --- Section 2d: the vector indexes and the dead rows go before the shared locks ------------------------------------
# One orphan partition is swept in three steps: a small transaction that locks the partition alone, looks whether it has
# to stay and drops its vector indexes; a vacuum of its rows; the transaction with the shared locks. Under those the
# DETACH looks for map points that name the partition's vectors: where the database takes the partition for full it
# reads the points of every dataset for it, and where dead rows are left it reads those, with `samples` closed to all.
#
# How a state is made: the partition of a dataset that is gone gets its vectors in the role `replica`, where no key asks
# for their samples and no trigger runs; they are counted (ANALYZE), deleted and vacuumed by hand, or not. The server's
# own vacuum is switched off for the partition (autovacuum_enabled). Then the count and the size of the file are read
# from the catalog and compared with what the state should be, before the sweep: no test speaks of a state it had not.

PAGE = 8192
EIGHT_MB = 1024 * PAGE
# Enough points, on some 400 pages, that reading them all costs the planner more than looking up some tens of vectors
# and less than looking up some hundreds.
POINTS = 50_000
# Under the shared locks, of the points and of the partition alike. No vector is left, so there is none to look up in
# the points: none or two blocks were read where the count was right, by joins that start on one side before they find
# the other empty. The partition was vacuumed, and its file is empty: nothing of it is left to read.
A_FEW_BLOCKS = 4
SHORT_LIMIT_SECONDS = 0.25
BLOCKS_READ = 'pg_stat_get_xact_blocks_fetched({})'  # by the session, of a table


@dataclass
class Emptied:
    """How a deleted dataset's partition became empty, and what the catalog says of it when the sweep comes."""

    rows: int
    numbers: int  # in each vector: 450 lie in the row, four rows to a page
    left_at_the_count: Optional[int]  # rows not deleted yet when it was counted; None: never counted
    vacuumed: Optional[str]  # after the last row was deleted; None: not
    count: int
    large: bool  # a file of 8 MB and more
    cleared: bool = False  # what was deleted before the count was vacuumed away, and the rows left were the file's last


OLD_SNAPSHOT = 'beside an old snapshot, which is still there'
OLD_SNAPSHOT_ENDED = 'beside an old snapshot, which has ended'
BACKUP = 'beside a backup, which has gone'
STATES = [
    pytest.param(Emptied(0, 2, None, None, count=-1, large=False), id='never-filled'),
    pytest.param(Emptied(1, 2, 1, None, count=1, large=False), id='1-counted'),
    pytest.param(Emptied(55, 2, 55, None, count=55, large=False), id='55-counted'),
    pytest.param(Emptied(5_000, 450, 5_000, None, count=5_000, large=True), id='large-counted'),
    pytest.param(Emptied(5_000, 450, 5_000, 'alone', count=0, large=False), id='large-vacuumed'),
    pytest.param(Emptied(5_000, 450, 5_000, BACKUP, count=0, large=True), id='pages-left-by-a-backup'),
    pytest.param(Emptied(5_000, 450, 5_000, OLD_SNAPSHOT_ENDED, count=0, large=True), id='rows-left-by-a-snapshot'),
    pytest.param(Emptied(5_000, 450, None, None, count=-1, large=True), id='large-never-counted'),
    # As long in the file as so many vectors of 512 numbers and more, which lie outside the row.
    pytest.param(Emptied(20_000, 2, 20_000, None, count=20_000, large=False), id='20000-counted'),
    pytest.param(Emptied(5_000, 450, 40, None, count=40, large=True), id='40-left-at-the-count'),
    # Dead rows on one page of some 190: under 2 %, where a plain vacuum leaves them for a later one, and the file as it
    # is. Of small rows, so that the indexes, which keep their size, are dearer to the planner than the whole file.
    pytest.param(Emptied(20_000, 2, 40, None, count=40, large=False, cleared=True), id='40-left-by-a-vacuum'),
]


async def make(scene: Scene, how: Emptied) -> str:
    """A partition in that state."""
    partition = await deleted_dataset(scene.database, 'emptied', vectors=0)
    dataset_id = partition.removeprefix('embeddings_d')
    by_hand = scene.request.execute
    await by_hand('SET session_replication_role = replica')
    await by_hand(f'ALTER TABLE {partition} SET (autovacuum_enabled = false)')
    await by_hand(
        f"""INSERT INTO embeddings (dataset_id, sample_id, field_name, vector)
            SELECT {dataset_id}, g, 'clip', array_fill(0.5::real, ARRAY[{how.numbers}])::vector
            FROM generate_series(1, {how.rows}) g""",
    )
    if how.cleared:
        assert how.left_at_the_count is not None
        await by_hand(f'DELETE FROM {partition} WHERE sample_id <= {how.rows - how.left_at_the_count}')
        for _ in rounds(1):
            await by_hand(f'VACUUM {partition}')
            clear = f"SELECT 1 FROM pg_class WHERE oid = '{partition}'::regclass AND relallvisible > 0.9 * relpages"
            if await scene.look(clear):
                break
        else:
            pytest.fail('THE STATE WAS NOT MADE (nothing is said about the rule): no vacuum cleared the first rows')
        # As the server does after its own vacuum. With these statistics the planner reads the whole file for 40 rows.
        await by_hand(f'ANALYZE {partition}')
    elif how.left_at_the_count is not None:
        await by_hand(f'DELETE FROM {partition} WHERE sample_id > {how.left_at_the_count}')
        await by_hand(f'ANALYZE {partition}')
    if how.vacuumed in (OLD_SNAPSHOT, OLD_SNAPSHOT_ENDED):
        # Of before the last rows were deleted, so no vacuum may take them away. It holds no table.
        await scene.holder.execute('BEGIN ISOLATION LEVEL REPEATABLE READ')
        await scene.holder.execute('SELECT 1')
    await by_hand(f'DELETE FROM {partition}')
    if how.vacuumed == BACKUP:
        # A reader: the vacuum counts and clears the pages, waits 5 s to give them back, and cannot.
        async with scene.holder.transaction():
            await scene.holder.execute(f'LOCK TABLE {partition} IN ACCESS SHARE MODE')
            await by_hand(f'VACUUM {partition}')
    elif how.vacuumed is not None:
        await by_hand(f'VACUUM {partition}')
    if how.vacuumed == OLD_SNAPSHOT_ENDED:
        await scene.holder.execute('ROLLBACK')
    for _ in rounds(1):
        count, size = await count_and_size(scene, partition)
        if how.vacuumed != 'alone' or not size:
            break
        # Another session's snapshot of a moment (the server counting some table) keeps dead rows for the next vacuum.
        await by_hand(f'VACUUM {partition}')
    assert count == how.count and (size >= EIGHT_MB) == how.large and not (how.vacuumed == 'alone' and size), (
        f'THE STATE WAS NOT MADE (nothing is said about the rule): {count:.0f} rows counted in {size} bytes; {how}'
    )
    return partition


async def count_and_size(scene: Scene, partition: str) -> Tuple[float, int]:
    [row] = await scene.look(
        f"SELECT reltuples::float8, pg_relation_size(oid) FROM pg_class WHERE oid = '{partition}'::regclass",
    )
    return row[0], row[1]


async def add_many_points(scene: Scene) -> int:
    """Points of another dataset, counted; the number of blocks they lie on. The server's own vacuum is kept off the
    table, where it would stand in the sweep's way."""
    for sql in (
        'SET session_replication_role = replica',
        'ALTER TABLE embedding_coordinates SET (autovacuum_enabled = false)',
        f"""INSERT INTO embedding_coordinates (sample_id, field_name, dataset_id, x, y)
            SELECT 1000000 + g, 'clip', 1, g, g FROM generate_series(1, {POINTS}) g""",
        'ANALYZE embedding_coordinates',
    ):
        await scene.request.execute(sql)
    blocks = (await scene.look("SELECT pg_relation_size('embedding_coordinates')"))[0][0] // PAGE
    assert blocks > 50 * A_FEW_BLOCKS, f'{blocks} blocks of points are too few to tell a few from all of them'
    async with scene.request.transaction():
        counts = f"SELECT {BLOCKS_READ.format("'embedding_coordinates'::regclass")}"
        before = await scene.request.fetchval(counts)
        await scene.request.fetchval('SELECT sum(x) FROM embedding_coordinates')
        read = await scene.request.fetchval(counts) - before
    assert read >= blocks, f'THE BLOCKS WERE NOT COUNTED (nothing is said about the rule): {read} of {blocks} read'
    return blocks


async def read_there(protocol: Any, table: int) -> int:
    return await counted(protocol, f'SELECT 1 FROM generate_series(1, {BLOCKS_READ.format(table)})')


async def blocks_read(scene: Scene, partition: str) -> Tuple[List[str], int, int]:
    """A sweep's answer, and how many blocks of the points and of the partition it read in the transaction that drops
    the partition (the last it began)."""
    # By number: after the DROP the partition's name is gone.
    [tables] = await scene.look(f"SELECT 'embedding_coordinates'::regclass::oid, '{partition}'::regclass::oid")
    read: List[List[int]] = []

    async def after(protocol, sql):
        if sql.upper().startswith('BEGIN'):
            read.clear()
        if protocol.is_in_transaction():
            read.append([await read_there(protocol, table) for table in tables])

    dropped = await scene.watched_sweep(after=after)
    points, own = (max(numbers) - numbers[0] for numbers in zip(*read))
    return dropped, points, own


@pytest.mark.parametrize('how', STATES)
def test_section_2e_every_emptied_partition_goes_in_one_sweep_that_reads_next_to_nothing(registry_database, how):
    async def body(scene):
        await scene.drops()  # not this test's: out of the way
        blocks = await add_many_points(scene)
        partition, pages, points, own = '', 0, 0, 0

        async def build():
            nonlocal partition, pages
            partition = await make(scene, how)
            pages = (await count_and_size(scene, partition))[1] // PAGE
            return partition

        async def sweep():
            nonlocal points, own
            dropped, points, own = await blocks_read(scene, partition)
            return dropped

        await in_one_sweep(build, sweep, scene.database)
        said = (
            f'under its last locks the sweep read {points} of {blocks} blocks of points and {own} of {pages} of the '
            f'partition; {how}'
        )
        print(f'\nG56 {said}')
        assert points <= A_FEW_BLOCKS, f'SECTION 2d: the sweep read the points with the shared tables locked: {said}'
        assert own <= A_FEW_BLOCKS, f'SECTION 2d: the sweep read dead rows with the shared tables locked: {said}'

    run(registry_database, body)


def test_section_2e_two_orphans_go_in_one_sweep(registry_database):
    async def body(scene):
        await scene.drops()  # not this test's: out of the way

        async def build():
            return [await deleted_dataset(scene.database, name, vectors=2) for name in ('one', 'two')]

        await in_one_sweep(build, scene.sweep, scene.database)

    run(registry_database, body)


def notes_shared_locks(scene: Scene, locked: Dict[str, str]) -> Any:
    """A hook that notes each shared table the sweep locks, by more than a reader's lock, and which statement did."""

    async def after(protocol: Any, sql: str) -> None:
        for table, modes in (await scene.held([protocol.get_server_pid()])).items():
            if table in TABLES and modes != READING:
                locked.setdefault(table, sql)

    return after


@pytest.mark.parametrize(
    'how',
    [
        pytest.param(Emptied(5_000, 450, 5_000, OLD_SNAPSHOT, count=0, large=True), id='large'),
        pytest.param(Emptied(55, 2, 55, OLD_SNAPSHOT, count=0, large=False), id='55-rows'),
    ],
)
def test_section_2e_beside_an_old_snapshot_no_sweep_locks_a_shared_table(registry_database, how):
    """A long read that never touched `embeddings` holds no lock on the partition (a backup does, and stops the first
    step), but no vacuum may take away the rows it could still ask for. Under the shared locks a sweep would read them
    all, with `samples` closed to everybody, so it leaves the partition until the read has ended: a small one too."""

    async def body(scene):
        await scene.drops()  # not this test's: out of the way
        scene.partition = await make(scene, how)
        pages = (await count_and_size(scene, scene.partition))[1]
        for number in range(1, 4):
            locked: Dict[str, str] = {}
            dropped = await scene.watched_sweep(after=notes_shared_locks(scene, locked), idle=True)
            asked = [sql for sql in scene.sent if ASKS_FOR_THEM.search(sql)]
            assert not locked and not asked, (
                f'SECTION 2e: beside an old snapshot sweep {number} locked {locked} and asked for {asked}; it dropped '
                f'{dropped}'
            )
            assert dropped == [] and await scene.attached()
        assert (await count_and_size(scene, scene.partition))[1] == pages > 0, 'THE STATE DID NOT LAST: no page is left'
        await scene.holder.execute('ROLLBACK')
        sweeps = 0

        async def sweep():
            nonlocal sweeps
            sweeps += 1
            return await scene.watched_sweep()

        await scene.drops(sweep)
        print(f'\nG56 the snapshot has ended, and sweep {sweeps} after it dropped the partition')

    run(registry_database, body)


@pytest.mark.parametrize(
    'mode',
    [
        pytest.param('SHARE UPDATE EXCLUSIVE', id='its-vacuum-is-skipped'),
        pytest.param('ACCESS SHARE', id='its-vacuum-cannot-give-the-pages-back'),
    ],
)
def test_section_2e_a_session_that_comes_between_the_steps_leaves_it_to_the_next_sweep(registry_database, mode):
    """Another vacuum, or a reader, takes the partition when the first step has let go of it. The sweep's own vacuum is
    then skipped, or waits some seconds for the pages and is cut or gives up. Pages are left either way."""

    async def body(scene):
        await scene.drops()  # not this test's: out of the way
        scene.partition = await make(scene, Emptied(55, 2, 55, None, count=55, large=False))
        locked: Dict[str, str] = {}
        came: List[str] = []

        async def before(protocol, sql):
            if not came and (re.search(r'\bVACUUM\b', sql, re.IGNORECASE) or ASKS_FOR_THEM.search(sql)):
                await scene.holder.execute('BEGIN')
                await scene.holder.execute(f'LOCK TABLE {scene.partition} IN {mode} MODE')
                came.append(sql)

        for _ in rounds(SWEEPS):
            dropped = await scene.watched_sweep(before, notes_shared_locks(scene, locked))
            if came or dropped:
                break
        if not came:
            cannot_place(f'the sweep sent no vacuum and asked for no shared table; it dropped {dropped}')
        asked = [sql for sql in scene.sent if ASKS_FOR_THEM.search(sql)]
        assert not locked and not asked, (
            f'SECTION 2e: a session had the partition since {came}, and the sweep locked {locked} and asked for {asked}'
        )
        assert dropped == [] and await scene.attached()
        await scene.holder.execute('ROLLBACK')
        await scene.drops(scene.watched_sweep)

    run(registry_database, body)


@pytest.mark.parametrize('where', ['for-the-server', 'for-the-partition'])
def test_section_2e_where_truncation_is_turned_off_an_orphan_goes_all_the_same(registry_database, where):
    """The pages of an emptied table are then kept by a vacuum that does not say otherwise."""

    async def body(scene):
        await scene.drops()  # not this test's: out of the way
        scene.partition = await make(scene, Emptied(5_000, 450, 5_000, None, count=5_000, large=True))
        if where == 'for-the-server':
            await scene.open_pool(vacuum_truncate='off')
            assert await scene.pool.fetchval('SHOW vacuum_truncate') == 'off'
        else:
            await scene.request.execute(f'ALTER TABLE {scene.partition} SET (vacuum_truncate = false)')
        await scene.drops(scene.watched_sweep)

    run(registry_database, body)


def test_section_2e_the_sweeps_vacuum_takes_no_parallel_worker(registry_database):
    """With a worker the list of dead rows lies in the database's shared memory, and where little of that is left the
    vacuum fails and ends the whole sweep. From two indexes over 512 kB on a vacuum takes one unless it is told not to.

    By the server's own word: it says so to a session that asks for such messages (client_min_messages), and the sweep's
    sessions here do. That changes nothing the sweep sends, and holds however a sweep sees to it. First a plain vacuum
    of a partition like it shows that the server would take a worker here, and is heard; or fails for want of the
    memory, which says the same."""

    async def body(scene):
        await scene.drops()  # not this test's: out of the way
        many = Emptied(30_000, 2, 30_000, None, count=30_000, large=False)
        said: List[str] = []
        vacuums: List[str] = []

        def hear(connection, message):
            if 'parallel vacuum worker' in message.message:
                said.append(message.message)

        scene.partition = await make(scene, many)
        keys = await scene.look(
            f"SELECT pg_relation_size(indexrelid) FROM pg_index WHERE indrelid = '{scene.partition}'::regclass",
        )
        assert len(keys) == 2 and min(size for (size,) in keys) > 512 * 1024, (
            f'THE STATE WAS NOT MADE (nothing is said about the rule): indexes of {[size for (size,) in keys]} bytes'
        )
        listening = {'client_min_messages': 'debug2'}
        plain = await asyncpg.connect(
            os.environ['FRIDGE_TEST_POSTGRES_DSN'],
            server_settings={**scene.settings, **listening},
        )
        try:
            plain.add_log_listener(hear)
            await plain.execute(f'VACUUM {scene.partition}')
        except asyncpg.DiskFullError as error:
            said.append(str(error))
        finally:
            await plain.close()
        print(f'\nG56 a plain vacuum: {said}')
        assert said, 'THE STATE WAS NOT MADE (nothing is said about the rule): a plain vacuum took no worker either'
        await scene.drops()
        said.clear()

        await scene.open_pool(**listening)
        scene.partition = await make(scene, many)

        async def before(protocol, sql):
            if re.search(r'\bVACUUM\b', sql, re.IGNORECASE):
                vacuums.append(sql)

        async def sweep():
            scene.hear = hear
            try:
                return await scene.watched_sweep(before)
            finally:
                scene.hear = None

        await scene.drops(sweep)
        assert vacuums, 'SECTION 2d: the sweep sent no vacuum, so nothing cleared the dead rows before its last locks'
        assert not said, f'SECTION 2e: the vacuum of the sweep ({vacuums[-1]}) took a parallel worker: {said}'

    run(registry_database, body)


def test_section_2e_a_vacuum_that_finds_the_disk_or_the_memory_full_is_heard(registry_database):
    """The sweep does not take that for a partition that is busy. The error is raised in the vacuum's place."""

    async def body(scene):
        raised: List[str] = []

        async def before(protocol, sql):
            if re.search(r'\bVACUUM\b', sql, re.IGNORECASE):
                raised.append(sql)
                raise asyncpg.DiskFullError('could not resize shared memory segment: No space left on device')

        sweep = scene.task(scene.watched_sweep(before, idle=True))
        await asyncio.wait([sweep])
        assert raised, f'SECTION 2d: the sweep sent no vacuum; {outcome(sweep)}'
        assert isinstance(sweep.exception(), asyncpg.DiskFullError), (
            f'SECTION 2e: the vacuum ({raised[-1]}) found no room, and the sweep kept it to itself: {outcome(sweep)}'
        )
        await scene.drops(scene.sweep_on_the_other_pool)

    run(registry_database, body)


async def add_vector_index(scene: Scene, numbers: int = 2) -> str:
    """The index that a build makes of a field's vectors (index_jobs, without its CONCURRENTLY), on the partition."""
    dataset_id = int(scene.partition.removeprefix('embeddings_d'))
    name = index_jobs.ann_index_name(dataset_id, 'clip')
    await scene.request.execute(
        f'CREATE INDEX "{name}" ON "{scene.partition}" '
        f"USING hnsw ((vector::vector({numbers})) vector_cosine_ops) WHERE field_name = 'clip'",
    )
    return name


async def has_vector_index(scene: Scene, name: str) -> bool:
    return bool(
        await scene.look(
            f"""SELECT 1 FROM pg_index WHERE indexrelid = to_regclass('"{name}"') AND indisvalid
                AND indrelid = to_regclass('{scene.partition}')""",
        ),
    )


@pytest.mark.parametrize(
    'mode',
    [pytest.param('ACCESS SHARE', id='a-backup'), pytest.param('SHARE UPDATE EXCLUSIVE', id='a-vacuum')],
)
def test_section_2d_beside_a_session_that_holds_the_partition_the_sweep_touches_nothing(registry_database, mode):
    """As a backup and as the server's own vacuum hold it, for as long as they run."""

    async def body(scene):
        index = await add_vector_index(scene)
        before = await scene.state()
        locked: Set[str] = set()

        async def after(protocol, sql):
            locked.update(await scene.held([protocol.get_server_pid()]))

        async with scene.holder.transaction():
            await scene.holder.execute(f'LOCK TABLE {scene.partition} IN {mode} MODE')
            sweep = scene.task(scene.watched_sweep(after=after))
            while not sweep.done():  # what it holds while a statement of its waits, too
                locked.update(await scene.held(scene.pids))
            assert await sweep == []
            shared = sorted(locked & {*TABLES})
            assert not shared, f'SECTION 2d: the sweep did not get the partition, and had locked {shared}'
            # A look can miss a short wait, so also what it asked for.
            asked = [sql for sql in scene.sent if ASKS_FOR_THEM.search(sql)]
            assert not asked, f'SECTION 2d: the sweep did not get the partition, and went on to {asked}'
            assert await scene.held(scene.pids) == {}, 'the sweep gave up and still holds locks'
            assert await has_vector_index(scene, index), 'SECTION 2d: the sweep gave up, and the vector index is gone'
            await scene.is_as(before)
        await scene.drops()

    run(registry_database, body)


@pytest.mark.parametrize(
    'how',
    [
        pytest.param(Emptied(5_000, 450, 5_000, None, count=5_000, large=True), id='large-counted'),
        pytest.param(Emptied(20_000, 2, 40, None, count=40, large=False, cleared=True), id='40-left-by-a-vacuum'),
    ],
)
def test_section_2e_the_partition_is_not_read_while_it_alone_is_locked(registry_database, how):
    """Its lock keeps out everybody whose statement is planned for any dataset. The look for a vector reads all the
    dead rows, so it comes before that lock; under it the vector indexes are dropped, and the partition is not read."""

    async def body(scene):
        await scene.drops()  # not this test's: out of the way
        scene.partition = await make(scene, how)
        await add_vector_index(scene, how.numbers)
        table = (await scene.look(f"SELECT '{scene.partition}'::regclass::oid"))[0][0]
        alone: List[Tuple[str, int]] = []  # the statements that left it with that lock, and the blocks read so far

        async def after(protocol, sql):
            held = await scene.held([protocol.get_server_pid()])
            shared = any(held.get(name, READING) != READING for name in TABLES)
            if 'AccessExclusiveLock' in held.get(scene.partition, READING) and not shared:
                alone.append((sql, await read_there(protocol, table)))

        async def sweep():
            alone.clear()
            return await scene.watched_sweep(after=after)

        await scene.drops(sweep)
        print(f'\nG56 with the partition alone locked: {alone}')
        assert alone, 'SECTION 2e: the sweep has no step that locks the partition alone, to drop its vector index'
        assert len(alone) > 1, f'one look under that lock: nothing is said about what was read under it: {alone}'
        read = alone[-1][1] - alone[0][1]
        assert read == 0, f'SECTION 2e: with the partition locked the sweep read {read} blocks of it: {alone}'

    run(registry_database, body)


@pytest.mark.parametrize('when', ['before-the-first-looks', 'after-the-first-looks'])
@pytest.mark.parametrize('why', ['holds-a-vector', 'dataset-there-again'])
def test_section_2d_a_partition_that_has_to_stay_is_never_detached(registry_database, why, when):
    """A vector is stored, or a dataset with that id made, by another session: before the sweep's first looks (for the
    dataset: after the sweep has chosen the partition and before its first transaction), or just before the sweep asks
    for the first shared lock, when those looks have passed.

    Found at first, the partition keeps its vector index too, no shared table is locked for it, and one with a vector in
    it is not locked at all: whoever reads it never waits. Found under the shared locks, the index may have gone."""

    async def body(scene):
        index = await add_vector_index(scene)
        dataset_id = int(scene.partition.removeprefix('embeddings_d'))
        early, vector = when == 'before-the-first-looks', why == 'holds-a-vector'
        placed: List[Dict[str, List[Tuple]]] = []  # the database just after it was put there
        locked: Dict[str, str] = {}  # each table locked by more than a reader since then, and by which statement
        detached_by: List[str] = []

        async def put_it_there():
            if vector:
                await scene.holder.execute('SET session_replication_role = replica')  # no key asks for its sample
                await scene.holder.execute(
                    f"""INSERT INTO embeddings (dataset_id, sample_id, field_name, vector)
                        VALUES ({dataset_id}, 0, 'clip', '[1,0]')""",
                )
            else:
                await scene.holder.execute(
                    f"""INSERT INTO datasets (id, name, is_global, everyone_level)
                        VALUES ({dataset_id}, 'again', TRUE, 3)""",
                )
            placed.append(await scene.state())

        async def before(protocol, sql):
            if not placed and (sql.upper().startswith('BEGIN') if early else ASKS_FOR_THEM.search(sql)):
                await put_it_there()

        async def after(protocol, sql):
            held = await scene.held([protocol.get_server_pid()])
            for table, modes in held.items():
                if placed and modes != READING:
                    locked.setdefault(table, sql)
            if not detached_by and not await there(protocol, attached(scene.partition)):
                detached_by.append(sql)

        if early and vector:
            await put_it_there()
        for _ in rounds(SWEEPS):
            dropped = await scene.watched_sweep(before, after, idle=early and vector)
            if placed or dropped:
                break
        if not placed:
            cannot_place(f'no sweep came to the place where it was to be put; the last dropped {dropped}')
        assert dropped == [], 'SECTION 2d: the sweep dropped a partition that had to stay'
        looked = any(scene.partition in sql for sql in scene.sent) if early and vector else scene.partition in locked
        if not looked:
            cannot_place(f'the sweep did not come to look at the partition: {scene.sent}')
        assert await scene.held(scene.pids) == {}, 'the sweep has ended and still holds locks'
        await scene.is_as(placed[0])
        assert not detached_by, f'SECTION 2d: detached by {detached_by[0]!r} before it was looked at, then put back'
        if early:
            assert await has_vector_index(scene, index), 'SECTION 2d: left in place, without its vector index'
            shared = {table: sql for table, sql in locked.items() if table in TABLES}
            assert not shared, f'SECTION 2d: the partition had to stay, and the sweep locked for it {shared}'
        if early and vector:
            assert not locked, f'SECTION 2e: a partition that still holds a vector was locked by {locked}'
        if vector:
            await scene.holder.execute(f'DELETE FROM {scene.partition}')
            await scene.drops(scene.watched_sweep)  # the vector was all that kept it

    run(registry_database, body)


def test_section_2d_each_statement_under_the_shared_locks_has_a_short_limit(registry_database):
    """The limits themselves, no clock: the time that asyncpg is given for the statement, or the session's
    statement_timeout. From the first statement sent with `samples` locked on; the COMMIT or ROLLBACK has none."""

    async def body(scene):
        holds: List[bool] = []
        under: List[str] = []
        too_long: Dict[str, Optional[float]] = {}

        async def before(protocol, sql):
            if not (holds and holds[-1]) or sql.upper().startswith(('COMMIT', 'ROLLBACK')):
                return
            limit = scene.limit
            under.append(sql)
            milliseconds = "SELECT 1 FROM pg_settings WHERE name = 'statement_timeout' AND setting::int BETWEEN 1 AND "
            if not (limit is not None and limit <= SHORT_LIMIT_SECONDS) and not await there(
                protocol,
                milliseconds + str(int(SHORT_LIMIT_SECONDS * 1000)),
            ):
                too_long[sql] = limit

        async def after(protocol, sql):
            held = await scene.held([protocol.get_server_pid()])
            holds.append(held.get('samples', READING) != READING)

        async def sweep():
            under.clear()
            return await scene.watched_sweep(before, after)

        await scene.drops(sweep)
        assert under, 'no statement was seen with `samples` locked: nothing is said about the limit'
        assert not too_long, (
            f'SECTION 2d: with `samples` closed to everybody these may take longer than {SHORT_LIMIT_SECONDS} s '
            f'(the seconds each was given; None: no limit seen): {too_long}'
        )

    run(registry_database, body)


def test_section_2d_a_sweep_leaves_no_limit_behind_on_its_connection(registry_database):
    """Three sweeps: one that does not get the partition, one that does not get `samples`, one with nobody in its way.
    The pool resets a connection when it comes back, which would hide a limit left behind: so the session is looked at
    just before that reset, and before each transaction that the sweep begins; and then the pool's next statement."""

    async def body(scene):
        looked: List[Tuple[str, int]] = []
        own = await scene.pool.fetchval('SHOW lock_timeout')

        async def before(protocol, sql):
            if 'RESET ALL' in sql.upper() or sql.upper().startswith('BEGIN'):
                limits = "SELECT 1 FROM pg_settings WHERE source = 'session' AND name LIKE '%timeout'"
                looked.append((sql, await counted(protocol, limits)))

        for table, mode in ((scene.partition, 'SHARE UPDATE EXCLUSIVE'), ('samples', 'ACCESS SHARE'), (None, None)):
            async with scene.holder.transaction():
                if table:
                    await scene.holder.execute(f'LOCK TABLE {table} IN {mode} MODE')
                dropped = await scene.watched_sweep(before=before)
                assert dropped == [] or table is None
            assert any('RESET ALL' in sql.upper() for sql, _ in looked), 'no RESET ALL was sent: nothing was looked at'
            left = [sql for sql, limits in looked if limits]
            assert not left, f'SECTION 2d: beside {table}, the sweep left a limit on its session before {left}'
            assert await scene.pool.fetchval('SHOW lock_timeout') == own
            looked.clear()

    run(registry_database, body)
