"""Delete a sealed dataset in fenced, bounded units, retaining its job and resume cursor."""

import asyncio
import logging
import time

import asyncpg
from fastapi import HTTPException

from . import job_queue
from .job_runner import StepResult
from .job_tasks import run_isolated

logger = logging.getLogger(__name__)

KIND = 'dataset_deletion'
BATCH_SIZE = 1000
BYTE_BUDGET = 8 * 1024 * 1024
POLICY = job_queue.JobPolicy(max_unit_seconds=30, max_failures=5, retry_seconds=2, max_retry_seconds=120)
BUSY = 'Dataset has an active operation; retry'
# Ingest, an index build or a background unit can hold the dataset for a moment. Admission waits
# that long, as main's synchronous delete did, before answering a retryable 409.
ADMISSION_WAIT_SECONDS = 5.0

# Remove fan-out before its parent. Every scope uses an existing leading-key index.
DATASET_TABLES = (
    ('embedding_viz_rank', ('dataset_id', 'field_name', 'sample_id')),
    ('duplicate_members', ('dataset_id', 'config', 'sample_id', 'key')),
    ('duplicate_pending', ('dataset_id', 'block_id', 'transaction_id')),
    ('duplicate_configs', ('dataset_id', 'config')),
    ('sample_dup_secondary', ('dataset_id', 'hash_config', 'sample_id')),
    ('concept_embedding_pending', ('dataset_id', 'field_name', 'block_id', 'transaction_id')),
    ('dataset_block_field_stats', ('dataset_id', 'block_id', 'part_id', 'field_name')),
    ('dataset_stats_parts', ('dataset_id', 'block_id', 'part_id')),
    ('dataset_stats_blocks', ('dataset_id', 'block_id')),
    ('dataset_stats_pending', ('dataset_id', 'block_id', 'transaction_id')),
    ('dataset_field_stats', ('dataset_id', 'field_name')),
    ('dataset_fields', ('dataset_id', 'field_name')),
    ('dataset_tags', ('dataset_id', 'field_name', 'tag')),
    ('embedding_viz_meta', ('dataset_id', 'field_name')),
    ('embedding_layouts', ('dataset_id', 'field_name')),
    ('views', ('id',)),
    # Skipped (SHARE_TABLES), but kept in their places: a deletion's checkpoint counts its place in this list.
    ('dataset_access', ('dataset_id', 'user_id')),
    ('dataset_group_access', ('dataset_id', 'group_id')),
    ('dataset_stats_state', ('dataset_id',)),
    # A followed dataset's change log, which a follower that has been away leaves large. The keys follow each
    # table's index on the dataset. The datasets trigger's own delete then finds nothing left.
    ('sample_block_changes', ('dataset_id', 'transaction_id', 'block_id')),
    ('vector_changes', ('dataset_id', 'transaction_id', 'id')),
    ('dataset_changes', ('dataset_id', 'transaction_id', 'id')),
    ('map_block_changes', ('dataset_id', 'transaction_id', 'field_name', 'block_id')),
    # A follower's copy held after its primary was restored: its matches with the primary (mirror_restores).
    ('mirror_restore_map', ('dataset_id', 'sample_id')),
    # The assistant's working views and value lists of the dataset (0038), last: a deletion that stopped in an earlier
    # release resumes at its place in this list. Any made after this pass go with the dataset's row (keys cascade).
    ('assistant_views', ('dataset_id', 'handle')),
    ('assistant_lists', ('dataset_id', 'handle')),
)
# A dataset's shares stay until its row goes, the deletion's last step, which takes them with it (their foreign keys
# cascade): until then whoever started a deletion that stopped can still open the dataset and resume it.
SHARE_TABLES = ('dataset_access', 'dataset_group_access')
CONCEPT_TABLES = (
    ('embedding_concept_scores', ('concept_id', 'sample_id')),
    ('concept_score_pending', ('concept_id', 'block_id', 'transaction_id')),
    ('concept_score_count_deltas', ('concept_id', 'transaction_id')),
)
SAMPLE_TABLES = (
    ('embedding_coordinates', ('sample_id', 'field_name')),
    ('embedding_projection_pending', ('sample_id', 'field_name')),
    # By dataset first, so each batch reads and deletes in the dataset's own partition (0021).
    ('embeddings', ('dataset_id', 'sample_id', 'field_name')),
    ('sample_hashes', ('sample_id', 'field_name')),
)


