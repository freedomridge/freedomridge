"""A metadata field's type changed by hand (PATCH /datasets/{id}/fields/{name}/type, the SDK's set_field_type, Dataset
Settings > Fields): rule 1.12 of "a write keeps a field's type" (docs/SDK.md).

A stored value that fits the new type stays as it is; one that rule 1.2 converts to it is converted, by the repair's
own SQL (stored_value_converted, migration 0046), so the stored form is one; if one remains that does neither, the
change is refused (422 type_change_refused: how many, and one sample) and nothing changes. To unknown it is refused
while the field holds a value: the way to a field with no type is to clear it.

The request judges, under the field gate held exclusive. A change with nothing to convert, or one on a dataset of at
most list_fields.INLINE_SAMPLES samples (the bound the app's other inline jobs use), is done there, in its one
transaction (small()). A larger one is a job of KIND, made in the same transaction as the judging, so no write comes
between them. It converts in batches of STEP_IDS ids, each a
transaction holding the gate shared, writing only the rows whose value changes, and changes the field's record last,
with the gate held exclusive, as backend/list_fields.py makes a list column. Only texts convert, so the field it starts
from is a text field once the repair has run, which takes the numbers and the true and false the job makes: every state
between two batches fits, and a job stopped half way leaves a text field that is right, part of its texts made numbers.

While the job is unfinished it is the field's only writer: a write that names the field gets busy()'s 409 (with
Retry-After and how long the job is expected to take, which the SDK waits on: refuse_while_converting, called where a
write reads its fields' types, field_registry.declared_types, and by rename, clone and clear), and it counts as an
unfinished bulk job (bulk_jobs.require_no_pending_bulk), so no other type change, no index build and no restore of the
dataset. A job cancelled, or failed for good, is over: it holds nothing any more, and it is never resumed (only bulk
mutations are). The change is asked for again, and judged afresh."""

from typing import Any, Iterable, Optional

import asyncpg

from . import job_queue, list_fields
from .api_errors import CodedHTTPException
from .field_registry import REQUEST_FULL_REFRESH
from .job_runner import StepResult
from .list_fields import END_HEADER, MAX_HALVINGS, RETRY_SECONDS, expected_seconds

KIND = 'field_type_change'
POLICY = job_queue.JobPolicy(max_unit_seconds=60, max_failures=MAX_HALVINGS + 2, retry_seconds=2, max_retry_seconds=60)
STEP_IDS = 4096

# Of the field's stored values (the key present, not null): those the new type takes as they are, those that convert to
# it, and the first sample, by id, of those that do neither (to unknown: of those that hold a value).
_JUDGE = """
    SELECT count(*) AS valued, count(*) FILTER (WHERE judged = 1) AS converting,
           count(*) FILTER (WHERE judged = 2) AS refused, min(id) FILTER (WHERE judged = 2 OR $3 = 'unknown') AS first
    FROM (SELECT id, CASE WHEN stored_value_fits($3, metadata -> $2) THEN 0
                          WHEN stored_value_converts($3, metadata -> $2) THEN 1 ELSE 2 END AS judged
          FROM samples
          WHERE dataset_id = $1 AND metadata ? $2 AND jsonb_typeof(metadata -> $2) <> 'null'
          OFFSET 0) values_judged
"""
# Of the samples in the ids [$4, $5): how many there are (the walk's progress) and how many of the field's values
# convert.
_BATCH = """
    SELECT count(*) AS rows,
           count(*) FILTER (WHERE metadata ? $2 AND NOT stored_value_fits($3, metadata -> $2)
                              AND stored_value_converts($3, metadata -> $2)) AS converting
    FROM samples WHERE dataset_id = $1 AND id >= $4 AND id < $5
"""
# The values that convert, in the ids [$4, $5) when given: each row whose value changes, written once.
_CONVERT = """
    UPDATE samples SET metadata = jsonb_set(metadata, ARRAY[$2], stored_value_converted($3, metadata -> $2))
    WHERE dataset_id = $1 AND metadata ? $2 {within}
      AND NOT stored_value_fits($3, metadata -> $2) AND stored_value_converts($3, metadata -> $2)
"""


