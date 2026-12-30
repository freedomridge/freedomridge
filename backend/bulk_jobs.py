"""Finite view mutations. A cancelled job retains its committed prefix and frozen target."""

import math
import time
from contextlib import suppress
from datetime import datetime

from fastapi import HTTPException

from . import (
    field_kinds,
    field_types,
    image_metrics,
    job_queue,
    local_writes,
    negation,
    stale_lassos,
    unlinked_objects,
)
from .api_errors import CodedHTTPException
from .assistant.guard import SUB_FILTERS
from .coordinates import scale_tiles, tile_scale
from .database import planned_for_any_values
from .diskspace import INGEST_ROW_BYTES, require_free_space
from .field_registry import (
    LOCAL_PREFIX,
    RESERVED_METADATA_KEYS,
    declared_types,
    forget_definitions,
    invalidate_values,
    judge,
    lock_field_lifecycle,
    prune_fields,
    refuse,
    refuse_column_keys,
    register_fields,
)
from .job_runner import StepResult
from .label_fields import append_discovery, copy_discovery

KIND = 'bulk_mutation'
# The most rows of samples a unit writes (a delete's with the objects of its images), and the most candidates it looks
# at. After failures a job works with less (_sizes).
BATCH_SIZE = 1000
# Explicit targets are inserted after the lifecycle gate, this many per transaction.
STAGE_BATCH_SIZE = 50000
# The tests of a filter whose answer for a sample is read from other rows, which the job's own earlier units, or the
# runner's upkeep beside it, may have changed by the sample's unit. A job whose filter holds one first finds every
# sample it will change (_find), this many candidates a window, and works from that list.
DECIDED_ONCE = frozenset({'has_matching_object', 'parent_matches', 'collapse_duplicates', unlinked_objects.OPERATOR})
DECIDE_BATCH_SIZE = 50000
POLICY = job_queue.JobPolicy(max_unit_seconds=15, max_failures=5, retry_seconds=2)
_SAMPLE_IDS = range(-(2**31), 2**31)
# A unit has the ids of its samples, and asks for them by those ids alone: `(dataset_id=$1) IS TRUE` compares the
# dataset of the rows found and is no condition an index answers. `dataset_id=$1` beside the ids is one more way to look
# them up, and the one PostgreSQL took in a dataset its statistics had not seen: each statement of a unit then read all
# that was left of the dataset.
# The operators the empty text is no value for (_incomplete): the compiler reads such a range as every sample,
# every text contains it, and it names no selection. For `=`, `!=` and inside a list it is a value: "the samples whose
# label is ''" is a comparison like any other.
_NO_EMPTY_TEXT = frozenset({'<', '<=', '>', '>=', 'contains', 'in_selection'})
_NOT_IN = frozenset(op for op, of in (negation.NEGATIONS | negation.LABEL_NEGATIONS).items() if of == 'in')
# The writes a filter may choose the samples of: what a refused one leaves undone, and what its filter {} asks for.
_BY_A_FILTER = {
    'delete': ('deleted', 'delete every sample of the dataset'),
    'delete_embeddings': ('deleted', "delete the field's vectors of every sample"),
    'tag': ('changed', 'edit every sample of the dataset'),
    'set': ('changed', 'edit every sample of the dataset'),
}


def _count_key(operation):
    return {'delete': 'deleted_count', 'delete_embeddings': 'deleted'}.get(operation, 'updated_count')


def _require_sample_ids(values):
    # Checked before anything is queued, so staging cannot fail on input.
    if not all(type(value) is int and value in _SAMPLE_IDS for value in values):
        raise HTTPException(400, 'Sample IDs must be 32-bit integers')


def _freeze_value(value):
    """Tag every container so user JSON cannot collide with the datetime encoding."""
    if isinstance(value, datetime):
        return ['datetime', value.isoformat()]
    if isinstance(value, list):
        return ['list', [_freeze_value(item) for item in value]]
    if isinstance(value, dict):
        return ['dict', {key: _freeze_value(item) for key, item in value.items()}]
    return ['value', value]


def _restore_value(encoded):
    kind, value = encoded
    if kind == 'datetime':
        return datetime.fromisoformat(value)
    if kind == 'list':
        return [_restore_value(item) for item in value]
    if kind == 'dict':
        return {key: _restore_value(item) for key, item in value.items()}
    return value


async def require_no_pending_bulk(connection, dataset_id, *, fields_only=False):
    # Stopped jobs retain their target for resume until they are resumed or discarded.
    blocking = await connection.fetch(
        """SELECT id,state,args->>'operation' AS operation,
                  (SELECT username FROM users WHERE users.id=jobs.created_by) AS username
           FROM jobs WHERE dataset_id=$1 AND kind='bulk_mutation' AND state<>'succeeded'
             AND NOT COALESCE(result,'{}'::jsonb) ? 'discarded'
             AND (NOT $2::boolean OR args->>'operation' IN ('rename','clone','clear'))
           ORDER BY created_at,id LIMIT 3""",
        dataset_id,
        fields_only,
    )
    if not blocking:
        # A field's type changed by hand still converting its values (backend/field_types.py): the field's record says
        # its old type until the last step, so neither another type change, an index build nor a restore comes first.
        from . import field_types

        changing = await field_types.pending(connection, dataset_id)
        if changing is not None:
            raise HTTPException(
                409,
                f"Unfinished jobs block this operation: '{changing['args']['field_name']}' is changing type to "
                f"{changing['args']['to']} (job {changing['id']}, {changing['state']}). Let it finish, or cancel it.",
            )
    if not blocking and not fields_only:
        # A list field being made this dataset's (backend/list_fields.py): its empty lists from before are being set to
        # never set, and a restore would write them back from its version.
        from .list_fields import pending

        registering = await pending(connection, dataset_id)
        if registering is not None:
            raise HTTPException(
                409,
                f"Unfinished jobs block this operation: '{registering['args']['field_name']}' is being added to this "
                f"dataset as a list field (job {registering['id']}, {registering['state']}). Let it finish, or cancel "
                'it.',
            )
    if blocking:
        names = '; '.join(
            f"{row['operation']} job {row['id']} ({row['state']}, by {row['username'] or 'a deleted user'})"
            for row in blocking
        )
        raise HTTPException(
            409,
            f'Unfinished bulk jobs block this operation: {names}. Let queued or running jobs finish, or cancel '
            'them; then resume or discard stopped jobs in Job history (an administrator or the submitter can).',
        )


def selection_tokens(node):
    """The selections a filter names, at any depth: in its groups, and in a filter an operator holds as its value (an
    image's objects, an object's image). The operator is read in any case, as the compiler reads it. A `filters` that
    is no list is refused (400): the compiler reads any node with `filters` as a group, and one with nothing in it as
    every sample."""
    if not isinstance(node, dict):
        return set()
    children, value = node.get('filters', []), node.get('value')
    if not isinstance(children, list):
        raise HTTPException(400, "Invalid filter node: 'filters' must be a list of conditions")
    named = str(node.get('operator', '')).lower() == 'in_selection' and isinstance(value, str)
    tokens = {value} if named else set()
    for child in [*children, value]:
        tokens.update(selection_tokens(child))
    return tokens


def _not_finite(values):
    return any(isinstance(value, float) and not math.isfinite(value) for value in values)


def _incomplete(filters, dataset_id, operation, array_columns=None):
    """What the first incomplete condition of a filter lacks, and what to do about it, in words; None when every
    condition, at any depth, has a value where its operator needs one. A script whose threshold or list came out empty
    sends one that has none. The compiler reads most of these as every sample (a card of the page that is not filled in
    yet), and a NOT turns the others into every sample. Which operators need no value is the compiler's own set
    (datasets.COMPLETE_WITHOUT_VALUE), and whatever it compiles alone to a bare TRUE or FALSE compares nothing. `in` an
    empty list selects nothing, which a script with nothing to do tonight may ask; under an odd number of NOTs
    (`turned`) it selects everything.

    What the compiler itself refuses (a comparison the field's type doesn't take) is not this: with the dataset's
    `array_columns` its refusal is raised, as when the filter is read. Without them, for a filter queued by an earlier
    release (_require_accepted), a condition is read by its operator and its value alone, whatever its field is now, and
    one the compiler refuses is passed over: it says nothing about the conditions beside it."""
    from .routers import datasets

    mend = 'complete the condition or take it out'

    def incomplete(node, turned=False, element=False):
        """What the first incomplete condition of `node` lacks, in words, or None. `element`: `node` is asked of each
        element of a list, whose compiler (_parse_element_filter) reads only a node with `logic` as a group."""
        nonlocal mend
        if not isinstance(node, dict):
            return f'{datasets._shown(node)} is no condition'
        if 'logic' in node or ('filters' in node and not element):
            logic, children = str(node.get('logic', 'AND')).upper(), node.get('filters')
            if not children:
                return f'A group of conditions ({logic}) is empty'
            turned = turned != (logic == 'NOT')
            return next(filter(None, (incomplete(child, turned, element) for child in children)), None)
        value, operator = node.get('value'), str(node.get('operator', '=')).lower()
        name = f"{node.get('field')} {node.get('operator', '=')}"
        name = name if len(name) <= 160 else name[:159] + '…'  # the SDK shows a refusal's first 500 characters
        condition = f"The condition '{name}'"
        if operator in datasets.COMPLETE_WITHOUT_VALUE:
            return None
        if value is None or (isinstance(value, list) and any(item is None for item in value)):
            lacks = 'has no value' if value is None else 'has an empty value (null) in its list'
            return f'{condition} {lacks}. To ask whether a sample has a value for a field, use exists or not_exists'
        if value == '' and operator in _NO_EMPTY_TEXT:
            return f'{condition} has an empty text for its value'
        a_range = operator in datasets._RANGE_OPS
        no_number = f'{condition} has a value that is not a finite number (NaN or infinity)'
        if a_range and _not_finite([value]):
            return no_number
        if operator == 'geo_near' and isinstance(value, dict) and value.get('max_distance') is None:
            # The compiler takes 1,000 km for it, which holds every sample of most datasets.
            return f'{condition} has no distance (max_distance, in metres)'
        if operator in negation.ELEMENT_MATCHES or operator in SUB_FILTERS:
            if not value or not isinstance(value, dict):
                return f'{condition} has no filter for its value'
            return incomplete(value, turned, operator in negation.ELEMENT_MATCHES)
        if value == [] and operator in ('in', *_NOT_IN):
            if not turned and operator not in _NOT_IN:
                return None
            if operation != 'delete':  # without the exclusion that deletes every sample: not for a refusal to propose
                mend = 'with nothing to leave out, leave the exclusion out'
            return f'{condition} has an empty list, turned around by a NOT: it leaves nothing out'
        args: list = []
        try:
            sql, _ = (
                datasets._parse_element_filter(node, args, 1)
                if element
                else datasets._compile_filter_node(
                    node,
                    args,
                    1,
                    dataset_id=dataset_id,
                    array_columns=set() if array_columns is None else array_columns,
                    concepts=set(),
                )
            )
        except HTTPException:
            if array_columns is None:
                return None
            raise
        if a_range and _not_finite(args):  # a text the compiler compares as that number
            return no_number
        return f'{condition} has a value that compares nothing' if sql.strip('() ') in ('TRUE', 'FALSE') else None

    lacking = incomplete(filters)
    return (lacking, mend) if lacking else None