async def submit(pool, dataset_id, user_id, *, resume=False):
    deadline = time.monotonic() + ADMISSION_WAIT_SECONDS
    delay = 0.05
    while True:
        try:
            return await _submit(pool, dataset_id, user_id, resume=resume)
        except job_queue.QueueBusy:
            pass
        except HTTPException as error:
            if error.status_code != 409 or error.detail != BUSY:
                raise
        if time.monotonic() + delay > deadline:
            raise HTTPException(409, BUSY, headers={'Retry-After': '1'})
        await asyncio.sleep(delay)
        delay = min(delay * 2, 0.5)


async def _submit(pool, dataset_id, user_id, *, resume):
    async with job_queue._transaction(pool) as connection:
        # Do not queue behind ingest, an index build, or an old publication.
        for namespace in (20261016, 20261017):
            if not await connection.fetchval('SELECT pg_try_advisory_xact_lock($1,$2)', namespace, dataset_id):
                raise HTTPException(409, BUSY, headers={'Retry-After': '1'})
        # FOR UPDATE is part of the seal, not just admission serialization. PostgreSQL
        # marks the following UPDATE as a key update: old repeatable-read writers then
        # fail serialization at the guard's FOR KEY SHARE. A plain SELECT/UPDATE lets
        # those writers read the old deleting=FALSE row and commit through the seal.
        dataset = await connection.fetchrow(
            'SELECT deleting,deletion_job_id FROM datasets WHERE id=$1 FOR UPDATE NOWAIT',
            dataset_id,
        )
        if dataset is None:
            raise HTTPException(404, 'Dataset not found')
        if dataset['deleting']:
            job = await connection.fetchrow(
                f'SELECT {job_queue.JOB_COLUMNS} FROM {job_queue.JOB_TABLE} WHERE jobs.id=$1 FOR UPDATE OF jobs NOWAIT',
                dataset['deletion_job_id'],
            )
            if job is None:
                raise HTTPException(409, 'Dataset deletion job is missing')
            if resume and job['cancel_requested'] and job['state'] in ('queued', 'running'):
                raise HTTPException(409, 'Wait for cancellation to finish before resuming deletion')
            if resume and job['state'] in ('failed', 'cancelled'):
                await connection.execute(
                    """UPDATE jobs SET state='queued',error=NULL,failures=0,contentions=0,
                       lease_token=NULL,lease_expires_at=NULL,finished_at=NULL,
                       available_at=clock_timestamp(),updated_at=clock_timestamp() WHERE id=$1""",
                    job['id'],
                )
                await connection.execute('UPDATE job_controls SET cancel_requested=FALSE WHERE job_id=$1', job['id'])
                return {'job_id': str(job['id']), 'state': 'queued'}
            return {'job_id': str(job['id']), 'state': job['state']}
        if resume:
            raise HTTPException(409, 'Dataset deletion has not started')
        job = await job_queue.enqueue_job(connection, KIND, dataset_id=dataset_id, lane='user', created_by=user_id)
        # The default view goes with the seal: once sealed, the dataset row refuses the update its foreign key
        # makes when the view's row is removed, and the deletion failed there at every resume. A mirror's settings
        # are its primary's, so clearing its default view is allowed as its sync's changes are, for this
        # transaction and this dataset only.
        await connection.execute("SELECT set_config('fridge.mirror_sync', $1, TRUE)", str(dataset_id))
        await connection.execute(
            'UPDATE datasets SET deleting=TRUE,deletion_job_id=$2,default_view_id=NULL WHERE id=$1',
            dataset_id,
            job['id'],
        )
        # At most one owner a lane (job_queue.LANES), every lane cancelled. Unstarted followers are reaped by claim_job.
        await connection.execute(
            """UPDATE job_controls SET cancel_requested=TRUE WHERE job_id IN (
                   SELECT id FROM jobs WHERE dataset_id=$1 AND id<>$2
                     AND (state='running' OR (state='queued' AND started_at IS NOT NULL)))""",
            dataset_id,
            job['id'],
        )
        return {'job_id': str(job['id']), 'state': job['state']}


