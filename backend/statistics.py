"""Finite, resumable statistics jobs with disposable committed-work tracking."""

import asyncio
import time
from typing import Any

import asyncpg

from . import field_kinds, job_queue, statistics_measure
from .field_registry import REQUEST_FULL_REFRESH, leftover_row_sql
from .job_runner import StepResult
from .label_fields import LABEL_CACHES, names_uncounted

KIND = 'statistics'
POLICY = job_queue.JobPolicy(max_unit_seconds=30, max_failures=3, retry_seconds=2, max_retry_seconds=120)
# A full refresh queued or running, whoever asked: it re-measures every block and publishes every cache.
FULL_REFRESH_ACTIVE = f"""SELECT {job_queue.JOB_COLUMNS} FROM {job_queue.JOB_TABLE}
    WHERE kind='{KIND}' AND dataset_id=$1 AND state IN ('queued','running')
      AND (barrier->>'full')::boolean AND NOT cancel_requested
    ORDER BY created_at,id LIMIT 1"""
# A field that a run leaves because the dataset's lifecycle gate was not free (_publish_field) waits for the next run,
# which comes by itself (publish_pending). The gate can be held for many minutes, by a map's re-rank for one, and each
# run goes over every field. So where nothing else asks for a run, the next one waits, from the end of the last, the
# seconds the last one's result holds under this name: the waits of a job put back for a row lock (POLICY: 2, 4, 8 ...
# to 120 s), one step further with each run that leaves a field, from the start again once a run has left none.
GATE_WAIT = 'gate_wait_seconds'


async def stale_fields(source, dataset_id):
    """Whether each field's statistics are behind the dataset's samples now, as a test of a field's name: a change the
    statistics haven't counted yet names the field, or a label list's field (dataset_stats_pending), or names no field,
    or the dataset's statistics were never counted whole or wait to be published (dataset_stats_state), or the field
    waits for a count with the lifecycle gate free (its row is marked), which says nothing of the others: the last run
    left a GATE_WAIT. One query; the pending changes are read as their distinct sets of names, which repeat."""
    rows = await source.fetch(
        f"""SELECT DISTINCT field_names FROM dataset_stats_pending WHERE dataset_id = $1
           UNION ALL
           SELECT ARRAY[field_name] FROM dataset_field_stats WHERE dataset_id = $1 AND sample_count IS NULL
           UNION ALL
           SELECT NULL::text[] FROM dataset_stats_state
           WHERE dataset_id = $1 AND (NOT initialized OR (publish_pending AND (
               SELECT last.result->>'{GATE_WAIT}' FROM jobs last
               WHERE last.dataset_id = $1 AND last.kind = '{KIND}' AND last.started_at IS NOT NULL
               ORDER BY last.created_at DESC, last.id DESC LIMIT 1) IS NULL))""",
        dataset_id,
    )
    everything = any(row['field_names'] is None for row in rows)
    names = {name for row in rows for name in row['field_names'] or ()}
    return lambda field: everything or field in names or statistics_measure.parent_field(field) in names


# The fields a run's barrier finds never counted (no statistics row, or one never counted: field_registry.field_stats'
# stats_pending), each with its definition (statistics_measure.DEFINITION_TOKEN), read with the barrier's snapshot. Such
# a field's write that made it so is in that snapshot, so the run measures it (_publish_field).
UNCOUNTED_AT_BARRIER = f"""(SELECT COALESCE(jsonb_object_agg(field_name, {statistics_measure.DEFINITION_TOKEN}), '{{}}')
    FROM dataset_fields definition WHERE dataset_id=$1 AND origin IN ('metadata','local') AND NOT EXISTS(
        SELECT 1 FROM dataset_field_stats counted WHERE counted.dataset_id=$1
          AND counted.field_name=definition.field_name AND counted.last_updated IS NOT NULL))"""


