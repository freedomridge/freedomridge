"""The sweep drops every emptied partition of a deleted dataset, whatever the database last counted in it, and reads
next to nothing while everybody waits for it. The DETACH checks that no point of a map is left of the partition: for
that it reads the partition's dead rows, and while the planner takes the partition for full every dataset's points as
well. So the sweep vacuums the partition before it locks samples."""

import asyncio
import os
from typing import Any

import pytest

from backend import dataset_deletion
from backend.tests import test_field_registry_postgres
from backend.tests.partition_sweep_helpers import dropped_by_the_sweep, in_one_sweep
from backend.tests.test_field_registry_postgres import bulk_setup
from backend.tests.test_partition_sweep_locks_build import SweepPool

registry_database = test_field_registry_postgres.registry_database
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')

POINTS = 100_000  # another dataset's: reading them all is some 800 blocks
LOOK_UPS = 20  # What is read of empty tables and to plan: 2 blocks of the points were seen, 10 of the partition.
# What this transaction has read so far, in blocks: of the table of points, and of the partition with its indexes.
READ = """
    SELECT COALESCE(pg_stat_get_xact_blocks_fetched(to_regclass('embedding_coordinates')), 0),
           (SELECT COALESCE(sum(pg_stat_get_xact_blocks_fetched(relid)), 0)::bigint FROM (
               SELECT to_regclass($1)::oid AS relid
               UNION ALL SELECT indexrelid FROM pg_index WHERE indrelid = to_regclass($1)) parts)"""


async def bulk(database: Any, statement: str) -> None:
    """Rows in bulk, without the triggers and foreign keys a real writer goes through."""
    async with bulk_setup(database) as connection:
        await connection.execute('SET LOCAL session_replication_role = replica')
        await connection.execute(statement)


async def others_points(database: Any) -> None:
    await database.execute('ALTER TABLE embedding_coordinates SET (autovacuum_enabled = false)')
    await bulk(
        database,
        "INSERT INTO embedding_coordinates (sample_id, field_name, x, y, dataset_id) "
        f"SELECT g, 'clip', 0, 0, 2 FROM generate_series(1, {POINTS}) g",
    )
    await database.execute('ANALYZE embedding_coordinates')


async def filled(database: Any, dataset_id: int, rows: int, *, counted: bool = True) -> str:
    """The partition of a dataset that is gone, with vectors still in it. Counted: as autovacuum does after an upload.
    Nothing counts it by itself in a test."""
    name = f'embeddings_d{dataset_id}'
    await database.execute('SELECT create_embeddings_partition(current_schema()::text, $1)', dataset_id)
    await database.execute(f'ALTER TABLE {name} SET (autovacuum_enabled = false)')
    await bulk(
        database,
        "INSERT INTO embeddings (dataset_id, sample_id, field_name, vector) "
        f"SELECT {dataset_id}, g, 'clip', '[1,0]' FROM generate_series(1, {rows}) g",
    )
    if counted:
        await database.execute(f'ANALYZE {name}')
    return name


async def emptied(database: Any, dataset_id: int, rows: int, *, counted: bool = True) -> str:
    name = await filled(database, dataset_id, rows, counted=counted)
    await bulk(database, f'DELETE FROM {name}')
    return name


async def count_and_pages(database: Any, name: str) -> tuple[float, bool]:
    row = await database.fetchrow(
        'SELECT reltuples, pg_relation_size(oid) > 0 AS pages FROM pg_class WHERE oid = to_regclass($1)',
        name,
    )
    return row['reltuples'], row['pages']


async def until_empty(database: Any, name: str) -> None:
    """A vacuum leaves dead rows that some other session's snapshot may still see, an automatic ANALYZE's say: again,
    until that one is gone."""
    async with asyncio.timeout(60):
        while (await count_and_pages(database, name))[1]:
            await asyncio.sleep(0.05)
            await database.execute(f'VACUUM {name}')


async def sweep(database: Any, read: dict[str, tuple[int, int]]) -> list[str]:
    """One sweep of every partition there is to drop. `read` has afterwards, for each it detached, the blocks it read
    between the shared locks and the end of the DETACH: of the table of points, and of the partition."""
    read.clear()
    start = (0, 0)

    async def look(_: int, statement: str) -> None:
        nonlocal start
        if statement.startswith(('LOCK TABLE ONLY', 'ALTER TABLE')):
            name = statement.split('"')[1]
            points, own = await pool.connection.fetchrow(READ, name)
            if statement.startswith('LOCK'):
                start = (points, own)
            else:
                read[name] = (points - start[0], own - start[1])

    pool = SweepPool(database.pool, look=look)
    return await dataset_deletion.sweep_partitions(pool, limit=100)


def test_every_emptied_partition_goes_in_one_sweep_that_reads_next_to_nothing_under_its_locks(registry_database):
    async def scenario(database):
        await others_points(database)
        read: dict[str, tuple[int, int]] = {}

        async def one_in_each_state() -> list[str]:
            expected = {
                await emptied(database, 21, 0, counted=False): (-1, False),
                await emptied(database, 22, 55): (55, True),
                await emptied(database, 23, 20_000): (20_000, True),
                await emptied(database, 24, 120_000): (120_000, True),
                await emptied(database, 25, 120_000, counted=False): (-1, True),
            }
            vacuumed = await emptied(database, 26, 20_000)
            await until_empty(database, vacuumed)
            expected[vacuumed] = (0, False)
            last_ones = await filled(database, 27, 120_000)  # counted when only 40 were left, on the last page
            await bulk(database, f'DELETE FROM {last_ones} WHERE sample_id <= 119960')
            await database.execute(f'VACUUM {last_ones}')
            await bulk(database, f'DELETE FROM {last_ones}')
            expected[last_ones] = (40, True)
            assert {name: await count_and_pages(database, name) for name in expected} == expected, 'precondition'
            return list(expected)

        names = await in_one_sweep(one_in_each_state, lambda: sweep(database, read), database)
        assert list(read) == names
        assert max(blocks for both in read.values() for blocks in both) < LOOK_UPS, f'{read}'

    registry_database(scenario)


