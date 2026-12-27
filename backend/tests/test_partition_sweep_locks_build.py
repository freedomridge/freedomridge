"""The clean-up of a deleted dataset's embeddings partition (dataset_deletion.sweep_partitions): with the partition
alone locked its vector indexes go, a VACUUM takes its dead rows out, and then every lock the DETACH and the DROP need
is taken in one statement before anything else, so that a request beside it waits for a moment at most and never
fails."""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from backend import dataset_deletion
from backend.tests import test_field_registry_postgres
from backend.tests.partition_sweep_helpers import size_of
from backend.tests.test_field_registry_postgres import ingest

registry_database = test_field_registry_postgres.registry_database
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')

GONE = 11
PARTITION = f'embeddings_d{GONE}'
VECTOR_INDEX = f'hnsw_emb_d{GONE}_clip'
TABLES = ('embeddings', PARTITION, 'embedding_coordinates', 'embedding_projection_pending', 'samples')
MODES = (
    'none',
    'AccessShareLock',
    'RowShareLock',
    'RowExclusiveLock',
    'ShareUpdateExclusiveLock',
    'ShareLock',
    'ShareRowExclusiveLock',
    'ExclusiveLock',
    'AccessExclusiveLock',
)
READ, STRONGEST = MODES.index('AccessShareLock'), MODES.index('AccessExclusiveLock')
LOCKS = """
    SELECT c.relname, l.mode, l.granted FROM pg_locks l JOIN pg_class c ON c.oid = l.relation
    WHERE l.pid = $1 AND c.relkind IN ('r', 'p') AND c.relnamespace::regnamespace::text NOT LIKE 'pg_%'"""
SAW_SAMPLES = 'SELECT count(*) FROM samples WHERE dataset_id = 1'
EDITS_SAMPLES = """UPDATE samples SET metadata = metadata || '{"edited": 1}' WHERE dataset_id = 1"""
SAW_POINTS = "SELECT count(x) FROM embedding_coordinates WHERE dataset_id = 1 AND field_name = 'clip'"
MOVES_POINTS = """
    INSERT INTO embedding_coordinates (sample_id, field_name, x, y, dataset_id)
    SELECT id, 'clip', 3, 4, 1 FROM samples WHERE dataset_id = 1
    ON CONFLICT (sample_id, field_name) DO UPDATE SET x = EXCLUDED.x, y = EXCLUDED.y"""
SAW_WAITING = 'SELECT count(*) FROM embedding_projection_pending WHERE dataset_id = 1'
TAKES_WAITING = 'DELETE FROM embedding_projection_pending WHERE dataset_id = 1'


class SweepPool:
    """The pool as sweep_partitions sees it. A patient one's sweep waits half a minute for a lock where the sweep gives
    up after 100 ms, so that a test on a slow machine sees it wait, or get what an autovacuum holds. `look(pid,
    statement)` is awaited after each statement it executes on `connection`."""

    def __init__(self, pool: Any, *, patient: bool = True, look: Any = None):
        self.pool, self.patient, self.look = pool, patient, look
        self.pid: Any = None
        self.connection: Any = None

    @asynccontextmanager
    async def acquire(self, **_: Any) -> AsyncIterator[Any]:
        async with self.pool.acquire() as connection:  # without the sweep's one second to get a connection in
            yield _SweepConnection(self, connection)


class _SweepConnection:
    def __init__(self, owner: SweepPool, connection: Any):
        self._owner, self._connection = owner, connection

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    async def execute(self, statement: str, **options: Any) -> Any:
        self._owner.connection, self._owner.pid = self._connection, self._connection.get_server_pid()
        if self._owner.patient and 'lock_timeout' in statement:
            await self._connection.execute(statement)
            await self._connection.execute("SET LOCAL lock_timeout = '30s'; SET LOCAL statement_timeout = '40s'")
        else:
            await self._connection.execute(statement, **{**options, **({'timeout': 60} if self._owner.patient else {})})
        if self._owner.look:
            await self._owner.look(self._owner.pid, statement)