async def _rows(pool, query, *args):
    async with job_queue._transaction(pool) as connection:
        return await connection.fetch(query, *args)


def _bounded(rows):
    selected, size = [], 0
    for row in rows:
        if row['bytes'] > BYTE_BUDGET:
            raise ValueError(f"A single row exceeds the dataset deletion byte budget ({BYTE_BUDGET} bytes)")
        if size + row['bytes'] > BYTE_BUDGET:
            break
        selected.append(row['key'])
        size += row['bytes']
    return selected, size


async def _batch(pool, table, keys, where, args, size, checkpoint=None, scope=None):
    cursor = (checkpoint or {}).get('cursors', {}).get(table)
    if cursor and cursor['scope'] == scope:
        start = len(args) + 1
        where += (
            f" AND ({','.join('t.' + name for name in keys)})"
            f" > ({','.join('$' + str(start + index) for index in range(len(keys)))})"
        )
        args = [*args, *(cursor['key'][name] for name in keys)]
    key = ','.join(f"'{name}',t.{name}" for name in keys)
    rows = await _rows(
        pool,
        f"""SELECT jsonb_build_object({key}) AS key,pg_column_size(t)::bigint AS bytes
            FROM {table} t WHERE {where} ORDER BY {','.join('t.' + name for name in keys)} LIMIT ${len(args) + 1}""",
        *args,
        size,
    )
    return _bounded(rows)


def _delete_step(job, checkpoint, table, keys, rows, size, scope=None):
    next_checkpoint = {
        **checkpoint,
        'deleted_rows': checkpoint.get('deleted_rows', 0) + len(rows),
        'last_unit_rows': len(rows),
        'last_unit_bytes': size,
    }
    if rows:
        next_checkpoint['cursors'] = {
            **checkpoint.get('cursors', {}),
            table: {'scope': scope, 'key': rows[-1]},
        }

    async def publish(connection):
        await connection.execute("SELECT set_config('fridge.deletion_dataset',$1,TRUE)", str(job['dataset_id']))
        matches = ' AND '.join(f't.{key}=target.{key}' for key in keys)
        args = [rows]
        if 'dataset_id' in keys:
            # Named as a value too, so the delete is planned on the dataset's partition alone.
            matches += ' AND t.dataset_id=$2'
            args.append(job['dataset_id'])
        status = await connection.execute(
            f'DELETE FROM {table} t USING jsonb_populate_recordset(NULL::{table},$1::jsonb) target WHERE {matches}',
            *args,
        )
        if int(status.split()[-1]) != len(rows):
            raise job_queue.QueueContended('Deletion targets changed; remeasure this unit')

    return StepResult(
        checkpoint=next_checkpoint,
        done=next_checkpoint['deleted_rows'],
        message=f'Removing {table.replace("_", " ")}',
        publish=publish,
    )