async def request_refresh(pool, dataset_id, *, created_by=None, force=False, unless_full_active=False):
    """unless_full_active: a full refresh already queued or running is returned instead, with no new request,
    checked under the enqueue's lock so callers arriving together get one job."""
    if force and not unless_full_active:
        async with job_queue._transaction(pool) as connection:
            await connection.execute(REQUEST_FULL_REFRESH, dataset_id)
    owner = 'system' if created_by is None else f'user:{created_by}'
    async with job_queue._transaction(pool) as connection:
        await connection.execute(
            'SELECT pg_advisory_xact_lock(hashtextextended($1,0))',
            f'statistics:{dataset_id}:{owner}',
        )
        if unless_full_active:
            active = await connection.fetchrow(FULL_REFRESH_ACTIVE + ' FOR UPDATE OF jobs', dataset_id)
            if active is not None:
                return dict(active)
            if force:
                await connection.execute(REQUEST_FULL_REFRESH, dataset_id)
        boundary = await connection.fetchrow(
            f"""SELECT txid_current_snapshot()::text AS snapshot, stats_full_requests,
                      GREATEST(COALESCE((SELECT max(id) FROM samples WHERE dataset_id=$1),0),
                        COALESCE((SELECT max(block_id)*4096+4095 FROM dataset_stats_blocks WHERE dataset_id=$1),0))
                        AS upper_id,
                      NOT COALESCE((SELECT initialized FROM dataset_stats_state WHERE dataset_id=$1),FALSE)
                        OR EXISTS(SELECT 1 FROM dataset_stats_pending WHERE dataset_id=$1 AND block_id=-1) AS full,
                      {UNCOUNTED_AT_BARRIER} AS uncounted
               FROM datasets WHERE id=$1 AND NOT deleting""",
            dataset_id,
        )
        if boundary is None:
            raise LookupError('Dataset not found')
        barrier = {**dict(boundary), 'full': boundary['full'] or force}
        existing = await connection.fetchrow(
            f"""SELECT {job_queue.JOB_COLUMNS} FROM {job_queue.JOB_TABLE}
                WHERE kind=$1 AND dataset_id=$2 AND dedupe_owner=$3
                  AND state='queued' AND started_at IS NULL AND NOT cancel_requested
                ORDER BY created_at,id LIMIT 1 FOR UPDATE OF jobs""",
            KIND,
            dataset_id,
            owner,
        )
        if existing:
            barrier['full'] |= existing['barrier']['full']
            barrier['upper_id'] = max(barrier['upper_id'], existing['barrier']['upper_id'])
            row = await connection.fetchrow(
                'UPDATE jobs SET barrier=$2,updated_at=clock_timestamp() WHERE id=$1 RETURNING *',
                existing['id'],
                barrier,
            )
            return {**dict(row), 'cancel_requested': False}
        return await job_queue.enqueue_job(
            connection,
            KIND,
            dataset_id=dataset_id,
            lane='maintenance',
            created_by=created_by,
            barrier=barrier,
            dedupe_key=f'statistics:{dataset_id}',
        )


async def schedule_statistics(pool, *, limit=10, created_by=None):
    # Work to be counted gets its run at once; a publication that waits for a free gate waits out GATE_WAIT first. The
    # dataset's last run holds that wait: one that failed or was cancelled holds none, since what it had counted is new.
    rows = await statistics_measure.read_rows(
        pool,
        f"""SELECT dataset.id FROM datasets dataset LEFT JOIN dataset_stats_state state ON state.dataset_id=dataset.id
           WHERE NOT dataset.deleting AND (NOT COALESCE(state.initialized,FALSE) OR EXISTS(
               SELECT 1 FROM dataset_stats_pending pending WHERE pending.dataset_id=dataset.id)
             OR (state.publish_pending AND COALESCE((
               SELECT last.finished_at+(last.result->>'{GATE_WAIT}')::float8*interval '1 second'<=clock_timestamp()
               FROM jobs last WHERE last.dataset_id=dataset.id AND last.kind=$1
               ORDER BY last.created_at DESC,last.id DESC LIMIT 1),TRUE)))
             AND NOT EXISTS(SELECT 1 FROM jobs WHERE dataset_id=dataset.id AND kind=$1
                 AND state IN ('queued','running'))
             AND NOT EXISTS(SELECT 1 FROM jobs WHERE dataset_id=dataset.id AND kind='statistics'
                 AND state='failed' AND finished_at>clock_timestamp()-interval '5 minutes')
           ORDER BY dataset.stats_last_updated NULLS FIRST,dataset.id LIMIT $2""",
        KIND,
        limit,
    )
    jobs = []
    for row in rows:
        try:
            jobs.append(await request_refresh(pool, row['id'], created_by=created_by))
        except (
            LookupError,
            job_queue.QueueBusy,
            asyncpg.ObjectNotInPrerequisiteStateError,
            asyncpg.LockNotAvailableError,
        ):
            continue
    return jobs