async def a_deleted_dataset(database: Any) -> None:
    """Dataset 1 with samples on one map and waiting for a place on another, and the emptied partition of a dataset that
    is gone, with its search index. That partition never held a row, so it has no page, and no other session's snapshot
    (an automatic ANALYZE's, say) can make a sweep leave it to the next one: a test may ask one sweep for its name."""
    ids = (await ingest([{}] * 5))['ids']
    await database.execute(
        "INSERT INTO embeddings (dataset_id, sample_id, field_name, vector) "
        "SELECT 1, id, field, '[1,0]' FROM unnest($1::int[]) id, unnest('{clip,dino}'::text[]) field",
        ids,
    )
    await database.execute(
        "INSERT INTO embedding_coordinates (sample_id, field_name, x, y) "
        "SELECT id, 'clip', 1, 2 FROM unnest($1::int[]) id",
        ids,
    )
    await database.execute("INSERT INTO datasets (id, name) VALUES ($1, 'gone')", GONE)
    await database.execute(
        f'CREATE INDEX {VECTOR_INDEX} ON {PARTITION} USING hnsw ((vector::vector(2)) vector_cosine_ops) '
        "WHERE field_name = 'clip'",
    )
    await database.execute('DELETE FROM datasets WHERE id = $1', GONE)
    assert await size_of(database, PARTITION) == 0, 'precondition'


async def strongest_locks(database: Any, pid: int) -> dict[str, int]:
    """The tables this server process has locked, each with its strongest mode (its place in MODES)."""
    held: dict[str, int] = {}
    for row in await database.fetch(LOCKS, pid):
        if row['granted']:
            held[row['relname']] = max(held.get(row['relname'], 0), MODES.index(row['mode']))
    return held


async def locks_of_a_sweep(database: Any) -> list[list[tuple[str, dict[str, int]]]]:
    """Sweeps the partition away. Of its two transactions, each statement from the first lock on with the locks the
    sweep held after it, read by another session."""
    transactions: list[list[tuple[str, dict[str, int]]]] = []

    async def look(pid: int, statement: str) -> None:
        if 'lock_timeout' in statement:
            transactions.append([])
        elif not statement.startswith('VACUUM'):
            transactions[-1].append((statement, await strongest_locks(database, pid)))

    assert await dataset_deletion.sweep_partitions(SweepPool(database.pool, look=look)) == [PARTITION]
    ends = [transaction[-1][0] for transaction in transactions]
    assert ends == [f'DROP INDEX {VECTOR_INDEX}', f'DROP TABLE "{PARTITION}"'], f'precondition: saw {transactions}'
    return transactions


def assert_nothing_is_raised(locked: list[tuple[str, dict[str, int]]]) -> None:
    """Every table a later statement locked, the first had locked as strongly. A plain read's lock (ACCESS SHARE) may
    come later: it waits for nobody but another such clean-up or a schema change."""
    first = locked[0][1]
    raised: dict[str, str] = {}
    for statement, held in locked[1:]:
        for table, mode in held.items():
            if mode > max(first.get(table, 0), READ):
                was = MODES[first.get(table, 0)]
                raised.setdefault(table, f'{table}: {was} at first, {MODES[mode]} after {statement!r}')
    assert not raised, (
        'The sweep locks a table more strongly after its first lock than in it, so a request that holds this table '
        f'can fail with a deadlock. Name it in dataset_deletion._SWEEP_LOCK. {list(raised.values())}'
    )


async def waits_for(database: Any, pool: SweepPool, sweep: Any) -> str:
    """The table the sweep is seen to wait for."""
    async with asyncio.timeout(25):
        while not sweep.done():
            for row in await database.fetch(LOCKS, pool.pid) if pool.pid else []:
                if not row['granted']:
                    return row['relname']
            await asyncio.sleep(0.01)
    raise AssertionError(f'the sweep ended without waiting: {sweep.result()}')


async def attached(database: Any) -> list[tuple[str, ...]]:
    """The partitions of embeddings and every foreign key, trigger and index on the deleted dataset's, by name."""
    rows = await database.fetch(
        """SELECT 'partition' AS kind, inhrelid::regclass::text AS name FROM pg_inherits
           WHERE inhparent = to_regclass('embeddings')
           UNION ALL SELECT 'key', conrelid::regclass::text || ' ' || conname FROM pg_constraint
           WHERE contype = 'f' AND to_regclass($1) IN (conrelid, confrelid)
           UNION ALL SELECT 'trigger', tgname::text FROM pg_trigger WHERE tgrelid = to_regclass($1)
           UNION ALL SELECT 'index', indexrelid::regclass::text FROM pg_index WHERE indrelid = to_regclass($1)
           ORDER BY 1, 2""",
        PARTITION,
    )
    return [tuple(row) for row in rows]