def _require_complete(filters, dataset_id, array_columns, operation='delete'):
    """400 for a write by a filter that is not complete (_incomplete). Every write by a filter asks this where it is
    accepted: a bulk job's request (submit), and a mirror's tag edit, which its primary makes
    (mirror_writes.forward_tags). {} is not asked: it is how to say every sample."""
    lacking = _incomplete(filters, dataset_id, operation, array_columns)
    if lacking:
        (said, mend), (undone, everything) = lacking, _BY_A_FILTER[operation]
        raise HTTPException(
            400,
            f'The filter is not complete, so nothing is {undone}. {said}. {mend[0].upper()}{mend[1:]}; to '
            f'{everything}, send the filter {{}}',
        )


class FilterNotComplete(Exception):
    """A job that an earlier release queued, by a filter that is not complete: that release read it as more samples
    than were meant, or as every one. Refused where the runner takes the job up, which ends it. Resumed, it ends the
    same way: it is to be discarded."""


def _require_accepted(job):
    """Asked where the runner takes a job up, at its beginning and each time it goes on: after a restart, or resumed. A
    job that submit accepted carries that (`filter_accepted`) and is never asked again: its fields may have taken
    another type since, or become lists, and the same filter would then be refused half way. One without it was queued
    by an earlier release, and is refused only for what is not complete (_incomplete)."""
    request = job['args']
    if request.get('filter_accepted') or not request.get('filters'):
        return
    lacking = _incomplete(request['filters'], job['dataset_id'], request['operation'])
    if lacking:
        (said, mend), (undone, everything) = lacking, _BY_A_FILTER[request['operation']]
        more = 'more ' if job['checkpoint'].get('affected') else ''
        raise FilterNotComplete(
            f"This job's filter is not complete, so nothing {more}is {undone}. {said}. Discard the job and ask again: "
            f'{mend}; to {everything}, send the filter {{}}',
        )


def _compiled(filters, args, dataset_id, array_columns):
    """The SQL a job asks this filter with; its parameters go into `args`."""
    from .routers import datasets

    predicate, _ = datasets.parse_filter_node(
        filters,
        args,
        1,
        None,
        None,
        dataset_id,
        array_columns=array_columns,
        # Each unit tests its few samples: a region joined to the samples table would be read whole per unit.
        region_joins=False,
    )
    # The job pins its selections: they outlive the two hours.
    return predicate.replace("AND rs.created_at > statement_timestamp() - interval '2 hours'", '')


def _decides_once(node):
    """Whether a filter holds, at any depth, a test that is DECIDED_ONCE."""
    return isinstance(node, dict) and (
        str(node.get('operator', '')).lower() in DECIDED_ONCE
        or any(_decides_once(child) for child in [*(node.get('filters') or []), node.get('value')])
    )


def _own_conditions(node, met=True):
    """What of its filter a job still asks of a sample on its list, in the sample's unit: the conditions on the sample's
    own row. Each test that is DECIDED_ONCE is taken as met, and under a NOT as not met, so a sample the filter selected
    meets this whatever other rows say since, and only a change of its own row can spare it. The page's pair of its two
    grids (datasets._grain_pairs) reads the two rows together: one test, taken so as a whole. An object with no image is
    still asked that it has none, of any kind: its own row says so."""
    from .routers import datasets

    if not isinstance(node, dict):
        return node
    taken = {'logic': 'AND', 'filters': []} if met else {'field': 'id', 'operator': 'in', 'value': []}
    if 'logic' in node or 'filters' in node:
        logic, children = str(node.get('logic', 'AND')).upper(), node.get('filters') or []
        pairs, others = datasets._grain_pairs(children) if logic == 'OR' else ([], children)
        below = met != (logic == 'NOT')
        return {**node, 'filters': [taken for _ in pairs] + [_own_conditions(child, below) for child in others]}
    operator = str(node.get('operator', '')).lower()
    if operator == unlinked_objects.OPERATOR and met:
        return {**node, 'value': []}
    if operator in DECIDED_ONCE:
        return taken
    return {**node, 'value': _own_conditions(node.get('value'), met)} if operator == 'cg_self' else node


def _own_predicate(filters, dataset_id, array_columns):
    """_own_conditions of a filter, compiled, as a job's args keep them."""
    args: list = []
    predicate = _compiled(_own_conditions(filters), args, dataset_id, array_columns)
    return {'own_predicate': predicate, 'typed_own_args': _freeze_value(args)}