async def wait_for_refresh(pool, job_id, timeout=1800):
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Statistics are still queued or running; the job has not been cancelled')
        job = await statistics_measure._read_snapshot(
            pool,
            lambda connection: connection.fetchrow('SELECT state,result,error FROM jobs WHERE id=$1', job_id),
            timeout=min(5, remaining),
        )
        if job is None:
            raise LookupError('Statistics job no longer exists')
        if job['state'] == 'succeeded':
            return job['result']
        if job['state'] in ('failed', 'cancelled'):
            raise RuntimeError(f"Statistics job {job['state']}: {job['error'] or 'no result published'}")
        await asyncio.sleep(min(0.25, remaining))


async def _lifecycle(connection, dataset_id):
    if not await connection.fetchval('SELECT pg_try_advisory_xact_lock_shared(20261016,$1)', dataset_id):
        raise job_queue.QueueContended('Statistics publication is waiting for a field operation')


async def _next_block(pool, dataset_id, barrier, after):
    if barrier['full']:
        return await statistics_measure.read_value(
            pool,
            """SELECT min(block_id) FROM (
                 (SELECT id::bigint/4096 AS block_id FROM samples
                  WHERE dataset_id=$1 AND id >= $2 AND id <= $3 ORDER BY id LIMIT 1)
                 UNION ALL
                 (SELECT block_id FROM dataset_stats_blocks WHERE dataset_id=$1 AND block_id>$4
                  AND block_id <= $3::bigint/4096 ORDER BY block_id LIMIT 1)
                 UNION ALL
                 (SELECT block_id FROM dataset_stats_pending WHERE dataset_id=$1 AND block_id>$4
                  AND txid_visible_in_snapshot(transaction_id,$5::text::txid_snapshot)
                  ORDER BY block_id LIMIT 1)) candidates""",
            dataset_id,
            (after + 1) * statistics_measure.BLOCK_SIZE,
            barrier['upper_id'],
            after,
            barrier['snapshot'],
        )
    return await statistics_measure.read_value(
        pool,
        """SELECT block_id FROM dataset_stats_pending WHERE dataset_id=$1 AND block_id>$2
           AND txid_visible_in_snapshot(transaction_id,$3::text::txid_snapshot) ORDER BY block_id LIMIT 1""",
        dataset_id,
        after,
        barrier['snapshot'],
    )


async def _publish_part(connection, job, block_id, part_id, split_level, measured, first_snapshot):
    dataset_id = job['dataset_id']
    await _lifecycle(connection, dataset_id)
    current = {
        field['field_name']: field['token'] for field in await statistics_measure.definitions(connection, dataset_id)
    }
    await connection.execute(
        'DELETE FROM dataset_stats_parts WHERE dataset_id=$1 AND block_id=$2 AND part_id=$3',
        dataset_id,
        block_id,
        part_id,
    )
    await connection.execute(
        'INSERT INTO dataset_stats_parts VALUES ($1,$2,$3,$4,$5)',
        dataset_id,
        block_id,
        part_id,
        measured['snapshot'],
        measured['count'],
    )
    rows = [
        field
        for field in measured['fields']
        if field['definition_token'] == current.get(statistics_measure.parent_field(field['field_name'], current))
    ]
    if rows:
        await connection.executemany(
            """INSERT INTO dataset_block_field_stats
               (dataset_id,block_id,part_id,field_name,field_type,definition_token,sample_count,
                min_value,max_value,text_min,text_max,unique_values,values_complete)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)""",
            [
                (
                    dataset_id,
                    block_id,
                    part_id,
                    field['field_name'],
                    field['field_type'],
                    field['definition_token'],
                    field['sample_count'],
                    field['min_value'],
                    field['max_value'],
                    field['text_min'],
                    field['text_max'],
                    field['unique_values'],
                    field['values_complete'],
                )
                for field in rows
            ],
        )
    if part_id + 1 == 1 << split_level:
        await connection.execute(
            """DELETE FROM dataset_stats_pending WHERE dataset_id=$1 AND block_id=$2
               AND txid_visible_in_snapshot(transaction_id,$3::text::txid_snapshot)""",
            dataset_id,
            block_id,
            first_snapshot,
        )
    await connection.execute(
        """INSERT INTO dataset_stats_state(dataset_id,publish_pending) VALUES ($1,TRUE)
           ON CONFLICT (dataset_id) DO UPDATE SET publish_pending=TRUE""",
        dataset_id,
    )