def test_the_sweeps_first_lock_is_all_it_ever_holds(registry_database):
    """A foreign key added to embeddings, from or to it, makes the DETACH or the DROP lock one more table: this fails
    then, and names it."""

    async def scenario(database):
        await a_deleted_dataset(database)
        indexes, drop = await locks_of_a_sweep(database)
        assert_nothing_is_raised(drop)
        assert drop[0][1] == dict.fromkeys(TABLES, STRONGEST)
        # Not even a reader's lock on another dataset's vectors, at any moment.
        partitions = {table for _, held in drop for table in held if table.startswith('embeddings_d')}
        assert partitions == {PARTITION}
        # While the vector index goes, the partition is all that is locked. Whether its dataset is there is a read.
        for _, held in indexes:
            assert held.pop('datasets', READ) == READ
            assert held == {PARTITION: STRONGEST}

    registry_database(scenario)


@pytest.mark.parametrize(
    ('reads', 'writes'),
    [(SAW_SAMPLES, EDITS_SAMPLES), (SAW_POINTS, MOVES_POINTS), (SAW_WAITING, TAKES_WAITING)],
    ids=['samples', "a map's points", 'samples waiting for a place on a map'],
)
def test_a_request_that_has_read_and_now_writes_is_not_failed_by_the_sweep(registry_database, reads, writes):
    """The sweep held a weaker lock on the table by then and waited to raise it: PostgreSQL failed the request."""

    async def scenario(database):
        await a_deleted_dataset(database)
        pool = SweepPool(database.pool)
        async with database.pool.acquire() as request, request.transaction():
            assert await request.fetchval(reads) == 5
            sweep = asyncio.create_task(dataset_deletion.sweep_partitions(pool))
            await waits_for(database, pool, sweep)
            assert await request.execute(writes) in ('UPDATE 5', 'INSERT 0 5', 'DELETE 5')
        assert await sweep == [PARTITION]

    registry_database(scenario)


@pytest.mark.parametrize('table', ['embeddings', 'samples'])
def test_the_sweep_asks_for_embeddings_first_and_for_samples_last(registry_database, table):
    """While it waits for the first it holds nothing. While it waits for samples, which every request reads, it holds
    the rest, and nobody has waited behind it for samples until then."""

    async def scenario(database):
        await a_deleted_dataset(database)
        pool = SweepPool(database.pool)
        async with database.pool.acquire() as reader, reader.transaction():
            await reader.execute(f'LOCK TABLE ONLY {table} IN ACCESS SHARE MODE')
            sweep = asyncio.create_task(dataset_deletion.sweep_partitions(pool))
            assert await waits_for(database, pool, sweep) == table
            before = TABLES[: TABLES.index(table)]
            assert await strongest_locks(database, pool.pid) == dict.fromkeys(before, STRONGEST)
        assert await sweep == [PARTITION]

    registry_database(scenario)


@pytest.mark.parametrize('mode', ['SHARE UPDATE EXCLUSIVE', 'ACCESS SHARE'], ids=['a vacuum', 'a backup'])
def test_beside_whoever_holds_the_partition_the_sweep_gives_up_with_no_shared_table_locked(registry_database, mode):
    """Autovacuum has the partition for long where it has a search index to clean. The sweep locked embeddings and
    waited for the partition, once a minute."""

    async def scenario(database):
        await a_deleted_dataset(database)
        before = await attached(database)
        assert ('index', VECTOR_INDEX) in before
        pool = SweepPool(database.pool)
        async with database.pool.acquire() as holder, holder.transaction():
            await holder.execute(f'LOCK TABLE {PARTITION} IN {mode} MODE')
            assert await dataset_deletion.sweep_partitions(SweepPool(database.pool, patient=False)) == []
            assert await attached(database) == before
            sweep = asyncio.create_task(dataset_deletion.sweep_partitions(pool))
            assert await waits_for(database, pool, sweep) == PARTITION
            assert await strongest_locks(database, pool.pid) == {}
        assert await sweep == [PARTITION]

    registry_database(scenario)


