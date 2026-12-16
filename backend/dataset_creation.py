"""What keeps a new dataset from being created, in words a user understands.

Creating a dataset attaches its vectors partition (create_embeddings_partition). The ATTACH needs SHARE ROW EXCLUSIVE
on samples, embedding_coordinates and embedding_projection_pending (their foreign keys) and SHARE UPDATE EXCLUSIVE on
the embeddings parent, each waited for at most 500 ms. Whoever holds a conflicting lock for longer refuses every
creation: an index build on samples (CREATE INDEX CONCURRENTLY holds its lock from start to end, also while it only
waits for older transactions), a VACUUM or ANALYZE of one of those tables (autovacuum too), or a transaction that wrote
to one of them and stays open. creation_blockers names them, for the create dialog (GET /api/datasets/creation) and for
the 503 of a creation that gave up.

It never reads a session's statement text: a statement can hold values, and another role's reads
"<insufficient privilege>". Reading (read_holders) and naming (classify) are apart, so the sentences can be tested on
stand-in rows (automatic cleanup can't be started on demand).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import asyncpg

# A plain transaction holding one of these locks (an ordinary write, another creation waiting for its own locks) is
# named only once it has been open this long: shorter ones end within the creation's own retry window
# (routers/datasets.py, _PARTITION_RETRY_SECONDS). Index builds and cleanups are named at once.
LONG_WRITE_SECONDS = 10

# The modes that refuse the ATTACH: those that conflict with SHARE ROW EXCLUSIVE on the tables its foreign keys tie it
# to (writers' RowExclusive among them), and with SHARE UPDATE EXCLUSIVE on the embeddings parent.
_FK_MODES = (
    'RowExclusiveLock',
    'ShareUpdateExclusiveLock',
    'ShareLock',
    'ShareRowExclusiveLock',
    'ExclusiveLock',
    'AccessExclusiveLock',
)
_PARENT_MODES = _FK_MODES[1:]
_FK_TABLES = ('samples', 'embedding_coordinates', 'embedding_projection_pending')

_TABLES = {
    'samples': 'the samples',
    'embedding_coordinates': 'the map coordinates',
    'embedding_projection_pending': 'the samples waiting for a map place',
    'embeddings': 'the vectors',
}

# Granted locks held by other sessions on the tables the ATTACH locks, in the schema the datasets table is in and in
# this database only (tests and other deployments may share the cluster). On `embeddings` only the parent relation
# counts: the ATTACH takes nothing on existing partitions, and the function locks ONLY the parent.
_HOLDERS = """
    SELECT l.pid, min(c.relname) AS relname, min(a.backend_type) AS backend_type,
           floor(extract(epoch FROM clock_timestamp()
                 - coalesce(min(a.xact_start), min(a.query_start), min(a.backend_start))))::int AS xact_seconds,
           floor(extract(epoch FROM clock_timestamp()
                 - coalesce(min(a.query_start), min(a.xact_start), min(a.backend_start))))::int AS query_seconds
    FROM pg_locks l
    JOIN pg_class c ON c.oid = l.relation
    LEFT JOIN pg_stat_activity a ON a.pid = l.pid
    WHERE l.granted AND l.locktype = 'relation' AND l.pid IS NOT NULL AND l.pid <> pg_backend_pid()
      AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
      AND c.relnamespace = (SELECT relnamespace FROM pg_class WHERE oid = to_regclass('datasets'))
      AND ((c.relname = ANY($1::text[]) AND l.mode = ANY($2::text[]))
           OR (c.relname = 'embeddings' AND l.mode = ANY($3::text[])))
    GROUP BY l.pid
    ORDER BY l.pid
"""
_INDEX_BUILDS = """
    SELECT pid, relid::regclass::text AS relname, phase,
           CASE WHEN index_relid <> 0 THEN (SELECT relname FROM pg_class WHERE oid = index_relid) END AS index_name,
           blocks_total, blocks_done, tuples_total, tuples_done
    FROM pg_stat_progress_create_index WHERE pid = ANY($1::int[])
"""
_VACUUMS = """
    SELECT pid, relid::regclass::text AS relname, heap_blks_total, heap_blks_scanned
    FROM pg_stat_progress_vacuum WHERE pid = ANY($1::int[])
"""
_ANALYZES = 'SELECT pid, relid::regclass::text AS relname FROM pg_stat_progress_analyze WHERE pid = ANY($1::int[])'
# The running jobs that hold the index build resource (index_jobs.INDEX_BUILD): a field build or an index restore names
# the index it builds (args.index_name), which ties a build in progress to its dataset and field.
_RUNNING_INDEX_JOBS = """
    SELECT j.args->>'index_name' AS index_name, coalesce(j.dataset_id, (j.args->>'dataset_id')::int) AS dataset_id,
           d.name AS dataset_name, coalesce(j.args->>'field_name', j.args->>'field') AS field
    FROM jobs j LEFT JOIN datasets d ON d.id = coalesce(j.dataset_id, (j.args->>'dataset_id')::int)
    WHERE j.state = 'running' AND j.resources->>'exclusive' = 'index_build' AND j.args ? 'index_name'