async def _drop_index(pool, job):
    async with pool.acquire(timeout=1) as connection:

        async def drop():
            from .index_actions import _wait_for_backup
            from .index_jobs import TABLE_LOCK, try_lock, unlock

            if not await connection.fetchval('SELECT pg_try_advisory_lock(20261017,$1)', job['dataset_id']):
                raise job_queue.QueueContended('Waiting for the dataset index operation')
            # Like every concurrent index DDL on samples: never wait behind another one (index_jobs).
            if not await try_lock(connection, TABLE_LOCK, 'samples'):
                await connection.execute('SELECT pg_advisory_unlock(20261017,$1)', job['dataset_id'], timeout=1)
                raise job_queue.QueueContended('Waiting for another index build or removal on samples')
            try:
                valid = await connection.fetchval(
                    """SELECT 1 FROM jobs JOIN job_controls ON job_id=id
                       WHERE id=$1 AND lease_token=$2 AND lease_expires_at>clock_timestamp()
                         AND state='running' AND NOT cancel_requested""",
                    job['id'],
                    job['lease_token'],
                )
                if not valid:
                    raise job_queue.LeaseLost('Deletion lease was lost before index removal')
                index = await connection.fetchval(
                    """SELECT indexname FROM pg_indexes WHERE schemaname=current_schema()
                       AND tablename='samples' AND indexname ~ $1 ORDER BY indexname LIMIT 1""",
                    f'^idx_samples_meta_{job["dataset_id"]}_',
                )
                if index is None:
                    return False
                # A backup holds every table for the whole dump, which the drop would wait behind: as index removal
                # does (index_actions), wait for it without spending the failure budget.
                await _wait_for_backup(pool)
                await connection.execute("SET lock_timeout='100ms'; SET statement_timeout='5s'")
                quoted = index.replace('"', '""')
                try:
                    await connection.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{quoted}"', timeout=5)
                except asyncpg.LockNotAvailableError as error:
                    # The drop waits for every transaction holding samples (a long read, a map re-fit's export):
                    # contention, retried with backoff until they end, not a failure.
                    raise job_queue.QueueContended(
                        'Waiting for transactions on samples to end before removing the dataset index',
                    ) from error
                return True
            finally:
                if not connection.is_closed():
                    await unlock(connection, TABLE_LOCK, 'samples')
                    await connection.execute(
                        'SELECT pg_advisory_unlock(20261017,$1)',
                        job['dataset_id'],
                        timeout=1,
                    )
                    await connection.execute('RESET lock_timeout; RESET statement_timeout', timeout=1)

        return await run_isolated(
            drop(),
            name='Dataset index removal',
            timeout=8,
            on_error=lambda: job_queue._terminate_connection(connection),
        )