async def submit(pool, dataset_id, user_id, operation, payload):
    from .routers import datasets

    payload = dict(payload)
    ids = payload.pop('sample_ids', [])
    updates = payload.pop('updates', None)
    patches = {item['sample_id']: item['metadata'] for item in updates} if updates is not None else None
    if patches is not None:
        ids = list(patches)
    named = payload.get('filters') is None and not payload.get('selection_token')  # the samples, by their ids
    node = payload.get('filters') or {}
    tokens = selection_tokens(node)
    if node:
        # Only filters == {} takes in every sample without saying so in a condition.
        _require_complete(node, dataset_id, await datasets.get_dataset_array_columns(dataset_id), operation)
    id_filter = node.get('field') == 'id' and node.get('operator') == 'in' and not {'filters', 'logic'} & node.keys()
    if id_filter:
        values = node.get('value', [])
        values = values if isinstance(values, list) else [values]
        _require_sample_ids(values)
        if ids or patches is not None:
            members = set(values)
            ids = [sid for sid in ids if sid in members]
        else:
            ids = values
        # The targets are the exact membership. Re-sending the list as each unit's filter
        # costs a linear scan per row once PostgreSQL switches to a generic plan.
        payload['filters'] = None
    _require_sample_ids(ids)
    listed, spared = bool(ids), set(payload.get('excluded_ids') or ())
    # Those the request spares are no targets: a value sent for one is not judged either, as in an edit made at once.
    ids = [sid for sid in dict.fromkeys(ids) if sid not in spared]
    if payload.get('selection_token'):
        tokens.add(payload['selection_token'])
    # A concept that isn't the dataset's is refused now, not when the first unit runs.
    await datasets.require_known_concepts(payload.get('filters'), dataset_id)
    # Freeze the validated expression and catalog interpretation, not a mutable saved view ID.
    # The dataset ID scopes cross-grain subqueries exactly as the grid's own query does.
    # A region this server doesn't have is refused now, not when the first unit runs.
    await datasets.require_known_regions(payload.get('filters'))
    args: list = []
    predicate, own = 'TRUE', {}
    if payload.get('filters'):
        array_columns = await datasets.get_dataset_array_columns(dataset_id)
        predicate = _compiled(payload['filters'], args, dataset_id, array_columns)
        if _decides_once(payload['filters']):
            own = _own_predicate(payload['filters'], dataset_id, array_columns)
    # The same filter compiled with the record of which kind of row has which field (field_kinds), read now, when it is
    # compiled: on a dataset with objects it skips a kind's rows for a field the kind has never had. It starts with
    # require_field_kinds, which refuses it in a unit whose snapshot has seen a first value of a field it skips; the
    # unit then runs the predicate above, which skips nothing (_unit_variants).
    kinds_args: list = []
    kinds_predicate = None

    async def with_record():
        nonlocal kinds_predicate
        compiled = _compiled(
            payload['filters'],
            kinds_args,
            dataset_id,
            await datasets.get_dataset_array_columns(dataset_id),
        )
        if field_kinds.guarded_sql(compiled):
            kinds_predicate = compiled

    if payload.get('filters'):
        await field_kinds.reading(pool, dataset_id, payload['filters'], with_record)
    try:
        async with job_queue._transaction(pool) as connection:
            # Serialize with index builds and reverts before taking the lifecycle gate.
            if not await connection.fetchval('SELECT pg_try_advisory_xact_lock(20261017,$1)', dataset_id):
                raise job_queue.QueueContended('Dataset has an active index operation or revert; retry')
            # Poll briefly for in-flight ingest without queueing behind it.
            await lock_field_lifecycle(connection, dataset_id, exclusive=True, wait=False)
            await connection.execute('SELECT require_writable_dataset($1)', dataset_id)
            # A lasso drawn on an earlier layout of its map may select other samples now: a delete is refused (and
            # checked again in every unit), another edit goes ahead and says so.
            # So is one by a region of a 3D layout on a map that has none: the region selects no samples.
            stale = await stale_lassos.stale_maps(connection, dataset_id, payload.get('filters'))
            without_3d = await stale_lassos.maps_without_3d_layout(connection, dataset_id, payload.get('filters'))
            if (stale or without_3d) and operation in stale_lassos.DESTRUCTIVE:
                raise CodedHTTPException(409, stale_lassos.refusal(stale, without_3d), 'stale_lasso')
            # Cleanup and pin admission serialize; no unbounded token copy is needed.
            if tokens:
                await connection.execute('LOCK TABLE bulk_selection_pins IN SHARE ROW EXCLUSIVE MODE')
                for token in sorted(tokens):
                    await datasets._require_live_selection(token, connection)
            if operation in ('rename', 'clone', 'clear'):
                await connection.execute("SELECT set_config('fridge.bulk_dataset',$1,TRUE)", str(dataset_id))
                await connection.execute('SET LOCAL enable_seqscan=off')
                field = payload['field_name']
                datasets._validate_field_name(field)
                # Neither the field nor the target may be changing type (backend/field_types.py).
                await field_types.refuse_while_converting(connection, dataset_id, [field, payload.get('new_name')])
                # Nor be one image metrics are being computed into (backend/image_metrics.py, rule 2.6).
                await image_metrics.refuse_while_running(
                    connection,
                    dataset_id,
                    operation,
                    field,
                    payload.get('new_name'),
                )
                await image_metrics.pause_point(image_metrics.FIELD_OPERATION)
                source = await datasets._definition(connection, dataset_id, field)
                if source is not None and source['origin'] != 'metadata':
                    raise HTTPException(400, 'Field operations require a metadata field')
                if source is not None and source['is_promoted']:
                    raise HTTPException(409, 'Demote the field before a bulk field operation')
                from .index_jobs import is_rebuilding

                if operation != 'clone' and await is_rebuilding(connection, dataset_id, field):
                    # Its old index, named for this name, would stay behind (the rename and clear endpoints drop it,
                    # but that can't happen in this transaction).
                    raise HTTPException(
                        409,
                        'The field\'s index is being rebuilt (Dataset Settings > Indexes); try again when that is done',
                    )
                if operation != 'clear':
                    if source is None:
                        raise HTTPException(404, f"Field '{field}' is not registered")
                    await datasets._check_field_target(
                        dataset_id,
                        field,
                        payload['new_name'],
                        payload['overwrite'],
                        connection,
                    )
                    # The type the target takes, which each unit checks it still has (_require_target_type).
                    payload['target_type'] = source['field_type']
                    await connection.execute(
                        """INSERT INTO dataset_fields
                           (dataset_id,field_name,field_type,display_type,origin,overlay_config,description,unit,
                            values_private)
                           SELECT dataset_id,$3,field_type,display_type,origin,overlay_config,description,unit,
                                  values_private
                           FROM dataset_fields
                           WHERE dataset_id=$1 AND field_name=$2 ON CONFLICT(dataset_id,field_name) DO UPDATE
                           SET field_type=EXCLUDED.field_type,display_type=EXCLUDED.display_type,
                               overlay_config=EXCLUDED.overlay_config,origin=EXCLUDED.origin,
                               -- a 'system' row there (a built-in's description, a flag kept when a field went)
                               -- is taken over: what it says stays where the field brings nothing
                               description=CASE WHEN dataset_fields.origin='system'
                                   THEN COALESCE(EXCLUDED.description,dataset_fields.description)
                                   ELSE EXCLUDED.description END,
                               unit=CASE WHEN dataset_fields.origin='system'
                                   THEN COALESCE(EXCLUDED.unit,dataset_fields.unit) ELSE EXCLUDED.unit END,
                               values_private=EXCLUDED.values_private
                                   OR (dataset_fields.origin='system' AND dataset_fields.values_private)""",
                        dataset_id,
                        field,
                        payload['new_name'],
                    )
                    # Copied now like the definition; a rename drops the old name's entries when it is gone.
                    await datasets._carry_segmentation_entries(
                        connection,
                        dataset_id,
                        field,
                        payload['new_name'],
                        keep_source=True,
                    )
            cutoff = (
                await connection.fetchval(
                    'SELECT id FROM samples WHERE dataset_id=$1 ORDER BY id DESC LIMIT 1',
                    dataset_id,
                )
                or 0
            )
            if operation == 'set':
                payload['registered'] = await _judge_set(connection, dataset_id, payload, ids, patches, named)
            job = await job_queue.enqueue_job(
                connection,
                KIND,
                dataset_id=dataset_id,
                created_by=user_id,
                args={
                    **payload,
                    'operation': operation,
                    'explicit': listed
                    or id_filter
                    or updates is not None
                    or (
                        operation in ('set', 'tag', 'delete', 'delete_embeddings')
                        and payload.get('filters') is None
                        and not payload.get('selection_token')
                    ),
                    'predicate': predicate,
                    'typed_predicate_args': _freeze_value(args),
                    **({'filter_accepted': True} if payload.get('filters') else {}),  # _require_accepted
                    **own,
                    **(
                        {'kinds_predicate': kinds_predicate, 'typed_kinds_predicate_args': _freeze_value(kinds_args)}
                        if kinds_predicate is not None
                        else {}
                    ),
                    # Every vector of the field (Dataset.delete_embedding_field): each unit gives its map a new
                    # layout id with the delete, so a lasso drawn on it warns, whatever lays it out again after.
                    'stale_lassos': stale,
                    'maps_without_3d_layout': without_3d,
                    'whole_field': operation == 'delete_embeddings'
                    and payload.get('filters') == {}
                    and not ids
                    and not payload.get('selection_token')
                    and not payload.get('excluded_ids'),
                },
                barrier={'max_id': cutoff},
            )
            if ids:
                # Unclaimable until its targets are staged after the gate is released.
                await connection.execute(
                    """UPDATE jobs SET available_at='infinity',checkpoint='{"staging":true}' WHERE id=$1""",
                    job['id'],
                )
            for token in tokens:
                await connection.execute('INSERT INTO bulk_selection_pins VALUES($1,$2)', job['id'], token)
    except job_queue.QueueContended as error:
        raise HTTPException(409, f'{error}', headers={'Retry-After': '1'}) from error
    except job_queue.QueueBusy as error:
        raise HTTPException(409, 'Dataset has an active operation; retry', headers={'Retry-After': '1'}) from error
    if ids:
        await _stage_targets(pool, dataset_id, job['id'], ids, patches)
    return {'job_id': str(job['id']), 'state': job['state'], **stale_lassos.named(stale, without_3d)}


async def _judge_set(connection, dataset_id, payload, ids, patches, named):
    """A set job is judged when it is asked for, where every value it will write is known (field_registry.judge): its
    units each commit, so a value that doesn't fit refuses the request, and no job is made. What converts is converted
    in what is queued and staged. The request also gives a field new to the dataset its type, here, under the gate
    it holds, as a rename's request does for its target: registered by the first unit instead, in a transaction of
    its own, another write could give the field another type in between. Returns the names it registered (without a
    mirror's prefix): one that no sample holds when the job ends (its last steps) or when it is discarded (discard)
    is forgotten again, as an emptied field is, so a job whose filter finds no sample leaves no empty field behind."""
    local = bool(payload.get('local'))
    metadata = payload.get('metadata') or {}
    each: int | None = 1
    if patches is not None:
        rows = [(sample_id, patches[sample_id]) for sample_id in ids]
    elif named:  # one value set on the samples the request names: counted once a sample
        rows, each = [(first, metadata) for first in ids[:1]], len(ids)
    else:  # ... or on those a filter finds: no count, no sample
        rows, each = [(None, metadata)], None
    names = {name for _, patch in rows for name in patch}
    declared = await (local_writes.declared_types if local else declared_types)(connection, dataset_id, names)
    refuse(judge(declared, rows, local=local), 'id', each=each)
    remove = payload.get('remove_metadata_keys') or []
    written = (
        [patch for _, patch in rows]
        if patches is not None
        else [{k: v for k, v in metadata.items() if k not in remove}]
    )
    if local:
        await local_writes.register(connection, dataset_id, written, judged=declared)
    else:
        await register_fields(connection, dataset_id, written, judged=declared)
    return sorted({name for patch in written for name in patch if declared.get(name, 'unknown') == 'unknown'})