"""


def duration(seconds: int | None) -> str:
    """'45 s', '2 min', '1 h 5 min'."""
    seconds = max(0, int(seconds or 0))
    if seconds < 60:
        return f'{seconds} s'
    minutes = seconds // 60
    if minutes < 60:
        return f'{minutes} min'
    hours, minutes = divmod(minutes, 60)
    return f'{hours} h {minutes} min' if minutes else f'{hours} h'


def _fraction(done, total) -> float | None:
    if done is None or not total:
        return None
    return max(0.0, min(1.0, done / total))


def _table(relname: str | None) -> str:
    return _TABLES.get((relname or '').split('.')[-1].strip('"'), 'a table the dataset needs')


def _detail(running_seconds: int, progress: float | None) -> str:
    return ', '.join(([f'{round(progress * 100)}%'] if progress is not None else []) + [duration(running_seconds)])


async def read_holders(connection: asyncpg.Connection) -> dict[str, Any]:
    """The rows classify names: the lock holders and what the database says each is doing."""
    holders = [dict(row) for row in await connection.fetch(_HOLDERS, _FK_TABLES, _FK_MODES, _PARENT_MODES)]
    rows: dict[str, Any] = {'holders': holders, 'builds': {}, 'vacuums': {}, 'analyzes': {}, 'jobs': []}
    if holders:
        pids = [holder['pid'] for holder in holders]
        for key, query in (('builds', _INDEX_BUILDS), ('vacuums', _VACUUMS), ('analyzes', _ANALYZES)):
            rows[key] = {row['pid']: dict(row) for row in await connection.fetch(query, pids)}
        if rows['builds']:
            rows['jobs'] = [dict(row) for row in await connection.fetch(_RUNNING_INDEX_JOBS)]
    return rows


def classify(
    holders: list[dict],
    builds: dict[int, dict],
    vacuums: dict[int, dict],
    analyzes: dict[int, dict],
    jobs: list[dict],
) -> tuple[list[dict[str, Any]], int]:
    """The blockers, oldest first, and how many plain transactions were left out as younger than LONG_WRITE_SECONDS."""
    blockers, short = [], 0
    for holder in holders:
        # An index build or a cleanup runs in transactions of its own (a concurrent build, one per phase): its age is
        # its statement's. A plain transaction's is the transaction's.
        pid, running = holder['pid'], holder['query_seconds'] or 0
        blocker: dict[str, Any]
        if pid in builds:
            build = builds[pid]
            # A share only while it builds: in its waiting phases (for writers, for old snapshots) the counters are
            # an earlier phase's, and the build waits for other database work, which is what to say.
            phase = build.get('phase') or ''
            progress = None
            if phase.startswith('building index'):
                progress = _fraction(build['blocks_done'], build['blocks_total'])
                if progress is None:
                    progress = _fraction(build['tuples_done'], build['tuples_total'])
            waiting = phase.startswith('waiting')
            blocker = {'kind': 'index_build', 'running_seconds': running, 'progress': progress}
            # A dataset and field only for the index a running job says it builds; any other build (a list column's
            # GIN index, one started by hand) is named by its index.
            job = next((j for j in jobs if build['index_name'] and j['index_name'] == build['index_name']), None)
            if job is not None and job['dataset_name'] is not None:
                blocker['dataset_id'] = job['dataset_id']
                where = f"dataset '{job['dataset_name']}'"
                if job['field']:
                    blocker['field'] = job['field']
                    where += f", field '{job['field']}'"
            else:
                index = f" ({build['index_name']})" if build['index_name'] else ''
                where = f'{_table(build["relname"])}{index}'
            if waiting:
                state = f'waiting for other database work to finish, {duration(running)}'
            else:
                state = _detail(running, progress)
            blocker['description'] = f'An index is being built on {where} ({state}).'
        elif pid in vacuums or pid in analyzes or holder['backend_type'] == 'autovacuum worker':
            vacuum = vacuums.get(pid)
            progress = _fraction(vacuum['heap_blks_scanned'], vacuum['heap_blks_total']) if vacuum else None
            relname = (vacuum or analyzes.get(pid) or holder)['relname']
            if holder['backend_type'] == 'autovacuum worker':
                what = f"The database's automatic cleanup of {_table(relname)}"
            else:
                what = f'A database cleanup (VACUUM or ANALYZE) of {_table(relname)}'
            blocker = {
                'kind': 'cleanup',
                'running_seconds': running,
                'progress': progress,
                'description': f'{what} is running ({_detail(running, progress)}).',
            }
        elif (running := holder['xact_seconds'] or 0) < LONG_WRITE_SECONDS:
            short += 1
            continue
        else:
            blocker = {
                'kind': 'transaction',
                'running_seconds': running,
                'progress': None,
                'description': f'A database transaction has been open for {duration(running)}.',
            }
        blockers.append(blocker)
    blockers.sort(key=lambda blocker: -blocker['running_seconds'])  # oldest first (a stable sort keeps ties in order)
    return blockers, short


async def creation_blockers(connection: asyncpg.Connection) -> tuple[list[dict[str, Any]], int]:
    """What holds, longer than a write, a lock a new dataset needs (oldest first), and how many shorter transactions
    hold one right now."""
    return classify(**await read_holders(connection))


def blockers_message(blockers: list[dict[str, Any]]) -> str | None:
    """The blockers in one text for a person, or None when nothing blocks."""
    if not blockers:
        return None
    ending = f"A dataset can be created when {'it ends' if len(blockers) == 1 else 'they end'}."
    return ' '.join([b['description'] for b in blockers] + [ending])


def refusal_message(blockers: list[dict[str, Any]] | None, short: int, waited_seconds: float) -> str:
    """The 503's detail when a creation gave up: what holds the locks now, as far as it can be seen. Blockers None:
    the read of them failed."""
    if blockers is None:
        reason = f'The database was busy for {waited_seconds:g} s, and what held it couldn\'t be named.'
    elif blockers:
        return f"The dataset wasn't created. {blockers_message(blockers)}"
    elif short:
        writing = 'transaction is' if short == 1 else 'transactions are'
        reason = (
            f'The database was busy for {waited_seconds:g} s, and {short} {writing} writing to the tables a new '
            'dataset needs right now.'
        )
    else:
        reason = f'What held the database for {waited_seconds:g} s ended before it could be named.'
    return f"The dataset wasn't created. {reason} Try again."