async def dataset_again(database: Any) -> None:
    await database.execute("INSERT INTO datasets (id, name) VALUES ($1, 'again')", GONE)


async def vectors_without_a_dataset(database: Any) -> None:
    """Nothing the app does leaves them: the dataset's row alone goes, past every trigger and foreign key."""
    await dataset_again(database)
    [sample_id] = (await ingest([{}], dataset_id=GONE))['ids']
    await database.execute(
        "INSERT INTO embeddings (dataset_id, sample_id, field_name, vector) VALUES ($1, $2, 'clip', '[1,0]')",
        GONE,
        sample_id,
    )
    async with database.pool.acquire() as connection, connection.transaction():
        await connection.execute('SET LOCAL session_replication_role = replica')
        await connection.execute('DELETE FROM datasets WHERE id = $1', GONE)


def test_a_partition_that_holds_vectors_is_left_without_ever_being_locked(registry_database, caplog):
    """The look for them takes a reader's lock, so nobody else's reading or saving waits for it."""

    async def scenario(database):
        await a_deleted_dataset(database)
        await vectors_without_a_dataset(database)
        before = await attached(database)
        statements: list[str] = []

        async def look(_: int, statement: str) -> None:
            statements.append(statement)

        async with database.pool.acquire() as writer, writer.transaction():
            await writer.execute(f'LOCK TABLE {PARTITION} IN ROW EXCLUSIVE MODE')  # a save's lock on it
            pool = SweepPool(database.pool, patient=False, look=look)
            assert await dataset_deletion.sweep_partitions(pool) == []
        assert statements == []
        assert [line for line in caplog.messages if PARTITION in line] == [
            f'{PARTITION} outlived its dataset but still holds vectors; it was left in place',
        ]
        assert await attached(database) == before

    registry_database(scenario)


@pytest.mark.parametrize(
    ('comes', 'after', 'keeps_its_index'),
    [
        (dataset_again, ['SET'], True),
        (dataset_again, ['SET', 'LOCK', 'DROP', 'VACUUM'], False),
        (dataset_again, ['SET', 'LOCK', 'DROP', 'VACUUM', 'SET'], False),
        (vectors_without_a_dataset, ['SET', 'LOCK', 'DROP', 'VACUUM', 'SET'], False),
    ],
    ids=['a dataset, before the index goes', 'a dataset, after', 'a dataset, before the last locks', 'vectors'],
)
def test_what_comes_back_while_the_sweep_is_at_it_is_never_detached(registry_database, comes, after, keeps_its_index):
    """`after`: the statements the sweep has sent by then."""

    async def scenario(database):
        await a_deleted_dataset(database)
        before = await attached(database)
        statements: list[str] = []

        async def look(_: int, statement: str) -> None:
            statements.append(statement.split()[0])
            if statements == after:
                await comes(database)

        assert await dataset_deletion.sweep_partitions(SweepPool(database.pool, look=look)) == []
        whole = ['SET', 'LOCK', 'DROP', 'VACUUM', 'SET', 'LOCK']
        assert statements == (whole[:2] if keeps_its_index else whole)
        kept = [part for part in before if keeps_its_index or part != ('index', VECTOR_INDEX)]
        assert await attached(database) == kept

    registry_database(scenario)


class LimitedPool:
    """The pool as sweep_partitions sees it, for one that is over its limits: a statement that starts with `slow` takes
    nine seconds. `limits` has, for each statement, the server's limit on it and the caller's."""

    def __init__(self, pool: Any, slow: str):
        self.pool, self.slow = pool, slow
        self.limits: dict[str, tuple[str, float]] = {}

    @asynccontextmanager
    async def acquire(self, **_: Any) -> AsyncIterator[Any]:
        async with self.pool.acquire() as connection:
            yield _LimitedConnection(self, connection)


class _LimitedConnection:
    def __init__(self, owner: LimitedPool, connection: Any):
        self._owner, self._connection = owner, connection

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    async def execute(self, statement: str, **options: Any) -> Any:
        limit = await self._connection.fetchval('SHOW statement_timeout')
        self._owner.limits[' '.join(statement.split()[:3])] = (limit, options['timeout'])
        if statement.startswith(self._owner.slow):
            if limit != '250ms':
                raise TimeoutError  # the caller's, without the wait for it
            statement = 'SELECT pg_sleep(9)'
        return await self._connection.execute(statement, **options)


