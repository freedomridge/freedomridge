"""For tests that want the partition sweep (dataset_deletion.sweep_partitions) to drop a deleted dataset's partition.

The sweep drops an emptied partition only when its own vacuum has left it without a page. A vacuum may not take away
rows that somebody could still ask for: while any other session of the database has a snapshot, or an open transaction,
from before the rows were deleted, the partition waits for the next sweep. In a test database somebody can have one
without any test asking: the server's automatic ANALYZE of any other table, for as long as it runs. So a test that
sweeps once and wants the partition's name back is red now and then for no reason. Ask in one of these ways instead.
A session that is vacuuming another table is in nobody's way, and is not waited for: the server leaves it out when it
asks who could still want a row. The ANALYZE of a VACUUM (ANALYZE) counts, and so does a VACUUM FULL.

The partition is to go, and one sweep more does not matter:

    names = await dropped_by_the_sweep(lambda: dataset_deletion.sweep_partitions(database.pool), database, partition)
    assert names == [partition]

The test is about ONE sweep being enough. `build` makes the emptied partition, anew each time, and returns its name (or
the names of several); `sweep` sweeps once and returns what the sweep did:

    await in_one_sweep(build, lambda: dataset_deletion.sweep_partitions(database.pool), database)

The test sweeps by itself, and wants nobody in the way just then:

    await nobody_holds_old_rows(database)

`database` stands for anything with `fetch` and `execute` on the test's database (a Database, a pool, a connection),
not inside a transaction. A session of the test's own that keeps a transaction open meanwhile, begun after the rows were
deleted, is named in `but` by its pid. A test that keeps a reader from before asks for none of this.

Nothing here waits for ever: each wait has a ceiling, each repetition a bound, and what was seen is said at the end.
"""

import asyncio
import time
from typing import Any, Awaitable, Callable, List, Sequence, Union

# An ANALYZE of a table in a test database takes well under a second. This is for a loaded machine, and for somebody who
# never lets go: that one is named.
CEILING_SECONDS = 60
# Between the look and the sweep's vacuum lies a moment. That another ANALYZE begins in it is rare, and as good as
# impossible so many times in a row.
SWEEPS = 10
BUILDS = 5
# The shortest of the sweep's own limits: how long it waits for a lock. A sweep that leaves a partition without a page
# has met one of them, and then it took that long at least.
SHORTEST_LIMIT_SECONDS = 0.1

# pg_stat_progress_vacuum has a session for as long as it vacuums, not while it analyzes, and none for a VACUUM FULL. A
# parallel worker of a vacuum is left out with its leader.
HOLDERS = """SELECT pid, backend_type, application_name, state, backend_xid::text AS xid, backend_xmin::text AS xmin,
           left(query, 200) AS query
    FROM pg_stat_activity session
    WHERE datname = current_database() AND pid <> pg_backend_pid() AND NOT (pid = ANY($1::int[]))
      AND (backend_xmin IS NOT NULL OR backend_xid IS NOT NULL)
      AND NOT EXISTS (SELECT 1 FROM pg_stat_progress_vacuum vacuuming
                      WHERE vacuuming.pid = COALESCE(session.leader_pid, session.pid))"""


async def nobody_holds_old_rows(database: Any, but: Sequence[int] = ()) -> None:
    """Waits until no other session of the database has a snapshot or a transaction id, but for those that are only
    vacuuming. Fails at CEILING_SECONDS, naming those that still do."""
    until = time.monotonic() + CEILING_SECONDS
    while holders := await database.fetch(HOLDERS, list(but)):
        assert time.monotonic() < until, (
            f'for {CEILING_SECONDS} s a session held a snapshot or a transaction, so no vacuum may clear what was '
            f'deleted since: {[dict(row) for row in holders]}'
        )
        await asyncio.sleep(0.02)  # between two looks; what decides is the look


async def dropped_by_the_sweep(
    sweep: Callable[[], Awaitable[List[str]]],
    database: Any,
    partition: str,
    but: Sequence[int] = (),
) -> List[str]:
    """Sweeps until the partition goes, SWEEPS times at most, and returns what the last sweep dropped. A sweep may leave
    a partition that still has pages: somebody came between. One without a page has to go; the sweep can only have run
    into a limit of its own there (a lock, or a statement on a slow machine), so one that was quicker fails at once."""
    seen = []
    for number in range(1, SWEEPS + 1):
        await nobody_holds_old_rows(database, but)
        began = time.monotonic()
        names = await sweep()
        seconds = time.monotonic() - began
        if partition in names:
            return names
        size = await size_of(database, partition)
        seen.append(f'sweep {number} dropped {names} in {seconds:.3f} s and left {partition} with {size} bytes')
        assert size is not None, f'the partition is gone, and no sweep has said so: {seen}'
        assert size or seconds >= SHORTEST_LIMIT_SECONDS, f'left without a page and without a reason: {seen}'
    raise AssertionError(f'{SWEEPS} sweeps with nobody in their way have not dropped {partition}: {seen}')


async def in_one_sweep(
    build: Callable[[], Awaitable[Union[str, List[str]]]],
    sweep: Callable[[], Awaitable[List[str]]],
    database: Any,
    but: Sequence[int] = (),
) -> List[str]:
    """Builds what is to be swept and sweeps once; again from the start where that was not enough, BUILDS times at most.
    Fails if one sweep was never enough. Returns the names of the partitions that went in one."""
    seen = []
    for number in range(1, BUILDS + 1):
        built = await build()
        partitions = [built] if isinstance(built, str) else built
        await nobody_holds_old_rows(database, but)
        names = await sweep()
        left = {name: await size_of(database, name) for name in partitions if name not in names}
        if not left:
            return partitions
        seen.append(f'the sweep of build {number} dropped {names} and left, in bytes, {left}')
        assert None not in left.values(), f'a partition is gone, and no sweep has said so: {seen}'
        for name in left:  # by hand: the next sweep is for the next build alone
            await database.execute(f'ALTER TABLE embeddings DETACH PARTITION {name}')
            await database.execute(f'DROP TABLE {name}')
    raise AssertionError(f'one sweep was not enough in any of {BUILDS} builds: {seen}')


async def size_of(database: Any, partition: str) -> Any:
    """The bytes of the partition's own file; None if there is no such table."""
    return (await database.fetch('SELECT pg_relation_size(to_regclass($1::text)) AS size', partition))[0]['size']