async def _publish_field(connection, dataset_id, field, uncounted=None):
    """uncounted: the fields the run's barrier found never counted, with their definitions (UNCOUNTED_AT_BARRIER); None
    for a barrier without that record (one restore recovery rebuilt, or one taken before the record was kept), which
    publishes every field as before.

    Answers False where the field waits for a moment with the dataset's lifecycle gate free, so that one more run has to
    follow: its first count is for good only with the gate held alone (field_registry, the rules above
    empty_value_rows)."""
    await _lifecycle(connection, dataset_id)
    definition = await connection.fetchrow(
        f'SELECT {statistics_measure.DEFINITION_TOKEN} AS token, field_name, origin FROM dataset_fields '
        "WHERE dataset_id=$1 AND field_name=ANY($2::text[]) AND origin<>'system' "
        f'AND NOT {leftover_row_sql()} '  # as the measurement's definitions (statistics_measure)
        'ORDER BY (field_name=$3) DESC LIMIT 1',
        dataset_id,
        [field['field_name'], field.get('parent_field', statistics_measure.parent_field(field['field_name']))],
        field['field_name'],
    )
    token = definition['token'] if definition else None
    if token != field['definition_token']:
        return True
    # A writer holds the row to its commit: waited for as long as the queue's transaction waits for any lock (100 ms),
    # then this publication is put back. Tried once, it was put back beside a few uploads time after time, each time for
    # longer. No writer waits for anything held here meanwhile: the job's own row, and the gate shared.
    kept_row = 'SELECT *,xmin::text AS token FROM dataset_field_stats WHERE dataset_id=$1 AND field_name=$2 FOR UPDATE'
    cached = await connection.fetchrow(kept_row, dataset_id, field['field_name'])
    # An overlay record is believed whenever it holds a list, complete or not (label_fields): without one it is unmade.
    record = field['field_name'] in statistics_measure.INDEX_TYPES
    unmade = record and (cached is None or cached['unique_values'] is None)
    settled = True
    if field['defined'] and (cached is None or cached['sample_count'] is None or unmade):
        # A list without a row, or one whose row nobody has counted for good: a writer open since before the row has not
        # met it, and what it brings is seen nowhere yet. With the gate held alone every such writer has ended, and what
        # it wrote is read from here on. Tried, never waited for: writers would queue behind the wait. Busy, the field
        # is counted all the same, not complete, in a marked row; a record is left, since it would be believed.
        settled = await connection.fetchval('SELECT pg_try_advisory_xact_lock(20261016,$1)', dataset_id)
        if not settled and record:
            return False
        if cached is None and settled:
            cached = await connection.fetchrow(kept_row, dataset_id, field['field_name'])
            unmade = record and (cached is None or cached['unique_values'] is None)
    changed = (cached['token'] if cached else None) != field['cache_token']
    if changed and cached is None:
        return True
    if not field['defined']:
        if cached is not None and not changed and not await _waits_for_record(connection, dataset_id, field):
            await connection.execute('DELETE FROM dataset_field_stats WHERE id=$1', cached['id'])
        return True
    pending = await connection.fetchval(
        """SELECT EXISTS(SELECT 1 FROM dataset_stats_pending WHERE dataset_id=$1
           AND (field_names IS NULL OR field_names && $2::text[] OR $3))""",
        dataset_id,
        [field['field_name'], field.get('parent_field', statistics_measure.parent_field(field['field_name']))],
        field['field_name'] in statistics_measure.INDEX_TYPES,
    )
    # A field shown as "Statistics pending" (its own definition, of origin metadata or local, without a counted row) is
    # counted only by a run that took in the write that made it so: one whose barrier found it never counted with this
    # definition (that write is in the barrier's snapshot, so the run measured it; writes after it are as for any
    # counted field, below), or one whose measurement left no work naming it (it took in all the field's writes so far).
    # Otherwise that write landed while this run was under way: the field stays pending, never counted without its
    # range, and the work left queues the next run, whose barrier finds it.
    if (
        uncounted is not None
        and pending
        and definition is not None
        and definition['field_name'] == field['field_name']
        and definition['origin'] in ('metadata', 'local')
        and (cached is None or cached['last_updated'] is None)
        and uncounted.get(field['field_name']) != token
    ):
        return True
    values = field['unique_values']
    minimum, maximum = field['min_value'], field['max_value']
    if cached is not None and pending:
        values = sorted(set(values or []) | set(cached['unique_values'] or []))
        minimum = (
            min(value for value in (minimum, cached['min_value']) if value is not None)
            if minimum is not None or cached['min_value'] is not None
            else None
        )
        maximum = (
            max(value for value in (maximum, cached['max_value']) if value is not None)
            if maximum is not None or cached['max_value'] is not None
            else None
        )
    if unmade and pending:
        # No writer could append its overlays to a record that wasn't there: what came since this run measured is read
        # now, or the record stays unmade until the next run, which that work queues.
        came = await names_uncounted(connection, dataset_id, field['field_name'])
        if came is None:
            return True
        values = sorted({*values, *came})
    if record:
        registered = {
            definition['field_name'] for definition in await statistics_measure.definitions(connection, dataset_id)
        }
        values = [value for value in values if value in registered]
    cap = statistics_measure.value_limit(field['field_type'])
    complete = (
        field['field_type'] != 'datetime'
        and field['values_complete']
        and (not pending or (cached is not None and cached['values_complete'] is True))
        and (cap is None or len(values) <= cap)
    )
    if field['field_type'] == 'datetime' and values:
        values = [min(values), max(values)]
    published_values = values[:cap]
    if field['field_type'] == 'string' and (
        not field['values_complete']
        or len(values) > cap
        or (pending and cached is not None and cached['unique_values'] is None)
    ):
        published_values = None
        complete = False
    # The row this run read, and holds, is written over; one it found missing is only added. If one came since all the
    # same, it is its writer's, and the next run counts it.
    over = """DO UPDATE SET field_type=EXCLUDED.field_type,
               sample_count=EXCLUDED.sample_count,min_value=EXCLUDED.min_value,max_value=EXCLUDED.max_value,
               unique_values=EXCLUDED.unique_values,values_complete=EXCLUDED.values_complete,
               last_updated=EXCLUDED.last_updated"""
    status = await connection.execute(
        f"""INSERT INTO dataset_field_stats(dataset_id,field_name,field_type,sample_count,min_value,max_value,
                  unique_values,values_complete,last_updated)
           VALUES ($1,$2,$3,$4,$5,$6,$7,$8,clock_timestamp())
           ON CONFLICT (dataset_id,field_name) {over if cached is not None else 'DO NOTHING'}""",
        dataset_id,
        field['field_name'],
        field['field_type'],
        # Counted without the gate, the row is marked (NULL): its range is shown, and the next run tries again.
        field['sample_count'] if settled else None,
        minimum,
        maximum,
        published_values,
        complete and settled,
    )
    return settled and status == 'INSERT 0 1'