async def _stage_targets(pool, dataset_id, job_id, ids, patches):
    """Bounded inserts outside the lifecycle gate: units ignore targets above the captured cutoff."""
    try:
        for start in range(0, len(ids), STAGE_BATCH_SIZE):
            batch = ids[start : start + STAGE_BATCH_SIZE]
            async with job_queue._transaction(pool) as connection:
                # Deletion drains job targets once sealed; stop adding any after that.
                await connection.execute('SELECT require_writable_dataset($1)', dataset_id)
                async with planned_for_any_values(connection, 'jobs'):  # the check of each row's job
                    await connection.execute(
                        'INSERT INTO bulk_job_targets(job_id,sample_id,patch) '
                        'SELECT $1,id,patch FROM unnest($2::int[],$3::jsonb[]) t(id,patch)',
                        job_id,
                        batch,
                        [patches[sid] for sid in batch] if patches is not None else [None] * len(batch),
                    )
        async with job_queue._transaction(pool) as connection:
            await connection.execute(
                """UPDATE jobs SET available_at=clock_timestamp(),updated_at=clock_timestamp(),
                   checkpoint=checkpoint-'staging' WHERE id=$1 AND state='queued'""",
                job_id,
            )
    except Exception as error:
        # A partial target must never run: discard it so cleanup releases what was staged.
        with suppress(Exception):
            async with job_queue._transaction(pool) as connection:
                await connection.execute(
                    """UPDATE jobs SET state='cancelled',finished_at=clock_timestamp(),updated_at=clock_timestamp(),
                       result=COALESCE(result,'{}'::jsonb)||$2::jsonb WHERE id=$1 AND state='queued'""",
                    job_id,
                    {'discarded': {'reason': 'Submission did not finish staging its targets'}},
                )
        if isinstance(error, job_queue.QueueBusy):
            raise HTTPException(409, 'Dataset has an active operation; retry', headers={'Retry-After': '1'}) from error
        raise


async def discard(pool, job_id, user):
    """Release a stopped job's remaining target and resumability; committed chunks stay as they are."""
    async with job_queue._transaction(pool) as connection:
        job = await connection.fetchrow('SELECT * FROM jobs WHERE id=$1 FOR UPDATE NOWAIT', job_id)
        if job['kind'] != KIND:
            raise HTTPException(400, 'This job is not a bulk mutation')
        if job['state'] not in ('failed', 'cancelled'):
            raise HTTPException(409, 'Cancel the bulk job and wait for it to stop before discarding it')
        if 'discarded' not in (job['result'] or {}):
            # Pins are one row per token; selection cleanup releases the targets in bounded units.
            await connection.execute('DELETE FROM bulk_selection_pins WHERE job_id=$1', job_id)
            await connection.execute(
                """UPDATE jobs SET updated_at=clock_timestamp(),message=$3,
                   result=COALESCE(result,'{}'::jsonb)||jsonb_build_object('discarded',
                       jsonb_build_object('by',$2::text,'user_id',$4::int,'at',clock_timestamp()))
                   WHERE id=$1""",
                job_id,
                user.get('username'),
                f"Discarded by {user.get('username') or 'user ' + str(user['id'])}",
                user['id'],
            )
    # Also when the job was discarded already: a repeated discard finishes a prune that was not done.
    registered = job['args'].get('registered') or []
    if registered:
        await _prune_registered(pool, job, registered)
    return {'job_id': str(job_id), 'state': job['state'], 'discarded': True}


async def _prune_registered(pool, job, registered):
    """A field a discarded job's request registered (_judge_set) that no sample holds goes again, as an emptied field
    does, once the discard has committed: in a transaction of its own (a job queue transaction's lock timeout can't
    wait), whose first statement waits for the gate exclusively, as every unregister holds it: a write in flight
    ends first, one asked for after waits. The discard never fails for it: refused even so (only while a map re-fit
    swaps its new map in), the field stays, empty, until the job is discarded again (prune_fields is idempotent)."""
    with suppress(HTTPException):
        async with job_queue._connection(pool) as connection, connection.transaction():
            await lock_field_lifecycle(connection, job['dataset_id'], exclusive=True)
            if job['args'].get('local'):
                await local_writes.prune(connection, job['dataset_id'], registered)
            else:
                await prune_fields(connection, job['dataset_id'], registered)


async def resume(pool, job_id):
    async with job_queue._transaction(pool) as connection:
        job = await connection.fetchrow('SELECT * FROM jobs WHERE id=$1 FOR UPDATE NOWAIT', job_id)
        if job['kind'] != KIND:
            raise HTTPException(400, 'This job is not a bulk mutation')
        if not await connection.fetchval('SELECT id FROM datasets WHERE id=$1 FOR KEY SHARE', job['dataset_id']):
            raise HTTPException(404, 'Dataset not found')
        await connection.execute('SELECT require_writable_dataset($1)', job['dataset_id'])
        if job['state'] not in ('failed', 'cancelled'):
            raise HTTPException(409, 'Wait for the bulk job to stop before resuming')
        if 'discarded' in (job['result'] or {}):
            raise HTTPException(409, 'This bulk job was discarded; submit the operation again')
        if job['checkpoint'].get('staging'):
            raise HTTPException(409, 'This bulk job was never fully submitted; discard it and submit it again')
        if job['args']['operation'] in ('rename', 'clone', 'clear'):
            # Resumed, it would move a field image metrics are being computed into (rule 2.6), as asked for again.
            await image_metrics.refuse_while_running(
                connection,
                job['dataset_id'],
                job['args']['operation'],
                job['args'].get('field_name') or '',
                job['args'].get('new_name'),
            )
        if (job['error'] or {}).get('type') == TypeChangedMidJob.__name__:
            raise HTTPException(
                409,
                "This bulk job stopped because a field's type changed after it was asked for: discard it, and ask "
                'for the operation again, which is judged by the type the field has now',
            )
        size, window = _sizes(job)
        kept = {'deciding': _deciding(job)} if _undecided(job) else {'size': size, 'window': window}
        await connection.execute(
            """UPDATE jobs SET state='queued',error=NULL,failures=0,contentions=0,checkpoint=checkpoint||$2::jsonb,
               lease_token=NULL,lease_expires_at=NULL,finished_at=NULL,
               available_at=clock_timestamp(),updated_at=clock_timestamp() WHERE id=$1""",
            job_id,
            kept,  # what its failures came down to: from the top it would fail the same way
        )
        await connection.execute('UPDATE job_controls SET cancel_requested=FALSE WHERE job_id=$1', job_id)
        return {'job_id': str(job_id), 'state': 'queued'}


class TypeChangedMidJob(Exception):
    """A unit met a field whose type changed after its job was asked for (cleared, or pruned, and typed again by
    another write), so what it writes was judged by a type the field no longer has. The unit rolls back, the units
    before it stay written (they fitted the type the field then had), and the job fails with `job_error`, which the
    runner records with the error. It can only be discarded (resume)."""

    def __init__(self, message: str, job_error: dict):
        super().__init__(message)
        self.job_error = job_error


def _judge_as_written(declared, written, each, *, local=False):
    """A set unit's values, judged by the types its registration returned (declared): `written` holds (sample id,
    the values it wrote), one row standing for `each` samples. Nothing is converted in a unit, since what converts was
    converted when the job was asked for: a text that would need it doesn't fit either. A job whose fields kept their
    types pays a lookup a value and never fails here."""
    judged = judge(declared, written, local=local)
    misfits = judged.misfits + [
        (sample, LOCAL_PREFIX + name if local else name, declared[name], sent)
        for sample, _, name, sent in judged.converted
    ]
    try:
        refuse(judged._replace(misfits=misfits, converted=[]), 'id', each=each)
    except CodedHTTPException as refusal:
        message = 'This unit wrote nothing (the units before it stay written): ' + refusal.detail.removeprefix(
            'Nothing was written: ',
        )
        raise TypeChangedMidJob(f'{message} Discard the job.', {'code': refusal.code, **refusal.body}) from None


async def _require_target_type(connection, dataset_id, request):
    """A rename's or a clone's unit writes the source's values into the target, which took the source's type when the
    job was asked for (submit keeps it as `target_type`) and holds no value until the units write. Cleared, or pruned
    after a key's removal, and typed again, the target may have lost that type: the unit then fails the job. One row
    read in the unit's transaction, under the gate it holds, where a concrete type can't change. Returns the target's
    type, which the unit judges what it copies by where the source's record says another type. A job asked for before
    this check has no `target_type`: its target's record isn't compared, but where its source's type is no longer the
    target's, what it copies is judged all the same (rule 2.2, a job asked for before this release: the upgrade's
    repair may have given its source another type than its target's)."""
    given = request.get('target_type')
    found = await connection.fetchval(
        "SELECT field_type FROM dataset_fields WHERE dataset_id = $1 AND field_name = $2 AND origin <> 'system'",
        dataset_id,
        request['new_name'],
    )
    if given is not None and found != given:
        target = request['new_name']
        now = f'is {found} now' if found is not None else 'has no type now'
        raise TypeChangedMidJob(
            f"This unit wrote nothing (the units before it stay written): '{target}' took the type {given} when the "
            f'job was asked for, and {now}. Discard the job.',
            {'code': 'target_type_changed', 'field': target, 'given': given, 'found': found},
        )
    return found or 'unknown'