def handler(pool):
    async def measure(job):
        keys: tuple[str, ...]
        if job['kind'] != KIND or job['lane'] != 'user' or job['dataset_id'] is None:
            raise ValueError('Dataset deletion requires the user lane and a dataset')
        checkpoint = dict(job['checkpoint'])
        phase = checkpoint.get('phase', 'concepts')
        batch_size = max(1, checkpoint.get('batch_size', BATCH_SIZE) // (2 ** min(job['failures'], 10)))
        checkpoint['batch_size'] = batch_size
        dataset_id = job['dataset_id']
        target = await _rows(
            pool,
            'SELECT id FROM datasets WHERE id=$1 AND deleting AND deletion_job_id=$2',
            dataset_id,
            job['id'],
        )
        if not target:
            raise ValueError('This job does not own the dataset deletion')

        if phase in ('concepts', 'versions'):
            parent = 'embedding_concepts' if phase == 'concepts' else 'dataset_versions'
            parents = await _rows(
                pool,
                f'SELECT id FROM {parent} WHERE dataset_id=$1 ORDER BY name LIMIT 1',
                dataset_id,
            )
            if not parents:
                return StepResult(checkpoint={**checkpoint, 'phase': 'versions' if phase == 'concepts' else 'tables'})
            parent_id = parents[0]['id']
            children = CONCEPT_TABLES if phase == 'concepts' else (('version_snapshots', ('version_id', 'sample_id')),)
            for table, keys in children:
                field = 'concept_id' if phase == 'concepts' else 'version_id'
                rows, size = await _batch(
                    pool,
                    table,
                    keys,
                    f't.{field}=$1',
                    [parent_id],
                    batch_size,
                    checkpoint,
                    parent_id,
                )
                if rows:
                    return _delete_step(job, checkpoint, table, keys, rows, size, parent_id)
            rows, size = await _batch(pool, parent, ('id',), 't.id=$1', [parent_id], 1)
            return _delete_step(job, checkpoint, parent, ('id',), rows, size)

        if phase == 'tables':
            for table, keys in (
                ('bulk_job_targets', ('job_id', 'sample_id')),
                ('bulk_selection_pins', ('job_id', 'token')),
            ):
                rows, size = await _batch(
                    pool,
                    table,
                    keys,
                    't.job_id IN (SELECT id FROM jobs WHERE dataset_id=$1)',
                    [dataset_id],
                    batch_size,
                    checkpoint,
                )
                if rows:
                    return _delete_step(job, checkpoint, table, keys, rows, size)
            index = checkpoint.get('table', 0)
            if index == len(DATASET_TABLES):
                return StepResult(checkpoint={**checkpoint, 'phase': 'samples'})
            table, keys = DATASET_TABLES[index]
            if table not in SHARE_TABLES:
                rows, size = await _batch(pool, table, keys, 't.dataset_id=$1', [dataset_id], batch_size, checkpoint)
                if rows:
                    return _delete_step(job, checkpoint, table, keys, rows, size)
            return StepResult(checkpoint={**checkpoint, 'table': index + 1})

        if phase == 'samples':
            # Objects linked to an image go in a pass of their own first: the key would delete an image's objects, and
            # their vectors, with it (0030), past this unit's budgets. Each pass keeps its own cursors.
            objects_first = not checkpoint.get('children_done')
            scope: str | None = 'children' if objects_first else None
            sample_ids = checkpoint.get('sample_ids')
            if not sample_ids:
                rows, _ = await _batch(
                    pool,
                    'samples',
                    ('id',),
                    't.dataset_id=$1 AND t.parent_id IS NOT NULL' if objects_first else 't.dataset_id=$1',
                    [dataset_id],
                    batch_size,
                    checkpoint,
                    scope,
                )
                if not rows and objects_first:  # none left: the rest, in this unit
                    scope, checkpoint = None, {**checkpoint, 'children_done': True}
                    rows, _ = await _batch(
                        pool,
                        'samples',
                        ('id',),
                        't.dataset_id=$1',
                        [dataset_id],
                        batch_size,
                        checkpoint,
                    )
                if not rows:
                    return StepResult(checkpoint={**checkpoint, 'phase': 'indexes'})
                sample_ids = [row['id'] for row in rows]
                checkpoint['sample_ids'] = sample_ids
            for table, keys in SAMPLE_TABLES:
                where, args = 't.sample_id=ANY($1::int[])', [sample_ids]
                if 'dataset_id' in keys:
                    where, args = f'{where} AND t.dataset_id=$2', [sample_ids, dataset_id]
                rows, size = await _batch(pool, table, keys, where, args, batch_size, checkpoint, scope)
                if rows:
                    return _delete_step(job, checkpoint, table, keys, rows, size, scope)
            rows, size = await _batch(
                pool,
                'samples',
                ('id',),
                't.id=ANY($1::int[])',
                [sample_ids],
                batch_size,
                checkpoint,
                scope,
            )
            # A retry can shrink the sample batch; retain its remaining IDs until all are removed.
            if rows:
                return _delete_step(job, checkpoint, 'samples', ('id',), rows, size, scope)
            checkpoint.pop('sample_ids')
            return StepResult(checkpoint=checkpoint)

        if phase == 'indexes':
            if await _drop_index(pool, job):
                return StepResult(
                    checkpoint={**checkpoint, 'indexes': checkpoint.get('indexes', 0) + 1},
                    message='Removing dataset indexes',
                )

            async def finish(connection):
                await connection.execute("SELECT set_config('fridge.deletion_dataset',$1,TRUE)", str(dataset_id))
                await connection.execute(
                    'DELETE FROM datasets WHERE id=$1 AND deleting AND deletion_job_id=$2',
                    dataset_id,
                    job['id'],
                )

            return StepResult(
                checkpoint={**checkpoint, 'phase': 'finished'},
                finished=True,
                result={'message': f'Dataset {dataset_id} deleted successfully'},
                message='Dataset deleted',
                publish=finish,
            )
        raise ValueError(f'Unknown dataset deletion phase: {phase}')

    return measure


# A deleted dataset's embeddings partition, emptied by its deletion job, is dropped by this sweep beside the job
# service's other cleanups. Three steps:
#
# 1. Its vector indexes go: a vacuum would spend most of its time cleaning them, only for them to be dropped. First a
#    look for a vector left, with no lock but a reader's: over a second for 10 million dead rows, and not every request
#    keeps to its own dataset's partition. A vector changed whose sample is on the map locks them all, and so does an
#    index review: they would wait for an exclusive lock that long. A partition that holds vectors is left as it is.
#    Then the partition alone is locked, for milliseconds: whoever is at it (an automatic vacuum, a backup) keeps the
#    sweep out here, before it has stood in anyone's way. Between the two a vector can only come with its dataset (it
#    needs its sample, and that its dataset), so the dataset's row is what is asked under this lock. It guards the
#    index alone: step 3 asks both again before anything else goes.
# 2. A VACUUM takes the dead rows out. The DETACH checks that no coordinates and no pending rows point at the partition,
#    and reads the dead rows for it, twice, with samples locked: a quarter of a second for 2 million. While the planner
#    takes the partition for full it reads every dataset's points besides: half a second for 12 million. Vacuumed, the
#    partition is counted empty and there is nothing to read. PROCESS_TOAST FALSE: vectors stored outside their rows
#    go with the DROP. INDEX_CLEANUP ON: by itself a VACUUM that finds few dead rows (a last batch, after autovacuum had
#    the rest) leaves them, and with them every empty page and the old count. TRUNCATE ON: also where the installation
#    turned that off. PARALLEL 0: with two indexes over 512 kB a VACUUM takes a worker by itself and keeps the list of
#    dead rows in shared memory. Where that is nearly full (a container has 64 MB by default) it fails, and the whole
#    sweep with it. SKIP_LOCKED, as a VACUUM runs outside a transaction and has no limit of its own on its wait. It has
#    5 s, as the job service's cleanups run one after another; what it did until then stays done.
#    With a page left, step 3 would read under everyone's locks after all, so it waits for a sweep that leaves none:
#    beside a long read that began before the deletion (it need not touch embeddings; the VACUUM can't take out what its
#    snapshot may still see), or when somebody else had the partition just then. The size is asked, not the count: a
#    VACUUM that was skipped leaves an old count.
# 3. DETACH and DROP, which need ACCESS EXCLUSIVE on embeddings, on the partition and on every table a foreign key ties
#    to it: the coordinates and pending rows, which reference it, and samples, which it references. The sweep takes them
#    all, in that mode, before it does anything else. Never hold a weaker lock here and raise it later: the DETACH left
#    the sweep with SHARE ROW EXCLUSIVE on samples and the DROP asked for the rest, and a request that had read samples
#    and now wrote them then waited for the sweep as the sweep waited for it. PostgreSQL sees that as the request joins
#    the queue and fails it at once ("deadlock detected"), waiting for neither deadlock_timeout nor this side's
#    lock_timeout. A new foreign key to or from embeddings puts its table in this list
#    (test_partition_sweep_locks_build reads the locks and says so).
#    ONLY: without it the lock reaches every dataset's partition, and an index build on any of them keeps the sweep out.
#    samples last: every request reads it, so nobody waits for it while the sweep waits for the others.
#
# The limits of step 3 are short, since everyone waits for it: 100 ms a wait and 250 ms a statement. Both are the
# database's own, which ends a statement that reaches one and with it the locks, and SET LOCAL, so that they end with
# the transaction whatever the connection does next. The five waits of the LOCK are one statement, so 250 ms together. A
# sixth is the partition's own TOAST table (with its index), which the DROP takes and LOCK TABLE can't name: nothing
# weaker is held on it before, so nothing is raised there. Keep the waits together below deadlock_timeout (1 s): a
# request that holds one of the tables and waits for another looks for a deadlock once it has waited that long, and by
# then the sweep has given up.
#
# A sweep that gave up leaves the database as it found it, but for the orphan's own vector indexes and dead rows, which
# the first two steps may have taken. The next one tries again: a running backup, say, holds every table until it ends.
_SWEEP_LOCK = (
    'LOCK TABLE ONLY embeddings, "{partition}", embedding_coordinates, embedding_projection_pending, samples '
    'IN ACCESS EXCLUSIVE MODE'
)
_VECTOR_INDEXES = """
    SELECT i.indexrelid::regclass::text AS name FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
    JOIN pg_am am ON am.oid = c.relam WHERE i.indrelid = to_regclass($1) AND am.amname IN ('hnsw', 'ivfflat')"""
_ORPHAN_PARTITIONS = r"""
    SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
    WHERE i.inhparent = to_regclass('embeddings') AND c.relname ~ '^embeddings_d[0-9]+$'
      AND NOT EXISTS (SELECT 1 FROM datasets d WHERE c.relname = 'embeddings_d' || d.id)
    ORDER BY c.relname LIMIT $1"""


async def sweep_partitions(pool, limit=2):
    """Drop the empty embeddings partitions of datasets that are gone. Returns the names dropped."""
    async with pool.acquire(timeout=1) as connection:
        names = [row['relname'] for row in await connection.fetch(_ORPHAN_PARTITIONS, limit, timeout=5)]
    dropped = []
    for name in names:
        async with pool.acquire(timeout=1) as connection:
            try:
                if await _sweep_partition(connection, name):
                    dropped.append(name)
            except (
                asyncpg.LockNotAvailableError,
                asyncpg.QueryCanceledError,
                asyncio.TimeoutError,
                TimeoutError,
            ) as error:
                logger.info('%s is busy; the next sweep drops it: %s', name, error)
    return dropped


async def _sweep_partition(connection, name):
    if await _holds_vectors(connection, name):
        return False
    async with connection.transaction():
        await connection.execute("SET LOCAL lock_timeout = '100ms'", timeout=5)
        await connection.execute(f'LOCK TABLE "{name}" IN ACCESS EXCLUSIVE MODE', timeout=5)
        if await _has_dataset(connection, name):
            return False
        for index in await connection.fetch(_VECTOR_INDEXES, name, timeout=5):
            await connection.execute(f'DROP INDEX {index["name"]}', timeout=5)
    options = 'SKIP_LOCKED, PROCESS_TOAST FALSE, INDEX_CLEANUP ON, TRUNCATE ON, PARALLEL 0'
    await connection.execute(f'VACUUM ({options}) "{name}"', timeout=5)
    if await connection.fetchval('SELECT pg_relation_size(to_regclass($1))', name, timeout=5):
        logger.info('%s still has pages after its vacuum; the next sweep tries again', name)
        return False
    async with connection.transaction():
        await connection.execute("SET LOCAL lock_timeout = '100ms'; SET LOCAL statement_timeout = '250ms'", timeout=5)
        await connection.execute(_SWEEP_LOCK.format(partition=name), timeout=5)
        if await _has_dataset(connection, name) or await _holds_vectors(connection, name):
            return False
        await connection.execute(f'ALTER TABLE embeddings DETACH PARTITION "{name}"', timeout=5)
        await connection.execute(f'DROP TABLE "{name}"', timeout=5)
    return True


async def _has_dataset(connection, name):
    """A partition is made again for a dataset with its id (the trigger attaches one that's there)."""
    dataset_id = int(name.removeprefix('embeddings_d'))  # the query matches ^embeddings_d[0-9]+$
    return await connection.fetchval('SELECT 1 FROM datasets WHERE id = $1', dataset_id, timeout=5) is not None


async def _holds_vectors(connection, name):
    if await connection.fetchval(f'SELECT 1 FROM "{name}" LIMIT 1', timeout=5) is None:
        return False
    logger.warning('%s outlived its dataset but still holds vectors; it was left in place', name)
    return True