def test_every_statement_under_the_shared_locks_has_a_quarter_of_a_second(registry_database):
    """Nobody reads samples meanwhile. A DETACH that takes longer is given up, and the next sweep tries again."""

    async def scenario(database):
        await a_deleted_dataset(database)
        before = [part for part in await attached(database) if part != ('index', VECTOR_INDEX)]
        pool = LimitedPool(database.pool, 'ALTER TABLE')
        async with asyncio.timeout(60):
            while 'ALTER TABLE embeddings' not in pool.limits:  # a slow machine may need more than one try to get there
                assert await dataset_deletion.sweep_partitions(pool) == []
        assert pool.limits['LOCK TABLE ONLY'][0] == pool.limits['ALTER TABLE embeddings'][0] == '250ms'
        assert await attached(database) == before
        assert await dataset_deletion.sweep_partitions(SweepPool(database.pool)) == [PARTITION]

    registry_database(scenario)


def test_a_vacuum_that_takes_longer_than_five_seconds_is_given_up_with_nothing_locked(registry_database):
    async def scenario(database):
        await a_deleted_dataset(database)
        pool = LimitedPool(database.pool, 'VACUUM')
        assert await dataset_deletion.sweep_partitions(pool) == []
        assert pool.limits['VACUUM (SKIP_LOCKED, PROCESS_TOAST'][1] == 5
        assert 'LOCK TABLE ONLY' not in pool.limits
        assert await dataset_deletion.sweep_partitions(SweepPool(database.pool)) == [PARTITION]

    registry_database(scenario)


@pytest.mark.parametrize('goes', [True, False], ids=['it drops', 'it gives up'])
def test_the_sweep_leaves_no_limit_behind_on_its_connection(registry_database, goes):
    class OneConnection:
        def __init__(self, connection: Any):
            self.connection = connection

        @asynccontextmanager
        async def acquire(self, **_: Any) -> AsyncIterator[Any]:
            yield self.connection

    async def scenario(database):
        await a_deleted_dataset(database)
        async with database.pool.acquire() as connection, database.pool.acquire() as vacuum, vacuum.transaction():
            await connection.execute("SET lock_timeout = '7s'; SET statement_timeout = '8s'")
            if not goes:
                await vacuum.execute(f'LOCK TABLE {PARTITION} IN SHARE UPDATE EXCLUSIVE MODE')
            async with asyncio.timeout(60):
                while await dataset_deletion.sweep_partitions(OneConnection(connection)) != [PARTITION] and goes:
                    pass  # a slow machine may need more than one try
            assert (('partition', PARTITION) in await attached(database)) != goes
            assert await connection.fetchval('SHOW lock_timeout') == '7s'
            assert await connection.fetchval('SHOW statement_timeout') == '8s'

    registry_database(scenario)


@pytest.mark.parametrize('table', TABLES)
def test_a_sweep_that_gives_up_leaves_all_but_the_orphans_index_and_the_next_one_drops_it(registry_database, table):
    """Held on the partition itself, it is not even that far."""

    async def rows(database):
        return [
            await database.fetchval(f'SELECT count(*) FROM {name}')
            for name in ('samples', 'embeddings', 'embedding_coordinates', 'embedding_projection_pending', PARTITION)
        ]

    async def scenario(database):
        await a_deleted_dataset(database)
        before, held = await attached(database), await rows(database)
        assert held == [5, 10, 5, 5, 0] and ('index', VECTOR_INDEX) in before
        async with database.pool.acquire() as reader, reader.transaction():
            await reader.execute(f'LOCK TABLE ONLY {table} IN ACCESS SHARE MODE')
            assert await dataset_deletion.sweep_partitions(SweepPool(database.pool, patient=False)) == []
        kept = [part for part in before if table == PARTITION or part != ('index', VECTOR_INDEX)]
        assert await attached(database) == kept
        assert await rows(database) == held
        assert await dataset_deletion.sweep_partitions(SweepPool(database.pool)) == [PARTITION]

    registry_database(scenario)