async def _mutate_local(connection, job, ids):
    """A set or tag job on a mirror's own fields (`@local.`): this unit writes local_metadata or local_tags only. The
    unit holds the field lifecycle gate shared (handler's publish); removed fields are unregistered by the job's last
    steps, which read the dataset in bounded windows and take the gate exclusively only to unregister."""
    request, dataset_id = job['args'], job['dataset_id']
    await local_writes.require_mirror(connection, dataset_id)  # it may have stopped since the job was queued
    await connection.execute("SELECT set_config('fridge.mirror_local', $1, TRUE)", str(dataset_id))
    if request['operation'] == 'tag':
        status = await connection.execute(
            """UPDATE samples SET local_tags = ARRAY(SELECT DISTINCT unnest(COALESCE(local_tags, '{}') || $3::text[])
                                              EXCEPT SELECT unnest($4::text[]))
               WHERE id = ANY($2::int[]) AND (dataset_id = $1) IS TRUE
                 AND (NOT COALESCE(local_tags, '{}') @> $3::text[] OR local_tags && $4::text[])""",
            dataset_id,
            ids,
            request['add_tags'],
            request['remove_tags'],
        )
        await local_writes.register_tags(connection, dataset_id, request['add_tags'], job['created_by'])
        await local_writes.finish(connection, dataset_id, ['tags'])
        return int(status.split()[-1])
    remove = request['remove_metadata_keys']
    if request.get('per_sample'):
        rows = await connection.fetch(
            """UPDATE samples s SET local_metadata = s.local_metadata || t.patch
               FROM bulk_job_targets t WHERE t.job_id = $1 AND t.sample_id = s.id
               AND s.id = ANY($3::int[]) AND (s.dataset_id = $2) IS TRUE RETURNING s.id, t.patch""",
            job['id'],
            dataset_id,
            ids,
        )
        by_sample, each = [(row['id'], row['patch']) for row in rows], 1
        written, count = [row['patch'] for row in rows], len(rows)
    else:
        status = await connection.execute(
            """UPDATE samples SET local_metadata = (local_metadata || $3::jsonb) - $4::text[]
               WHERE id = ANY($2::int[]) AND (dataset_id = $1) IS TRUE""",
            dataset_id,
            ids,
            request['metadata'],
            remove,
        )
        written = [{name: value for name, value in request['metadata'].items() if name not in remove}]
        count = int(status.split()[-1])
        by_sample, each = [(ids[0], written[0])], count
    if count:
        _judge_as_written(await local_writes.register(connection, dataset_id, written), by_sample, each, local=True)
    await local_writes.finish(connection, dataset_id, {name for patch in written for name in patch}, remove)
    return count


def _over_a_unit(dataset_id, sample_id, objects):
    """What ends a job whose last try deleted one sample, an image with its objects perhaps, and ran out of time: there
    is no smaller unit. The single delete (routers/datasets.py, delete_sample) has the request's time, not a unit's."""
    plural = '' if objects == 1 else 's'
    what = f'image {sample_id} with its {objects} object{plural}' if objects else f'sample {sample_id}'
    return (
        f'The last try held only {what} and still ran out of its {job_queue.PUBLISH_TIMEOUT_SECONDS:g} seconds. '
        f'Delete it by itself with dataset.delete_sample({sample_id}) '
        f'(DELETE /api/datasets/{dataset_id}/samples/{sample_id}), then resume this job.'
    )


def _over_a_window(candidates):
    """What ends a job whose last try to find samples among so many candidates (_find) ran out of time. Resume halves
    the window once more, unless it held one."""
    at_once = f'{candidates:,} candidates' if candidates > 1 else 'one candidate'
    further = (
        f'Resume goes on from here in smaller steps, {candidates // 2:,} at a time.'
        if candidates > 1
        else 'There is no smaller step: discard this job and ask again with a simpler filter, or with a list of ids.'
    )
    return (
        f'Finding the samples to change took longer than the {job_queue.PUBLISH_TIMEOUT_SECONDS:g} seconds a step has, '
        f'even at {at_once} at a time. Nothing has been changed. {further}'
    )


async def _delete(connection, job, ids, removed_fields, targeted, held):
    """Delete these samples and the objects of the images among them (0030), whose key would delete them with their
    images anyway: here they are counted, and their fields reach the caches. An object the job deletes itself, in this
    unit or a later one, counts as a deleted sample, one it doesn't as an object deleted with its image: each row once.
    `held` is told which sample this is, when it is one, and how many objects it has (_over_a_unit). Returns (deleted
    samples, objects deleted with their images)."""
    dataset_id = job['dataset_id']
    children = [
        row['id']
        for row in await connection.fetch(
            'SELECT id FROM samples WHERE parent_id=ANY($2::int[]) AND (dataset_id=$1) IS TRUE '
            'AND NOT id=ANY($2::int[]) ORDER BY id FOR UPDATE',
            dataset_id,
            ids,
        )
    ]
    if len(ids) == 1:
        held.update(sample_id=ids[0], objects=len(children))
    own = await targeted(children) if children else set()
    removed = await connection.fetch(
        'DELETE FROM samples WHERE id=ANY($2::int[]) AND (dataset_id=$1) IS TRUE RETURNING id, metadata',
        dataset_id,
        ids + children,
    )
    keys = {key for row in removed for key in row['metadata'] or {}}
    removed_fields.update(keys)
    await invalidate_values(connection, dataset_id, {'tags'} | keys)
    objects = len({row['id'] for row in removed} & (set(children) - own))
    return len(removed) - objects, objects


async def _mutate(connection, job, ids, removed_fields, targeted=None, held=None):
    from .routers import datasets

    request = job['args']
    operation = request['operation']
    dataset_id = job['dataset_id']
    if request.get('local'):
        return await _mutate_local(connection, job, ids)
    if operation == 'delete':
        # (samples, objects with their images)
        return await _delete(connection, job, ids, removed_fields, targeted, held)
    if operation == 'delete_embeddings':
        # Cascades remove the vectors' coordinates and queued projections; triggers keep map rank rows and counts.
        status = await connection.execute(
            'DELETE FROM embeddings WHERE dataset_id=$3 AND field_name=$1 AND sample_id=ANY($2::int[])',
            request['field_name'],
            ids,
            dataset_id,
        )
        deleted = int(status.split()[-1])
        if deleted and request.get('whole_field'):
            await connection.execute('SELECT bump_map_layout($1, $2)', dataset_id, request['field_name'])
            # The points' 3D places went with them: the map has no 3D layout until one is made again. A tile's map
            # is its patch scale's, which keeps one, a new one, while another of its tiles has places.
            scale = tile_scale(request['field_name'])
            renewed = scale and await connection.fetchval(
                'SELECT bump_map_layout3($1, $2) FROM embedding_layouts '
                'WHERE dataset_id = $1 AND field_name = $2 AND layout3_id IS NOT NULL AND EXISTS ('
                'SELECT 1 FROM embedding_coordinates WHERE dataset_id = $1 AND field_name = ANY($3::text[]) '
                'AND x3 IS NOT NULL)',
                dataset_id,
                scale,
                (scale_tiles(scale) or []) if scale else [],
            )
            if not renewed:
                await connection.execute(
                    'UPDATE embedding_layouts SET layout3_id = NULL, flat_projection = NULL '
                    'WHERE dataset_id = $1 AND field_name = $2 AND layout3_id IS NOT NULL',
                    dataset_id,
                    scale or request['field_name'],
                )
        return deleted
    if operation == 'tag':
        col = request['field_name'].replace('"', '""')
        status = await connection.execute(
            f'''UPDATE samples SET "{col}"=ARRAY(SELECT DISTINCT unnest(COALESCE("{col}",'{{}}') || $3::text[])
                    EXCEPT SELECT unnest($4::text[])),last_modified_at=NOW(),modified_by_user_id=$5
                WHERE id=ANY($2::int[]) AND (dataset_id=$1) IS TRUE AND (
                    NOT COALESCE("{col}",'{{}}') @> $3::text[] OR "{col}" && $4::text[])''',
            dataset_id,
            ids,
            request['add_tags'],
            request['remove_tags'],
            job['created_by'],
        )
        if request['add_tags']:
            await connection.execute(
                """INSERT INTO dataset_tags(dataset_id,field_name,tag,created_by_user_id,created_by_name,last_used_at)
                   SELECT $1,$2,unnest($3::text[]),$4,$5,NOW()
                   ON CONFLICT(dataset_id,field_name,tag) DO UPDATE SET last_used_at=EXCLUDED.last_used_at""",
                dataset_id,
                request['field_name'],
                request['add_tags'],
                job['created_by'],
                request.get('made_by'),  # a follower's edit: who made it there (routers/datasets.py tag_samples)
            )
        await invalidate_values(connection, dataset_id, [request['field_name']])
        return int(status.split()[-1])
    # A job queued before keys named as a sample's own fields were refused (field_registry.RESERVED_METADATA_KEYS)
    # leaves them out.
    protected = sorted(RESERVED_METADATA_KEYS)
    setting = {k: v for k, v in request.get('metadata', {}).items() if k not in RESERVED_METADATA_KEYS}
    names = set(setting) | set(request.get('remove_metadata_keys', []))
    if operation == 'set':
        if request.get('per_sample'):
            rows = await connection.fetch(
                """UPDATE samples s SET metadata=COALESCE(s.metadata,'{}') || (t.patch - $4::text[])
                   FROM bulk_job_targets t WHERE t.job_id=$1 AND t.sample_id=s.id
                   AND s.id=ANY($3::int[]) AND (s.dataset_id=$2) IS TRUE
                   RETURNING s.id, t.patch - $4::text[] AS patch""",
                job['id'],
                dataset_id,
                ids,
                protected,
            )
            written, each = [(row['id'], row['patch']) for row in rows], 1
            patches = [patch for _, patch in written]
            count = len(rows)
            names.update(key for patch in patches for key in patch)
        else:
            patch = {k: v for k, v in setting.items() if k not in request['remove_metadata_keys']}
            status = await connection.execute(
                """UPDATE samples SET metadata=(COALESCE(metadata,'{}') || $3::jsonb)-$4::text[]
                   WHERE id=ANY($2::int[]) AND (dataset_id=$1) IS TRUE""",
                dataset_id,
                ids,
                setting,
                request['remove_metadata_keys'],
            )
            patches, count = [patch], int(status.split()[-1])
            written, each = [(ids[0], patch)], count
        if count:
            _judge_as_written(await register_fields(connection, dataset_id, patches), written, each)
    else:
        field = request['field_name']
        names.add(field)
        expression = (
            'metadata-$3'
            if operation == 'clear'
            else (
                "(metadata-$3) || jsonb_build_object($4::text,metadata->$3)"
                if operation == 'rename'
                else "metadata || jsonb_build_object($4::text,metadata->$3)"
            )
        )
        values = [dataset_id, ids, field]
        if operation == 'clear':
            status = await connection.execute(
                f'UPDATE samples SET metadata={expression} WHERE id=ANY($2::int[]) AND (dataset_id=$1) IS TRUE '
                'AND (metadata ? $3) IS TRUE',
                *values,
            )
            count = int(status.split()[-1])
        else:
            target = request['new_name']
            refuse_column_keys([target])  # a rename queued before the refusal
            # After it: a target that names a sample's column has no record to check.
            target_type = await _require_target_type(connection, dataset_id, request)
            # The source's record, one row under the gate the unit holds, as the target's: while it says the type the
            # target took, the values are carried as they are, as the rename or clone in the request carries them
            # (rule 1.6), a field the upgrade left (a list among texts) included. Where it says another (a job asked
            # for before this release whose source the upgrade's repair retyped; a source cleared and written again as
            # another type while the job waits), what the unit copies is judged by the target's type, as a set unit
            # judges what it writes: a value that doesn't fit fails the job, and the unit rolls back.
            source_type = await connection.fetchval(
                'SELECT field_type FROM dataset_fields WHERE dataset_id = $1 AND field_name = $2 '
                "AND origin <> 'system'",
                dataset_id,
                field,
            )
            names.add(target)
            copied = await connection.fetch(
                f'UPDATE samples SET metadata={expression} WHERE id=ANY($2::int[]) AND (dataset_id=$1) IS TRUE '
                'AND (metadata ? $3) IS TRUE RETURNING id, metadata -> $4 AS value',
                *values,
                target,
            )
            count = len(copied)
            if (source_type or 'unknown') != target_type:
                _judge_as_written({target: target_type}, [(row['id'], {target: row['value']}) for row in copied], 1)
    if operation in ('rename', 'clone', 'clear'):
        await connection.execute(
            'SELECT record_stats_work($1,block,$3::text[]) FROM '
            '(SELECT DISTINCT id::bigint/4096 AS block FROM unnest($2::int[]) t(id)) b',
            dataset_id,
            ids,
            sorted(names),
        )
    # All writers acquire discovery rows before vocabulary rows (as ingest does).
    if operation == 'set':
        await append_discovery(connection, dataset_id, patches)
    elif operation in ('rename', 'clone'):
        await copy_discovery(connection, dataset_id, request['field_name'], request['new_name'])
    await invalidate_values(connection, dataset_id, names)
    if operation in ('rename', 'clone', 'clear'):
        going = {request['field_name']} if operation in ('rename', 'clear') else set()
        await datasets._invalidate_field_derivations(connection, dataset_id, names - going, going)
    return count