async def pending(source: Any, dataset_id: int, names: Optional[Iterable[str]] = None) -> Optional[asyncpg.Record]:
    """The unfinished type change on the dataset of one of these fields (of any field when None), if any."""
    wanted: Optional[list[str]] = None
    if names is not None:
        wanted = sorted({name for name in names if isinstance(name, str)})
        if not wanted:
            return None
    return await source.fetchrow(
        f"""SELECT {job_queue.JOB_COLUMNS} FROM {job_queue.JOB_TABLE}
            WHERE kind = $1 AND dataset_id = $2 AND ($3::text[] IS NULL OR args->>'field_name' = ANY($3::text[]))
              AND state IN ('queued', 'running')
            ORDER BY created_at, jobs.id LIMIT 1""",
        KIND,
        dataset_id,
        wanted,
    )


def busy(job: Any) -> CodedHTTPException:
    """The 409 a write that names a field gets while the field's type is being changed."""
    seconds = expected_seconds(job)
    return CodedHTTPException(
        409,
        f"'{job['args']['field_name']}' is changing type to {job['args']['to']} (job {job['id']}): its values are "
        f'being converted, and it takes no other write until that ends, in about {seconds} s',
        'field_type_changing',
        headers={'Retry-After': str(RETRY_SECONDS), END_HEADER: str(seconds)},
    )


async def refuse_while_converting(source: Any, dataset_id: int, names: Iterable[Optional[str]]) -> None:
    """Refuse (busy) a write that names a field whose type change is unfinished."""
    job = await pending(source, dataset_id, [name for name in names if name])
    if job is not None:
        raise busy(job)


async def judge(connection: Any, dataset_id: int, field: str, before: str, after: str) -> int:
    """The change's judging, under the gate the caller holds: how many values it converts, or the 422 (nothing
    changed) where a stored value neither fits the new type nor converts to it, or, to unknown, where the field holds
    a value."""
    judged = await connection.fetchrow(_JUDGE, dataset_id, field, after)
    refused = judged['valued'] if after == 'unknown' else judged['refused']
    if refused:
        sample = await connection.fetchrow('SELECT id, filepath FROM samples WHERE id = $1', judged['first'])
        if after == 'unknown':
            detail = (
                f"'{field}' holds {refused} value(s), so it can't be made a field with no type: the next write would "
                'give it a type its stored values need not fit. To have a field with no type, clear the field.'
            )
        else:
            detail = (
                f"Nothing was changed: {refused} stored value(s) of '{field}' neither fit {after} nor convert to it "
                f'(as sample {sample["id"]} holds). Clear those values, or write them again as {after}, then change '
                'the type.'
            )
        raise CodedHTTPException(
            422,
            detail,
            'type_change_refused',
            body={
                'field': field,
                'from': before,
                'to': after,
                'count': refused,
                'sample': {'id': sample['id'], 'filepath': sample['filepath']},
            },
        )
    return judged['converting']


async def small(connection: Any, dataset_id: int) -> bool:
    """Whether the dataset is small enough for a change that converts to be done inside the request: at most
    list_fields.INLINE_SAMPLES samples, counted no further than that."""
    return await connection.fetchval(
        'SELECT count(*) <= $2 FROM (SELECT 1 FROM samples WHERE dataset_id = $1 LIMIT $2 + 1) counted',
        dataset_id,
        list_fields.INLINE_SAMPLES,
    )


async def convert(
    connection: Any,
    dataset_id: int,
    field: str,
    after: str,
    lower: Optional[int] = None,
    upper: Optional[int] = None,
) -> int:
    """Convert the field's values that convert to `after`, those of the ids [lower, upper) when given. Returns how many
    rows changed."""
    if lower is None:
        status = await connection.execute(_CONVERT.format(within=''), dataset_id, field, after)
    else:
        status = await connection.execute(
            _CONVERT.format(within='AND id >= $4 AND id < $5'),
            dataset_id,
            field,
            after,
            lower,
            upper,
        )
    return int(status.split()[-1])


async def change_record(connection: Any, dataset_id: int, field: str, after: str) -> None:
    """The record changed, and what goes with it as it always has: display type and overlay forgotten, statistics
    forgotten and a full refresh asked. The kept row stays, emptied of its list, range and date: never counted as the
    new type ("Statistics pending"), and still where a writer and a run meet (field_registry.empty_value_rows)."""
    await connection.execute(
        'UPDATE dataset_fields SET field_type = $3, display_type = NULL, overlay_config = NULL '
        'WHERE dataset_id = $1 AND field_name = $2',
        dataset_id,
        field,
        after,
    )
    await connection.execute(
        'UPDATE dataset_field_stats SET field_type = $3, unique_values = NULL, values_complete = FALSE, '
        'min_value = NULL, max_value = NULL, last_updated = NULL WHERE dataset_id = $1 AND field_name = $2',
        dataset_id,
        field,
        after,
    )
    await connection.execute(REQUEST_FULL_REFRESH, dataset_id)