async def _waits_for_record(connection, dataset_id, field):
    """Whether a `.label` list that belongs to no overlay this run knows of may still be one's: its field is a list
    field, and an overlay record is not made yet (_publish_field left it)."""
    parent = field['field_name'].removesuffix('.label')
    return parent != field['field_name'] and await connection.fetchval(
        """SELECT EXISTS(SELECT 1 FROM dataset_fields WHERE dataset_id=$1 AND field_name=$2 AND origin='metadata'
                         AND field_type='list')
              AND (SELECT count(*) FROM dataset_field_stats WHERE dataset_id=$1 AND field_name=ANY($3::text[])
                   AND unique_values IS NOT NULL)<cardinality($3::text[])""",
        dataset_id,
        parent,
        list(LABEL_CACHES),
    )


def handler(pool):
    async def measure(job):
        if job['lane'] != 'maintenance' or job['dataset_id'] is None:
            raise ValueError('Statistics require a dataset and the maintenance lane')
        dataset_id, barrier = job['dataset_id'], job['barrier']
        checkpoint = dict(job['checkpoint'])
        phase = checkpoint.get('phase', 'blocks')
        if phase == 'blocks':
            block_id = checkpoint.get('block')
            if block_id is None:
                block_id = await _next_block(pool, dataset_id, barrier, checkpoint.get('after_block', -1))
                if block_id is None:
                    names = await statistics_measure.read_rows(
                        pool,
                        """SELECT field_name FROM (
                             SELECT field_name FROM dataset_block_field_stats WHERE dataset_id=$1
                             UNION SELECT field_name FROM dataset_field_stats WHERE dataset_id=$1
                             UNION SELECT field_name FROM dataset_fields WHERE dataset_id=$1 AND origin<>'system'
                                 AND NOT """
                        + leftover_row_sql()
                        + """
                             UNION SELECT 'tags' UNION SELECT 'media_type'
                             UNION SELECT unnest($2::text[])) names
                           ORDER BY (field_name=ANY($2::text[])) DESC, field_name COLLATE "C"
                        """,
                        dataset_id,
                        list(statistics_measure.INDEX_TYPES),
                    )

                    async def finish_blocks(connection):
                        await _lifecycle(connection, dataset_id)
                        await connection.execute(
                            """DELETE FROM dataset_stats_pending WHERE dataset_id=$1 AND block_id=-1
                               AND txid_visible_in_snapshot(transaction_id,$2::text::txid_snapshot)""",
                            dataset_id,
                            barrier['snapshot'],
                        )
                        await connection.execute(
                            """INSERT INTO dataset_stats_state(dataset_id,initialized,publish_pending)
                               VALUES ($1,TRUE,TRUE) ON CONFLICT (dataset_id) DO UPDATE SET
                               initialized=dataset_stats_state.initialized OR $2,publish_pending=TRUE""",
                            dataset_id,
                            barrier['full'],
                        )

                    return StepResult(
                        checkpoint={
                            'phase': 'fields',
                            'fields': [row['field_name'] for row in names],
                            'field_index': 0,
                        },
                        publish=finish_blocks,
                    )

                async def prepare(connection):
                    await connection.execute(
                        'INSERT INTO dataset_stats_blocks(dataset_id,block_id) VALUES ($1,$2) ON CONFLICT DO NOTHING',
                        dataset_id,
                        block_id,
                    )
                    await connection.execute('SELECT record_stats_work($1,$2,NULL)', dataset_id, block_id)

                return StepResult(checkpoint={**checkpoint, 'block': block_id, 'part': 0}, publish=prepare)
            split_level = await statistics_measure.read_value(
                pool,
                'SELECT split_level FROM dataset_stats_blocks WHERE dataset_id=$1 AND block_id=$2',
                dataset_id,
                block_id,
            )
            part_id = checkpoint.get('part', 0)
            try:
                measured = await statistics_measure.measure_part(pool, dataset_id, block_id, part_id, split_level)
            except statistics_measure.MeasurementTooLarge:
                if split_level >= 12:
                    raise ValueError(f'Statistics cannot measure one sample in block {block_id} within its budget')

                async def subdivide(connection):
                    await connection.execute(
                        'UPDATE dataset_stats_blocks SET split_level=split_level+1 WHERE dataset_id=$1 AND block_id=$2',
                        dataset_id,
                        block_id,
                    )
                    await connection.execute(
                        'DELETE FROM dataset_stats_parts WHERE dataset_id=$1 AND block_id=$2',
                        dataset_id,
                        block_id,
                    )

                checkpoint.pop('first_snapshot', None)
                return StepResult(
                    checkpoint={**checkpoint, 'part': 0, 'split_level': split_level + 1},
                    message='Subdividing a large statistics block',
                    publish=subdivide,
                )
            first_snapshot = checkpoint.get('first_snapshot', measured['snapshot'])

            async def publish(connection):
                await _publish_part(connection, job, block_id, part_id, split_level, measured, first_snapshot)

            if part_id + 1 < 1 << split_level:
                checkpoint.update(part=part_id + 1, first_snapshot=first_snapshot)
            else:
                checkpoint = {'phase': 'blocks', 'after_block': block_id}
            return StepResult(
                checkpoint=checkpoint,
                done=job['progress_done'] + 1,
                message='Measuring statistics blocks',
                publish=publish,
            )
        index = checkpoint['field_index']
        name = checkpoint['fields'][index] if index < len(checkpoint['fields']) else None
        if name is not None:
            page_size = checkpoint.get('aggregate_page_size', 128)
            try:
                field = await statistics_measure.aggregate_field(
                    pool,
                    dataset_id,
                    name,
                    checkpoint.get('aggregate'),
                    page_size,
                )
            except statistics_measure.MeasurementTooLarge:
                if page_size <= 1:
                    raise ValueError(f'Statistics cannot aggregate one cached part for {name!r} within its budget')
                return StepResult(
                    checkpoint={**checkpoint, 'aggregate_page_size': max(1, page_size // 2)},
                    message='Reducing statistics aggregation unit size',
                )
            if field['after_part'] is not None:
                return StepResult(
                    checkpoint={**checkpoint, 'aggregate': field},
                    message='Combining statistics blocks',
                )

            checkpoint.pop('aggregate', None)
            checkpoint.pop('aggregate_page_size', None)
            following = {**checkpoint, 'field_index': index + 1}

            async def publish_field(connection):
                if await _publish_field(connection, dataset_id, field, barrier.get('uncounted')) is False:
                    following['waits_for_gate'] = True  # in the checkpoint this publication commits with

            return StepResult(
                checkpoint=following,
                message='Publishing filter statistics',
                publish=publish_field,
            )

        # Right after the count, the record of which kind of sample has which field (backend/field_kinds.py): its job is
        # queued to clear a mark no sample of its kind needs any more, when a write that may have taken the last one was
        # noted. Queued, not run here: the count never fails or waits over the record.
        await field_kinds.queue_check(pool, dataset_id)
        waits_for_gate = checkpoint.get('waits_for_gate', False)

        async def finish(connection):
            await _lifecycle(connection, dataset_id)
            await connection.fetchrow('SELECT id FROM datasets WHERE id=$1 FOR NO KEY UPDATE NOWAIT', dataset_id)
            await connection.execute(
                """UPDATE datasets SET stats_last_updated=clock_timestamp(),
                   stats_need_refresh=EXISTS(SELECT 1 FROM dataset_stats_pending WHERE dataset_id=$1),
                   stats_full_refreshed_at=CASE WHEN $2 AND stats_full_requests=$3
                       AND NOT EXISTS(SELECT 1 FROM dataset_stats_pending WHERE dataset_id=$1)
                       THEN clock_timestamp() ELSE stats_full_refreshed_at END WHERE id=$1""",
                dataset_id,
                barrier['full'],
                barrier['stats_full_requests'],
            )
            await connection.execute(
                'UPDATE dataset_stats_state SET publish_pending=$2 WHERE dataset_id=$1',
                dataset_id,
                waits_for_gate,
            )

        count = await statistics_measure.read_value(
            pool,
            'SELECT count(*) FROM dataset_field_stats WHERE dataset_id=$1',
            dataset_id,
        )
        result: dict[str, Any] = {
            'requested_dataset_refreshed': True,
            'refreshed_count': 1,
            'datasets': [{'dataset_id': dataset_id, 'fields_updated': count, 'error': None}],
        }
        if waits_for_gate:
            waited = await statistics_measure.read_value(
                pool,
                f"""SELECT (result->>'{GATE_WAIT}')::float8 FROM jobs WHERE dataset_id=$1 AND kind=$2
                      AND state IN ('succeeded','failed','cancelled') ORDER BY created_at DESC,id DESC LIMIT 1""",
                dataset_id,
                KIND,
            )
            result[GATE_WAIT] = min(waited * 2, POLICY.max_retry_seconds) if waited else POLICY.retry_seconds
        return StepResult(finished=True, result=result, message='Statistics updated', publish=finish)

    return measure