def _undecided(job):
    """Whether the job has still to find what it changes (_find): its filter holds a test that is DECIDED_ONCE, and it
    hasn't gone through all its candidates. A job that a release from before this had begun to work off (`cursor`) goes
    on as it began, unit by unit."""
    kept = job['checkpoint']
    return not ('decided' in kept or 'cursor' in kept) and _decides_once(job['args'].get('filters'))


def _listed(job):
    """Whether bulk_job_targets holds the samples the job may change: a list of ids sent, or what it found."""
    return job['args']['explicit'] or 'decided' in job['checkpoint']


def _unit_variants(job):
    """The predicates a unit tries in turn (field_kinds.retrying): the one compiled with the record of which kind of row
    has which field, if the job has one, then the one that skips nothing, which nothing refuses. Each as (SQL, its
    parameters, a fresh list). Older jobs used JSON-only parameters; preserve their resumability.

    The first one's guard (require_field_kinds, an InitPlan) runs once, in the statement's snapshot. A row the unit's
    SELECT ... FOR NO KEY UPDATE waits for is rechecked against the predicate after the wait, where a skipped test is
    the constant FALSE and the guard isn't evaluated again: a row given its first value of a skipped field by a
    transaction in flight when the unit started is left out, as it would be had that write committed just after the
    unit (READ COMMITTED). A later unit's guard sees the committed mark and runs the second predicate.

    Once the job has found its samples, one predicate: what is asked of them again (_own_conditions)."""
    request = job['args']
    if 'decided' in job['checkpoint']:
        return [(request['own_predicate'], _restore_value(request['typed_own_args']))]
    full = (
        request['predicate'],
        _restore_value(request['typed_predicate_args'])
        if 'typed_predicate_args' in request
        else list(request['predicate_args']),
    )
    if 'kinds_predicate' not in request:
        return [full]
    return [(request['kinds_predicate'], _restore_value(request['typed_kinds_predicate_args'])), full]