async def until_swept(database: Any, name: str) -> None:
    """By the next sweep, or the one after it where some other session's snapshot came between."""
    names = await dropped_by_the_sweep(
        lambda: dataset_deletion.sweep_partitions(SweepPool(database.pool)),
        database,
        name,
    )
    assert names == [name]


def test_beside_a_long_read_the_partition_waits_with_no_shared_table_locked(registry_database):
    """The vacuum can't take out rows the reader's snapshot may still see. Step 3 read them all, once a minute."""

    async def scenario(database):
        statements: list[str] = []

        async def look(_: int, statement: str) -> None:
            statements.append(statement.split()[0])

        async with database.pool.acquire() as reader, reader.transaction(isolation='repeatable_read'):
            await reader.fetchval('SELECT 1 FROM pg_class LIMIT 1')  # not a table of the app's
            name = await emptied(database, 21, 20_000)
            assert await dataset_deletion.sweep_partitions(SweepPool(database.pool, look=look)) == []
            assert statements == ['SET', 'LOCK', 'VACUUM']
            assert await count_and_pages(database, name) == (0, True)
        await until_swept(database, name)

    registry_database(scenario)


def test_a_partition_somebody_took_before_the_vacuum_waits_with_no_shared_table_locked(registry_database):
    """An automatic vacuum may start between the first step and the sweep's own, which is then skipped."""

    async def scenario(database):
        name = await emptied(database, 21, 20_000)
        statements: list[str] = []
        async with database.pool.acquire() as other, other.transaction():
            other_pid = other.get_server_pid()
            taking: Any = None

            async def look(pid: int, statement: str) -> None:
                nonlocal taking
                statements.append(statement.split()[0])
                if statement.startswith('LOCK'):  # its turn comes as the first step ends
                    taking = asyncio.create_task(other.execute(f'LOCK TABLE {name} IN SHARE UPDATE EXCLUSIVE MODE'))
                    async with asyncio.timeout(30):
                        while not await database.fetchval('SELECT $1 = ANY(pg_blocking_pids($2))', pid, other_pid):
                            await asyncio.sleep(0.01)

            assert await dataset_deletion.sweep_partitions(SweepPool(database.pool, look=look)) == []
            await taking
            assert statements == ['SET', 'LOCK', 'VACUUM']
            assert await count_and_pages(database, name) == (20_000, True)
        await until_swept(database, name)

    registry_database(scenario)


def test_a_partition_goes_where_the_installation_turned_truncation_off(registry_database):
    async def scenario(database):
        name = await emptied(database, 21, 20_000)
        await database.execute(f'ALTER TABLE {name} SET (vacuum_truncate = false)')
        await until_swept(database, name)

    registry_database(scenario)


def test_the_vacuum_needs_none_of_the_databases_shared_memory(registry_database):
    """A parallel one keeps the list of dead rows there. Where that memory is nearly full the vacuum fails, and with it
    the sweep, each minute. Two indexes as large as these are enough for a worker, unless the statement says no."""

    async def scenario(database):
        name = await emptied(database, 21, 60_000)
        large_enough = await database.fetchval(
            """SELECT count(*) FROM pg_index WHERE indrelid = to_regclass($1)
               AND pg_relation_size(indexrelid) >= pg_size_bytes(current_setting('min_parallel_index_scan_size'))""",
            name,
        )
        assert large_enough == 2, 'precondition'
        vacuums: list[str] = []
        said: list[str] = []

        def hear(_: Any, message: Any) -> None:
            said.append(message.message)

        async def look(_: int, statement: str) -> None:
            if statement.startswith('LOCK TABLE "'):  # the vacuum is next
                await pool.connection.execute('SET max_parallel_maintenance_workers = 2')
                await pool.connection.execute('SET client_min_messages = debug2')
                pool.connection.add_log_listener(hear)
            elif statement.startswith('VACUUM'):
                pool.connection.remove_log_listener(hear)
                vacuums.append(statement)

        pool = SweepPool(database.pool, look=look)
        await dropped_by_the_sweep(lambda: dataset_deletion.sweep_partitions(pool), database, name)
        assert all('PARALLEL 0' in statement for statement in vacuums) and vacuums, f'{vacuums}'
        assert [line for line in said if 'truncated' in line], f'precondition: heard what the vacuum said: {said}'
        assert [line for line in said if 'parallel vacuum worker' in line] == []

    registry_database(scenario)


def test_no_block_of_the_partition_is_read_while_it_alone_is_locked(registry_database):
    """The look for a vector left reads all its dead rows, so it comes before the lock."""

    async def scenario(database):
        name = await emptied(database, 21, 20_000)
        await database.execute(
            f'CREATE INDEX hnsw_emb_d21_clip ON {name} USING hnsw ((vector::vector(2)) vector_cosine_ops) '
            "WHERE field_name = 'clip'",
        )
        own_blocks = 'SELECT pg_stat_get_xact_blocks_fetched(to_regclass($1))'
        read: list[int] = []

        async def look(_: int, statement: str) -> None:
            if statement.startswith((f'LOCK TABLE "{name}"', 'DROP INDEX')):
                read.append(await pool.connection.fetchval(own_blocks, name))

        pool = SweepPool(database.pool, look=look)
        await dataset_deletion.sweep_partitions(pool)
        locked, index_gone = read
        assert index_gone == locked

    registry_database(scenario)