async def submit(
    connection: Any,
    dataset_id: int,
    user_id: Optional[int],
    field: str,
    before: str,
    after: str,
    converting: int,
) -> dict:
    """The job, in the caller's transaction (the judging's, under the gate held exclusive)."""
    return await job_queue.enqueue_job(
        connection,
        KIND,
        dataset_id=dataset_id,
        args={'field_name': field, 'from': before, 'to': after, 'converting': converting},
        lane='user',
        created_by=user_id,
    )


def answered(field: str, after: str, converted: int) -> dict:
    """What the change answers, in the request or as the job's result."""
    return {'status': 'ok', 'field_name': field, 'field_type': after, 'converted': converted}


def handler(pool: Any):
    async def step(job: dict) -> StepResult:
        dataset_id, args = job['dataset_id'], job['args']
        field, after = args['field_name'], args['to']
        checkpoint = dict(job['checkpoint'])
        if 'end' not in checkpoint:
            # The rows to walk: the dataset's ids up to the last one there now. No write of the field comes after.
            # Progress counts the samples walked, of the dataset's samples, which is the work (expected_seconds, the
            # Jobs bar, and the end a held writer is told to wait for), whatever share of them holds a value to
            # convert; as list_fields counts its walk.
            bounds = await pool.fetchrow(
                'SELECT max(id) AS last, count(*) AS total FROM samples WHERE dataset_id = $1',
                dataset_id,
                timeout=POLICY.max_unit_seconds,
            )
            return StepResult(
                checkpoint={'after': 0, 'end': bounds['last'] or 0, 'walked': 0, 'converted': 0},
                done=0,
                total=bounds['total'],
                message=f"Changing '{field}' to {after}: its values are being converted",
            )
        after_id, end = checkpoint['after'], checkpoint['end']
        start = None
        if after_id <= end:
            start = await pool.fetchval(
                'SELECT min(id) FROM samples WHERE dataset_id = $1 AND id >= $2 AND id <= $3',
                dataset_id,
                after_id,
                end,
                timeout=POLICY.max_unit_seconds,
            )
        if start is None:

            async def changed(connection: asyncpg.Connection) -> None:
                # Last, and alone: nothing else of the dataset's fields changes meanwhile. Nothing can refuse it.
                if not await connection.fetchval('SELECT pg_try_advisory_xact_lock(20261016, $1)', dataset_id):
                    raise job_queue.QueueContended('Waiting for the field definitions')
                await change_record(connection, dataset_id, field, after)

            return StepResult(
                checkpoint=checkpoint,
                finished=True,
                done=checkpoint.get('walked', 0),
                result=answered(field, after, checkpoint['converted']),
                message=f"'{field}' is a {after} field; {checkpoint['converted']:,} values converted",
                publish=changed,
            )
        # A batch that outran its budget is taken again at half the width.
        width = max(1, STEP_IDS >> min(job['failures'] or 0, MAX_HALVINGS))
        stop = min(start + width, end + 1)
        # Counted before the batch takes the gate: no write of the field comes between (refuse_while_converting).
        batch_counts = await pool.fetchrow(
            _BATCH,
            dataset_id,
            field,
            after,
            start,
            stop,
            timeout=POLICY.max_unit_seconds,
        )
        before = checkpoint['converted']
        converted = before + batch_counts['converting']
        walked = checkpoint.get('walked', 0) + batch_counts['rows']
        checkpoint.update(after=stop, converted=converted, walked=walked)

        async def batch(connection: asyncpg.Connection) -> None:
            if not await connection.fetchval('SELECT pg_try_advisory_xact_lock_shared(20261016, $1)', dataset_id):
                raise job_queue.QueueContended('Waiting for the field definitions')
            checkpoint['converted'] = before + await convert(connection, dataset_id, field, after, start, stop)

        return StepResult(
            checkpoint=checkpoint,
            done=walked,
            message=f"Changing '{field}' to {after}: {converted:,} values converted",
            publish=batch,
        )

    return step