def _halved(rows, job):
    return max(1, rows // 2 ** min(job['failures'], 10))


def _sizes(job):
    """(the most rows of samples the job's next unit writes, the most candidates it looks at): what the checkpoint keeps
    from the last committed unit, halved for each failure since. A job from before they were kept has BATCH_SIZE."""
    kept = job['checkpoint']
    return _halved(kept.get('size', BATCH_SIZE), job), _halved(kept.get('window', BATCH_SIZE), job)


def _deciding(job):
    """The most candidates the job's next window looks at (_find): kept, and halved, as a unit's sizes are."""
    return _halved(job['checkpoint'].get('deciding', DECIDE_BATCH_SIZE), job)


def _targets(job, variant, ids):
    """The samples among `ids` that one of the job's predicates (_unit_variants) selects: the WHERE clause, its
    parameters, and where among them the ids are."""
    request = job['args']
    where, args = variant
    args = [*args, job['dataset_id'], ids, request.get('excluded_ids', [])]
    n = len(args)
    where += f' AND id=ANY(${n - 1}::int[]) AND (dataset_id=${n - 2}) IS TRUE AND NOT(id=ANY(${n}::int[]))'
    if request.get('selection_token'):
        args.append(request['selection_token'])
        where += f' AND id IN (SELECT sample_id FROM region_selections WHERE token=${len(args)})'
    if job['checkpoint'].get('spared'):  # images an earlier unit left to stay (_judged_before_its_objects)
        args.append(job['id'])
        where += (
            f' AND NOT EXISTS (SELECT 1 FROM bulk_job_targets t WHERE t.job_id=${len(args)} AND t.sample_id=samples.id)'
        )
    return where, args, n - 2


async def _fitting(connection, job, ids, size):
    """How many of these candidates, in id order, the unit takes: the samples the job selects among them are at most
    `size` rows, a delete's counted with the objects of its images (selected or not, they go too), or they are one
    sample. Read before the unit and without locks: what changes in between makes the unit longer or shorter, never
    wrong."""

    async def objects_of(images):
        found: dict = {}
        for row in await connection.fetch(
            'SELECT parent_id,id FROM samples WHERE parent_id=ANY($2::int[]) AND (dataset_id=$1) IS TRUE '
            'ORDER BY parent_id,id LIMIT $3',
            job['dataset_id'],
            images,
            size + 1,
        ):
            found.setdefault(row['parent_id'], set()).add(row['id'])
        return found

    async def selected(variant):
        where, args, _ = _targets(job, variant, ids)
        return {row['id'] for row in await connection.fetch(f'SELECT id FROM samples WHERE {where}', *args)}

    deletes = job['args']['operation'] == 'delete'
    objects = await objects_of(ids) if deletes else {}
    if len(set(ids).union(*objects.values())) <= size:
        return len(ids)
    # Not all of them fit: those the job doesn't select take no room.
    variants = _unit_variants(job)
    chosen = await field_kinds.retrying(variants, selected, savepoint=connection if len(variants) > 1 else None)
    if deletes and len(chosen) < len(ids):
        objects = await objects_of(sorted(chosen))
    taken: set = set()
    for position, sample_id in enumerate(ids):
        if sample_id in chosen:
            # Images and their objects are both in id order, so the unit is full before objects_of's limit cuts one off.
            rows = ({sample_id} | objects.get(sample_id, set())) - taken
            if taken and len(taken) + len(rows) > size:
                return position
            taken |= rows
    return len(ids)


async def _candidates(connection, job, after, limit):
    """The next samples, in id order, that the job may change: those on its list, or the dataset's."""
    if _listed(job):
        return await connection.fetch(
            'SELECT sample_id AS id FROM bulk_job_targets WHERE job_id=$1 AND sample_id>$2 '
            'AND sample_id<=$3 ORDER BY sample_id LIMIT $4',
            job['id'],
            after,
            job['barrier']['max_id'],
            limit,
        )
    # In id order without an ORDER BY here: the order is the function's own (backend/db/schema.sql, next_sample_ids).
    # PostgreSQL never takes a function with a SET clause into the statement around it, so its rows come out as it made
    # them. The job counts on it: the last of them is as far as it has looked.
    return await connection.fetch(
        'SELECT id FROM next_sample_ids($1,$2,$3,$4) id',
        job['dataset_id'],
        after,
        job['barrier']['max_id'],
        limit,
    )


async def _begin(connection, job):
    """What a unit, and a window of _find, takes and sets before it reads."""
    if not await connection.fetchval('SELECT pg_try_advisory_xact_lock_shared(20261016,$1)', job['dataset_id']):
        raise job_queue.QueueContended('Waiting for field definitions')
    # Deleted samples and vectors cascade to map coordinates, whose triggers take the per-dataset rank
    # fence (20261020) shared. Take it first, as they would: a full rank rebuild holds
    # 20261016 shared and then 20261020 exclusive, so waiting inside the cascade can deadlock.
    if job['args']['operation'] in ('delete', 'delete_embeddings') and not await connection.fetchval(
        'SELECT pg_try_advisory_xact_lock_shared(20261020,$1)',
        job['dataset_id'],
    ):
        raise job_queue.QueueContended('Waiting for a map rank rebuild')
    # Long ID lists (exclusions, `in` filters) bind as parameters. A generic plan scans
    # them linearly per row; a custom plan hashes them.
    await connection.execute('SET LOCAL plan_cache_mode = force_custom_plan')


async def _stop_on_a_stale_lasso(connection, job):
    """The last thing a delete's unit, and its window of _find, asks: whether its filter's lassos still select what
    they did when it was submitted."""
    if job['args']['operation'] not in stale_lassos.DESTRUCTIVE:
        return
    # After the delete, in its transaction: a new layout committed before this read is seen, and the unit
    # rolls back; one committed after it came after the delete's own reads. Jobs submitted before 2.11
    # are checked too: their lassos carry no id, so they stop once their map is laid out again.
    # The same for a region of a 3D layout the map lost meanwhile (its whole field was deleted).
    filters = job['args'].get('filters')
    stale = await stale_lassos.stale_maps(connection, job['dataset_id'], filters)
    without_3d = await stale_lassos.maps_without_3d_layout(connection, job['dataset_id'], filters)
    if stale or without_3d:
        raise stale_lassos.StaleLassoRefused(stale_lassos.stopped(stale, without_3d))


async def _count_candidates(pool, job):
    """How many candidates the job goes through, for what it says while it finds its samples. None, and the words do
    without, where counting a very large dataset takes longer than a statement may."""
    listed = _listed(job)
    with suppress(job_queue.QueueBusy):
        async with job_queue._transaction(pool) as connection:
            return await connection.fetchval(
                'SELECT count(*) FROM bulk_job_targets WHERE job_id=$1 AND sample_id<=$2'
                if listed
                else 'SELECT count(*) FROM samples WHERE dataset_id=$1 AND id<=$2',
                job['id'] if listed else job['dataset_id'],
                job['barrier']['max_id'],
            )
    return None


async def _find(pool, job):
    """One window of the first phase of a job whose filter holds a test that is DECIDED_ONCE. The samples it selects
    among the next candidates are written to bulk_job_targets in the transaction that moves the checkpoint, and nothing
    else is; a list of ids is there already, and those it doesn't select are taken out. After the last window the job
    works from that list. Judged unit by unit instead, a sample would match, or no longer match, by what the job itself,
    or the runner's upkeep, changed meanwhile."""
    request, checkpoint, limit = job['args'], dict(job['checkpoint']), _deciding(job)
    if 'candidates' not in checkpoint:
        checkpoint['candidates'] = await _count_candidates(pool, job)
    at_work = False  # on the window itself, which is what out_of_time speaks of

    async def publish(connection):
        nonlocal at_work
        began = time.monotonic()
        await _begin(connection, job)
        at_work = True
        ids = [row['id'] for row in await _candidates(connection, job, checkpoint.get('looked_at', 0), limit)]

        async def selected(variant):
            where, args, _ = _targets(job, variant, ids)
            return [row['id'] for row in await connection.fetch(f'SELECT id FROM samples WHERE {where}', *args)]

        variants = _unit_variants(job)
        savepoint = connection if len(variants) > 1 else None
        found = await field_kinds.retrying(variants, selected, savepoint=savepoint) if ids else []
        if request['explicit']:
            await connection.execute(
                'DELETE FROM bulk_job_targets WHERE job_id=$1 AND sample_id=ANY($2::int[])',
                job['id'],
                sorted(set(ids) - set(found)),
            )
        elif found:
            async with planned_for_any_values(connection, 'jobs'):  # the check of each row's job
                await connection.execute(
                    'INSERT INTO bulk_job_targets(job_id,sample_id) SELECT $1,unnest($2::int[])',
                    job['id'],
                    found,
                )
        if 'own_predicate' not in request:  # a job asked for under a release from before this
            from .routers import datasets

            array_columns = await datasets.get_dataset_array_columns(job['dataset_id'], connection)
            await connection.execute(
                'UPDATE jobs SET args=args||$2::jsonb WHERE id=$1',
                job['id'],
                _own_predicate(request['filters'], job['dataset_id'], array_columns),
            )
        await _stop_on_a_stale_lasso(connection, job)
        quick = time.monotonic() - began < job_queue.PUBLISH_TIMEOUT_SECONDS / 4  # as a unit's sizes grow
        looked, total = checkpoint.get('looked', 0) + len(ids), checkpoint['candidates']
        checkpoint.update(
            looked=looked,
            found=checkpoint.get('found', 0) + len(found),
            deciding=min(DECIDE_BATCH_SIZE, limit * 2) if quick else limit,
            **({'looked_at': ids[-1]} if len(ids) == limit else {'decided': True}),
        )
        # Written here and not left to the StepResult: only now is it known what the window looked at.
        await connection.execute(
            'UPDATE jobs SET progress_done=$2,progress_total=$3,message=$4 WHERE id=$1',
            job['id'],
            looked,
            total,
            f'Finding the samples to change: {looked:,}{"" if total is None else f" of {total:,}"} looked at. '
            'Nothing is changed yet.',
        )
        at_work = False

    return StepResult(
        checkpoint=checkpoint,
        result={_count_key(request['operation']): 0},
        publish=publish,
        out_of_time=lambda: _over_a_window(limit) if at_work else None,
    )


async def _leave_for_their_images(connection, job, objects):
    """Notes objects of the job's list beside their images on it, which later units delete. An object goes in its
    image's unit whatever has become of the two by then: the image may be spared, or the object moved to another."""
    await connection.execute(
        """UPDATE bulk_job_targets t SET patch=COALESCE(t.patch,'[]')||left_here.objects
           FROM (SELECT image,jsonb_agg(object) AS objects FROM unnest($2::int[],$3::int[]) u(image,object)
                 GROUP BY image) left_here
           WHERE t.job_id=$1 AND t.sample_id=left_here.image""",
        job['id'],
        [row['parent_id'] for row in objects],
        [row['id'] for row in objects],
    )


async def _left_for(connection, job, images):
    """The objects earlier units left for these images (_leave_for_their_images)."""
    rows = await connection.fetch(
        'SELECT object::int AS id FROM bulk_job_targets t, jsonb_array_elements(t.patch) object '
        'WHERE t.job_id=$1 AND t.sample_id=ANY($2::int[])',
        job['id'],
        images,
    )
    return {row['id'] for row in rows}


async def _judged_before_its_objects(connection, job, images):
    """Writes down images that stay, so that no later unit judges them once their objects are gone. Only for a delete
    that a release from before _find began unit by unit, by a filter that looks at other rows: its list can't be made
    any more, as some objects are gone. No new job comes here. This, and `spared` in _targets, can go at the next major
    version, when no such job can still be waiting or resumed."""
    await connection.execute(
        'INSERT INTO bulk_job_targets(job_id,sample_id) SELECT $1,unnest($2::int[]) ON CONFLICT DO NOTHING',
        job['id'],
        sorted(images),
    )


def handler(pool):
    async def measure(job):
        if job['kind'] != KIND or job['lane'] != 'user':
            raise ValueError('Bulk mutations require the user lane')
        _require_accepted(job)
        if _undecided(job):
            return await _find(pool, job)
        request = job['args']
        checkpoint = dict(job['checkpoint'])
        began = time.monotonic()
        size, window = _sizes(job)
        async with job_queue._transaction(pool) as connection:
            rows = await _candidates(connection, job, checkpoint.get('cursor', 0), window)
            if len(rows) > size or (rows and request['operation'] == 'delete'):
                rows = rows[: await _fitting(connection, job, [row['id'] for row in rows], size)]
        if not rows:
            # With the fields the job's request registered (_judge_set): one no sample holds goes again.
            names = list(
                dict.fromkeys(
                    [
                        *request.get('remove_metadata_keys', []),
                        *checkpoint.get('removed_fields', []),
                        *request.get('registered', []),
                    ],
                ),
            )
            if request['operation'] in ('rename', 'clear'):
                names.append(request['field_name'])
            index = checkpoint.get('pruned', 0)
            if index < len(names) and request.get('local'):
                # A mirror's own field (names without the prefix): one window of the walk per step, read outside the
                # gate (local_metadata has no index); only the unregister takes it. The field's row xmin when the
                # walk began is kept: a write of the field since touches the row, and the unregister then keeps it.
                after, mark = checkpoint.get('prune_after', 0), checkpoint.get('prune_mark')
                async with job_queue._transaction(pool) as connection:
                    if after == 0:
                        mark = await connection.fetchval(
                            'SELECT xmin::text FROM dataset_fields WHERE dataset_id=$1 AND field_name=$2',
                            job['dataset_id'],
                            LOCAL_PREFIX + names[index],
                        )
                    found, last = await local_writes.holds(connection, job['dataset_id'], names[index], after)
                done_name = {**checkpoint, 'pruned': index + 1, 'prune_after': 0, 'prune_mark': None}
                if found or mark is None:  # still held, or not registered at all
                    return StepResult(checkpoint=done_name)
                if last is not None:
                    return StepResult(checkpoint={**checkpoint, 'prune_after': last, 'prune_mark': mark})

                async def unregister_local(connection):
                    if not await connection.fetchval(
                        'SELECT pg_try_advisory_xact_lock(20261016,$1)',
                        job['dataset_id'],
                    ):
                        raise job_queue.QueueContended('Waiting to prune the field definition')
                    await local_writes.unregister(connection, job['dataset_id'], names[index], mark)

                return StepResult(checkpoint=done_name, publish=unregister_local)
            if index < len(names):

                async def prune(connection):
                    if not await connection.fetchval(
                        'SELECT pg_try_advisory_xact_lock(20261016,$1)',
                        job['dataset_id'],
                    ):
                        raise job_queue.QueueContended('Waiting to prune the field definition')
                    # The metadata GIN index answers key existence, including later arrivals.
                    # Do not let an empty-key probe become a whole-dataset sequential scan.
                    await connection.execute("SELECT set_config('fridge.bulk_dataset',$1,TRUE)", str(job['dataset_id']))
                    await connection.execute('SET LOCAL enable_seqscan=off')
                    if request['operation'] in ('rename', 'clear'):
                        present = await connection.fetchval(
                            'SELECT 1 FROM samples WHERE dataset_id=$1 AND metadata ? $2 LIMIT 1',
                            job['dataset_id'],
                            names[index],
                        )
                        if not present and request['operation'] == 'clear':
                            # A private field keeps its flag, for when the field comes back.
                            await forget_definitions(connection, job['dataset_id'], [names[index]])
                        elif not present:  # renamed: its definition, flag included, went with it
                            await connection.execute(
                                'DELETE FROM dataset_fields WHERE dataset_id=$1 AND field_name=$2',
                                job['dataset_id'],
                                names[index],
                            )
                        if not present:
                            await connection.execute(
                                'DELETE FROM dataset_field_stats WHERE dataset_id=$1 AND field_name=$2',
                                job['dataset_id'],
                                names[index],
                            )
                            if request['operation'] == 'rename' and names[index] == request['field_name']:
                                from .routers import datasets

                                await datasets._carry_segmentation_entries(
                                    connection,
                                    job['dataset_id'],
                                    names[index],
                                    None,
                                    keep_source=False,
                                )
                    else:
                        await prune_fields(connection, job['dataset_id'], [names[index]])

                return StepResult(checkpoint={**checkpoint, 'pruned': index + 1}, publish=prune)
            # Targets are job-owned and can be large: dispose in bounded units before success.
            async with job_queue._transaction(pool) as connection:
                targets = await connection.fetch(
                    'SELECT sample_id FROM bulk_job_targets WHERE job_id=$1 ORDER BY sample_id LIMIT $2',
                    job['id'],
                    _halved(BATCH_SIZE, job),
                )

            async def cleanup(connection):
                if targets:
                    await connection.execute(
                        'DELETE FROM bulk_job_targets WHERE job_id=$1 AND sample_id=ANY($2::int[])',
                        job['id'],
                        [r['sample_id'] for r in targets],
                    )
                else:
                    await connection.execute('DELETE FROM bulk_selection_pins WHERE job_id=$1', job['id'])

            count = checkpoint.get('affected', 0)
            operation = request['operation']
            result = {_count_key(operation): count}
            if operation == 'delete':
                result['objects_deleted'] = checkpoint.get('objects', 0)
            if operation in ('set', 'tag'):
                result['message'] = f"Updated {request.get('field_name', 'metadata')} for {count} samples"
            if operation == 'rename':
                result['promoted'] = False
            result.update(stale_lassos.named(request.get('stale_lassos'), request.get('maps_without_3d_layout')))
            return StepResult(
                checkpoint=checkpoint,
                finished=not targets,
                result=result,
                message='Bulk operation complete' if not targets else 'Cleaning up targets',
                publish=cleanup,
            )
        ids = [row['id'] for row in rows]
        if request['operation'] == 'set':
            async with pool.acquire(timeout=1) as connection:
                await require_free_space(
                    connection,
                    len(ids) * INGEST_ROW_BYTES,
                    f'setting metadata on {len(ids)} samples',
                )
        checkpoint.update(
            cursor=ids[-1],
            examined=checkpoint.get('examined', 0) + len(ids),
            last_unit_rows=len(ids),
            size=size,
            window=window,
        )

        progress = {_count_key(request['operation']): checkpoint.get('affected', 0)}
        held: dict = {}  # the one sample a delete's unit is at work on (_delete), until that work is done

        async def publish(connection):
            await _begin(connection, job)
            found_before = request['operation'] == 'delete' and 'decided' in job['checkpoint']
            left = await _left_for(connection, job, ids) if found_before else set()

            async def attempt(variant):
                """The unit with one of the job's predicates (_unit_variants); a refused one (require_field_kinds) left
                nothing behind (its savepoint), and the next is run."""
                where, args, at = _targets(job, variant, [*ids, *left])
                # PostgreSQL rechecks row predicates after waiting for a concurrent updater.
                # Nonmatches never get row locks (and never dirty their heap pages). Only delete changes
                # a key: edits leave FK writers (embeddings, hashes, scores) for matching rows unblocked.
                lock = 'FOR UPDATE' if request['operation'] == 'delete' else 'FOR NO KEY UPDATE'  # vectors keep keys
                selected = await connection.fetch(f'SELECT id FROM samples WHERE {where} ORDER BY id {lock}', *args)
                # Re-evaluate subqueries in a fresh snapshot too, retaining only locked rows.
                args[at] = [row['id'] for row in selected]
                recheck = f'SELECT id,parent_id FROM samples WHERE {where}'
                selected = await connection.fetch(recheck, *args) if selected else []
                removed = set(checkpoint.get('removed_fields', []))

                async def targeted(candidates):
                    """Those of these samples the job deletes itself, in this unit or a later one."""
                    test = list(args)
                    test[at] = candidates
                    extra = f" AND id <= {int(job['barrier']['max_id'])}"
                    if _listed(job):
                        test.append(job['id'])
                        extra += f' AND id IN (SELECT sample_id FROM bulk_job_targets WHERE job_id=${len(test)})'
                    rows = await connection.fetch(f'SELECT id FROM samples WHERE {where}{extra}', *test)
                    return {row['id'] for row in rows}

                if left:
                    # Those whose image is deleted here go with it, as its other objects do. The rest go by themselves.
                    here = {row['id'] for row in selected}
                    selected = [row for row in selected if row['id'] not in left or row['parent_id'] not in here]
                images = {row['parent_id'] for row in selected if (row['parent_id'] or 0) > ids[-1]}
                if images and request['operation'] == 'delete':
                    # Objects whose image comes in a later unit. If the job deletes it, they go with it, so that at
                    # every point, a cancel's included, an image is whole or gone. If not, they go now.
                    going = await targeted(sorted(images))
                    waiting = [row for row in selected if row['parent_id'] in going]
                    selected = [row for row in selected if row['parent_id'] not in going]
                    if waiting and found_before:
                        await _leave_for_their_images(connection, job, waiting)
                    if images - going and not _listed(job) and _decides_once(request.get('filters')):
                        await _judged_before_its_objects(connection, job, images - going)
                        checkpoint['spared'] = True
                if not selected:
                    return None, removed
                ids_now = [row['id'] for row in selected]
                return await _mutate(connection, job, ids_now, removed, targeted, held), removed

            variants = _unit_variants(job)
            outcome, removed_fields = await field_kinds.retrying(
                variants,
                attempt,
                savepoint=connection if len(variants) > 1 else None,
            )
            affected = objects = 0
            if outcome is not None:
                if request['operation'] == 'delete':
                    affected, objects = outcome
                    checkpoint['objects'] = checkpoint.get('objects', 0) + objects
                else:
                    affected = outcome
            await _stop_on_a_stale_lasso(connection, job)
            if removed_fields:
                checkpoint['removed_fields'] = sorted(removed_fields)
            checkpoint['affected'] = checkpoint.get('affected', 0) + affected
            progress[_count_key(request['operation'])] = checkpoint['affected']
            if request['operation'] == 'delete':
                progress['objects_deleted'] = checkpoint.get('objects', 0)
            if time.monotonic() - began < job_queue.PUBLISH_TIMEOUT_SECONDS / 4:
                # Quick, its reading included: twice as long is still under half its time. A unit that wrote less than
                # half its size (the filter left the rest out) doesn't say how long a full one takes: only how many
                # candidates the next one looks at grows, so such a stretch is crossed in large steps.
                checkpoint['window'] = min(BATCH_SIZE, window * 2)
                if (affected + objects) * 2 >= size:
                    checkpoint['size'] = min(BATCH_SIZE, size * 2)
            held.clear()

        return StepResult(
            checkpoint=checkpoint,
            done=checkpoint['examined'],
            total=checkpoint.get('found'),  # after _find, whose total was of what it looked at
            result=progress,
            message=f"{request['operation'].capitalize()}: examining captured samples",
            publish=publish,
            out_of_time=lambda: _over_a_unit(job['dataset_id'], **held) if held else None,
        )

    return measure
