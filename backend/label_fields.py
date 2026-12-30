"""Overlay shape discovery and dataset-scoped label paths.

Writes only append to existing discovery caches. Statistics owns removals; a
missing cache is discovered only by the sidebar, never by filter compilation or writes.
Whatever list a cache holds is believed, so one is first kept only with the dataset's
lifecycle gate held alone, whole at that moment; every later write finds it there.
A dataset too large for the sidebar's scan gets its caches from a full statistics refresh.
"""

import asyncpg

LEGACY_GEOMETRY_FIELDS = frozenset({'detections', 'polygons'})
LEGACY_LABEL_FIELDS = LEGACY_GEOMETRY_FIELDS | {'ground_truth', 'predictions'}
VECTOR_CACHES = {
    '__detection_fields__': 'detections',
    '__polyline_fields__': 'polygons',
    '__keypoint_fields__': 'keypoints',
}
DISCOVERY_TYPES = {
    **VECTOR_CACHES,
    '__cuboid_fields__': 'cuboids',
    '__heatmap_fields__': 'heatmap',
    '__probability_fields__': 'class_probabilities',
    '__mask_overlay_fields__': 'segmentation',
    '__classification_fields__': 'classification',
}
# The caches whose members may be single objects or lists: a member is a label list only when the field is registered
# `list` (a masks list beside single masks, a classification list beside single classifications).
LIST_ONLY_CACHES = ('__classification_fields__', '__mask_overlay_fields__')
LABEL_CACHES = (*VECTOR_CACHES, *LIST_ONLY_CACHES)


def record_type(cache):
    """The type an overlay record's row has: `detection_index` for `__detection_fields__`."""
    return cache.removeprefix('__').removesuffix('_fields__') + '_index'


# The cache each kind overlay_type answers is kept in: a masks list joins the single masks' cache.
KIND_CACHES = {**{kind: cache for cache, kind in DISCOVERY_TYPES.items()}, 'masks': '__mask_overlay_fields__'}
# No other sidebar scan has a server-side limit. Match statistics measurements' 10 s budget.
DISCOVERY_TIMEOUT_MS = 10_000
# Applied to an object, never a string element (JSONB's ? also matches strings).
BBOX_SQL = "COALESCE(jsonb_typeof(value->0->'bbox') IN ('object','array'), FALSE)"
VECTOR_SQL = {
    'detections': f"value->0->>'_type' IS DISTINCT FROM 'cuboid' AND {BBOX_SQL}",
    'keypoints': f"NOT {BBOX_SQL} AND value->0->>'_type' = 'keypoints'",
    'polygons': f"NOT {BBOX_SQL} AND value->0->>'_type' IS DISTINCT FROM 'keypoints' "
    "AND value->0->>'_type' IS DISTINCT FROM 'cuboid' "
    "AND (jsonb_typeof(value->0->'points')='array' OR jsonb_typeof(value->0->'paths')='array')",
}


def overlay_type(value):
    """Match frontend detectLabelType, including its precedence."""
    if isinstance(value, dict):
        if value.get('type') == 'heatmap':
            return 'heatmap'
        if value.get('type') == 'class_probabilities':
            return 'class_probabilities'
        if value.get('_type') == 'cuboid':
            return None
        if 'maskPath' in value:
            return 'segmentation'
        return 'classification' if 'label' in value else None
    if not isinstance(value, list) or not value or not isinstance(value[0], dict):
        return None
    first = value[0]
    if first.get('_type') == 'cuboid':
        return 'cuboids'
    if isinstance(first.get('bbox'), (dict, list)):
        return 'detections'
    if first.get('_type') == 'keypoints':
        return 'keypoints'
    if isinstance(first.get('points'), list) or isinstance(first.get('paths'), list):
        return 'polygons'
    if 'maskPath' in first:
        return 'masks'
    return 'classification' if 'label' in first else None


async def append_discovery(connection, dataset_id, metadata):
    from .field_registry import RESERVED_METADATA_KEYS  # (field_registry imports this module)

    members: dict[str, set[str]] = {}
    for row in metadata:
        for name, value in row.items():
            if name in RESERVED_METADATA_KEYS:  # a stored key named as a sample's own field is no field
                continue
            kind = overlay_type(value)
            if kind is None or (kind == 'segmentation' and name == 'segmentation'):
                continue
            if kind == 'classification' and name in LEGACY_GEOMETRY_FIELDS:
                continue
            members.setdefault(KIND_CACHES[kind], set()).add(name)
    # Deterministic lock order; skip unchanged rows, including their xmin token.
    for cache, names in sorted(members.items()):
        await connection.execute(
            """UPDATE dataset_field_stats SET unique_values = ARRAY(
                   SELECT DISTINCT unnest(unique_values || $3::text[]) ORDER BY 1)
               WHERE dataset_id=$1 AND field_name=$2 AND unique_values IS NOT NULL
                 AND NOT unique_values @> $3::text[]""",
            dataset_id,
            cache,
            sorted(names),
        )


async def copy_discovery(connection, dataset_id, source, target):
    """A rename/clone has the source's known shapes without scanning samples."""
    await connection.fetch(
        'SELECT field_name FROM dataset_field_stats WHERE dataset_id=$1 AND field_name=ANY($4::text[]) '
        'AND $2=ANY(unique_values) AND NOT $3=ANY(unique_values) ORDER BY field_name FOR UPDATE',
        dataset_id,
        source,
        target,
        sorted(DISCOVERY_TYPES),
    )
    await connection.execute(
        """UPDATE dataset_field_stats SET unique_values = ARRAY(
               SELECT DISTINCT unnest(unique_values || ARRAY[$3::text]) ORDER BY 1)
           WHERE dataset_id=$1 AND field_name=ANY($4::text[])
             AND $2=ANY(unique_values) AND NOT $3=ANY(unique_values)""",
        dataset_id,
        source,
        target,
        sorted(DISCOVERY_TYPES),
    )


DISCOVERY_SQL = {
    cache: "jsonb_typeof(value)='array' AND jsonb_typeof(value->0)='object' AND " + VECTOR_SQL[kind]
    for cache, kind in VECTOR_CACHES.items()
}
DISCOVERY_SQL.update(
    {
        '__cuboid_fields__': "jsonb_typeof(value)='array' AND jsonb_typeof(value->0)='object' "
        "AND value->0->>'_type'='cuboid'",
        '__heatmap_fields__': "jsonb_typeof(value)='object' AND value->>'type'='heatmap'",
        '__probability_fields__': "jsonb_typeof(value)='object' AND value->>'type'='class_probabilities'",
        # A single mask (an object; the name `segmentation` is the single mask's own) or a masks list (a list whose
        # first element has a maskPath and is no box, keypoints, polyline or cuboid).
        '__mask_overlay_fields__': "(jsonb_typeof(value)='object' AND value ? 'maskPath' AND key<>'segmentation' "
        "AND value->>'type' IS DISTINCT FROM 'heatmap') OR "
        "(jsonb_typeof(value)='array' AND jsonb_typeof(value->0)='object' AND value->0 ? 'maskPath' "
        f"AND NOT {BBOX_SQL} AND jsonb_typeof(value->0->'points') IS DISTINCT FROM 'array' "
        "AND jsonb_typeof(value->0->'paths') IS DISTINCT FROM 'array' "
        "AND value->0->>'_type' IS DISTINCT FROM 'cuboid' AND value->0->>'_type' IS DISTINCT FROM 'keypoints')",
        '__classification_fields__': """key NOT IN ('detections','polygons') AND (
        (jsonb_typeof(value)='object' AND value ? 'label'
         AND value->>'_type' IS DISTINCT FROM 'cuboid' AND NOT value ? 'maskPath'
         AND value->>'type' IS DISTINCT FROM 'heatmap') OR
        (jsonb_typeof(value)='array' AND jsonb_typeof(value->0)='object' AND value->0 ? 'label'
         AND NOT COALESCE(jsonb_typeof(value->0->'bbox') IN ('object','array'), FALSE)
         AND jsonb_typeof(value->0->'points') IS DISTINCT FROM 'array'
         AND jsonb_typeof(value->0->'paths') IS DISTINCT FROM 'array'
         AND value->0->>'_type' IS DISTINCT FROM 'cuboid'
         AND value->0->>'_type' IS DISTINCT FROM 'keypoints' AND NOT value->0 ? 'maskPath'))""",
    },
)


# The fields of a dataset's samples with this overlay's shape. A stored key named as a sample's own field
# (RESERVED_METADATA_KEYS, $2) is no field, whatever its value looks like. `source`: which samples `s`.
def _shape_scan(cache, source='samples s'):
    return (
        f'SELECT DISTINCT key AS field FROM {source}, jsonb_each(s.metadata) AS je(key,value) '
        f'WHERE s.dataset_id=$1 AND ({DISCOVERY_SQL[cache]}) AND NOT (key = ANY($2::text[])) ORDER BY key'
    )


async def names_uncounted(connection, dataset_id, cache, since=None):
    """The fields of this overlay in the blocks of samples with changes no statistics run has counted; `since`: only the
    changes committed after that snapshot. For whoever keeps a record behind the lifecycle gate held alone: no writer is
    open, so these and what was measured before are the whole record. None where it can't be told: too much changed to
    read in QUEUE_LOOK_SECONDS, or, for a measurement (no `since`), a field the dataset has was defined anew, or a
    full measurement asked for: a measurement reads the fields defined when it is made."""
    from .field_registry import QUEUE_LOOK_SECONDS, RESERVED_METADATA_KEYS  # (field_registry imports this module)

    # Block -1: a change of a field's definition (its name), or a full measurement asked for (no name).
    rows = await connection.fetch(
        """SELECT DISTINCT block_id, block_id<0 AND (field_names IS NULL OR EXISTS(
                      SELECT 1 FROM dataset_fields WHERE dataset_id=$1 AND field_name=ANY(field_names)
                        AND origin='metadata')) AS defined_anew
           FROM dataset_stats_pending WHERE dataset_id=$1
             AND ($2::text IS NULL OR NOT txid_visible_in_snapshot(transaction_id,$2::text::txid_snapshot))""",
        dataset_id,
        since,
    )
    if since is None and any(row['defined_anew'] for row in rows):
        return None
    blocks = [row['block_id'] for row in rows if row['block_id'] >= 0]
    if not blocks:
        return []
    try:
        async with connection.transaction():  # a savepoint: running out of time leaves the transaction usable
            previous = await connection.fetchval("SELECT current_setting('statement_timeout')")
            # New writers stand behind the gate meanwhile: no longer than one queues there before it looks again.
            await connection.execute(f"SET LOCAL statement_timeout='{QUEUE_LOOK_SECONDS}s'")
            found = await connection.fetch(
                _shape_scan(
                    cache,
                    'unnest($3::bigint[]) block JOIN samples s ON s.id >= block*4096 AND s.id < block*4096+4096',
                ),
                dataset_id,
                sorted(RESERVED_METADATA_KEYS),
                blocks,
            )
            await connection.execute("SELECT set_config('statement_timeout',$1,TRUE)", previous)
    except asyncpg.QueryCanceledError:
        return None
    return [row['field'] for row in found]


async def _keep_record(connection, dataset_id, cache, found, since):
    """Keep what an opened page's scan found as the dataset's record of this overlay, and answer with the record. Only
    behind the lifecycle gate held alone (tried, never waited for), with what was written since the scan's snapshot
    `since` added: from the blocks a run has counted meanwhile, and from the changes none has. Otherwise (a writer is
    open, or too much changed) nothing is kept, and the answer is what the scan found: a record that lacks an overlay
    would be believed."""
    from .field_registry import _briefly_try_lifecycle  # (field_registry imports this module)

    if not await _briefly_try_lifecycle(connection, dataset_id, 'pg_try_advisory_xact_lock'):
        return found
    uncounted = await names_uncounted(connection, dataset_id, cache, since)
    if uncounted is None:
        return found
    return await connection.fetchval(
        """INSERT INTO dataset_field_stats (dataset_id,field_name,field_type,unique_values)
           SELECT $1,$2,$3,ARRAY(SELECT unnest($4::text[]) UNION SELECT unnest(unique_values)
               FROM dataset_block_field_stats WHERE dataset_id=$1 AND field_name=$2 ORDER BY 1)
           ON CONFLICT (dataset_id,field_name) DO UPDATE SET
           unique_values=ARRAY(SELECT DISTINCT unnest(
               EXCLUDED.unique_values || COALESCE(dataset_field_stats.unique_values,'{}')) ORDER BY 1),
           field_type=EXCLUDED.field_type RETURNING unique_values""",
        dataset_id,
        cache,
        record_type(cache),
        [*found, *uncounted],
    )


async def discover_fields(pool, dataset_id, cache, cached=None):
    """Sidebar-only, cross-worker single flight per dataset/cache; empty lists are hits.

    The transaction-scoped advisory lock covers the second cache check, scan and
    publication on one connection. Cancellation/errors release it and SET LOCAL.
    Writers do not take this lock: a record is kept only while none is open (_keep_record),
    and append-only publication preserves the entries of those that come after.
    A scan that runs out of time is handed to statistics (fill_by_statistics), and while
    that full refresh is queued or running on a measured dataset, loads skip the scan.
    """
    from . import statistics  # statistics imports field_registry, which imports this module

    if cached is not None and cached.get('unique_values') is not None:
        return cached['unique_values']
    scanning = False
    try:
        async with pool.acquire() as connection, connection.transaction():
            await connection.execute(f"SET LOCAL statement_timeout='{DISCOVERY_TIMEOUT_MS}ms'")
            await connection.execute(
                'SELECT pg_advisory_xact_lock(hashtextextended($1,0))',
                f'overlay-discovery:{dataset_id}:{cache}',
            )
            fresh = await connection.fetchrow(
                'SELECT unique_values FROM dataset_field_stats WHERE dataset_id=$1 AND field_name=$2',
                dataset_id,
                cache,
            )
            if fresh is not None and fresh['unique_values'] is not None:
                return fresh['unique_values']
            # The full refresh publishes it. A new dataset's first refresh is full too, but still scanned for, so
            # its overlay types show before that refresh ends.
            if await connection.fetchval(
                'SELECT COALESCE((SELECT initialized FROM dataset_stats_state WHERE dataset_id=$1),FALSE) '
                f'AND EXISTS({statistics.FULL_REFRESH_ACTIVE})',
                dataset_id,
            ):
                return []
            from .field_registry import RESERVED_METADATA_KEYS  # (field_registry imports this module)

            since = await connection.fetchval('SELECT txid_current_snapshot()::text')  # before the scan's own
            scanning = True
            rows = await connection.fetch(_shape_scan(cache), dataset_id, sorted(RESERVED_METADATA_KEYS))
            scanning = False
            fields = [row['field'] for row in rows]
            # A sealing dataset remains readable. Roll back just publication if sealing races us.
            try:
                async with connection.transaction():
                    return await _keep_record(connection, dataset_id, cache, fields, since)
            except asyncpg.ObjectNotInPrerequisiteStateError:
                pass
            return fields
    except asyncpg.QueryCanceledError as error:
        # Only the scan's own timeout: waiting for another load's scan, or a manual cancel, is no reason to refresh.
        # Both are SQLSTATE 57014, told apart by the server's English message: with lc_messages in another language
        # nothing is handed off, and the timeout logs as before.
        if scanning and 'statement timeout' in str(error):
            try:
                await fill_by_statistics(pool, dataset_id, cache)
            except Exception as refused:
                print(
                    f'[field-stats] Discovering {cache} for dataset {dataset_id} timed out, '
                    f'and statistics refused it: {refused}',
                )
        else:
            print(f'[field-stats] Failed to discover {cache} for dataset {dataset_id}: {error}')
        return []
    except Exception as error:
        print(f'[field-stats] Failed to discover {cache} for dataset {dataset_id}: {error}')
        return []


async def fill_by_statistics(pool, dataset_id, cache):
    """The sidebar's scan ran out of time: a large dataset with no cache yet, as after an upgrade that adds a cache
    type. A full statistics refresh measures the dataset block by block with today's shapes, with no limit on the
    whole, and publishes every cache. One queued or running is enough, and one that ended in the last hour without
    publishing the cache isn't repeated: it would end the same way, once per load."""
    from . import statistics  # statistics imports field_registry, which imports this module

    ended = await pool.fetchrow(
        """SELECT id, state, finished_at FROM jobs WHERE kind=$1 AND dataset_id=$2 AND (barrier->>'full')::boolean
             AND state IN ('succeeded','failed','cancelled') AND finished_at > clock_timestamp() - interval '1 hour'
           ORDER BY finished_at DESC LIMIT 1""",
        statistics.KIND,
        dataset_id,
    )
    if ended is not None:
        print(
            f'[field-stats] Discovering {cache} for dataset {dataset_id} took over {DISCOVERY_TIMEOUT_MS} ms; '
            f"full statistics job {ended['id']} ended {ended['state']} at {ended['finished_at']:%Y-%m-%d %H:%M:%S} "
            'without publishing it, so none is queued again until an hour after that',
        )
        return
    job = await statistics.request_refresh(pool, dataset_id, force=True, unless_full_active=True)
    print(
        f'[field-stats] Discovering {cache} for dataset {dataset_id} took over {DISCOVERY_TIMEOUT_MS} ms; '
        f"statistics job {job['id']} publishes it",
    )


class DatasetArrayColumns(set):
    """Native array names plus the schema context needed by synchronous SQL builders."""

    def __init__(
        self,
        columns=(),
        *,
        label_fields=LEGACY_LABEL_FIELDS,
        registered=(),
        list_fields=(),
        promoted_numeric=(),
        datetime_fields=(),
        promoted_datetime=(),
        unrecorded=(),
    ):
        super().__init__(columns)
        self.label_fields = set(label_fields)
        self.registered = set(registered)
        # Registered list fields: read paths treat them as element paths even before discovery
        # has cached them (a new dataset, a deploy, a restore). Writes and statistics use
        # label_fields only, so plain lists still get no `.label` vocabulary.
        self.list_fields = set(list_fields)
        # Promoted numeric fields (as datasets.get_promoted_numeric_fields): every value is a number, so the filter
        # compiler compares a numeric string with them as a number, whether or not its caller passed that set.
        self.promoted_numeric = set(promoted_numeric)
        # Fields declared datetime (a mirror's `@local.` ones included): the compiler compares their instants
        # (backend/datetimes.py). Promoted ones have their index on the instant and are compared through it.
        self.datetime_fields = set(datetime_fields)
        self.promoted_datetime = set(promoted_datetime)
        # The list fields while an overlay record is not made yet (_keep_record), which could name any of them.
        self.unrecorded = set(unrecorded)

    @property
    def may_have_labels(self):
        """The fields whose `.label` list a write has to tell, where there is one."""
        return self.label_fields | self.unrecorded


def label_path(field, columns=None):
    """A registered dotted key always wins over a derived element path."""
    if field in getattr(columns, 'registered', ()) or '.' not in field:
        return None
    parent, sub = field.rsplit('.', 1)
    labels = getattr(columns, 'label_fields', LEGACY_LABEL_FIELDS)
    known = parent in labels or parent in getattr(columns, 'list_fields', ())
    return (parent, sub) if known else None


async def label_context(connection, dataset_id, columns=()):
    """Filter/write context is cache-only; discovery belongs exclusively to field-stats."""
    from .field_registry import leftover_row_sql  # (field_registry imports this module)

    registered = await connection.fetch(
        "SELECT field_name, field_type, is_promoted FROM dataset_fields WHERE dataset_id=$1 AND origin<>'system' "
        f"AND NOT {leftover_row_sql()}",  # a metadata field an older release left under a sample's own field's name
        dataset_id,
    )
    lists = {row['field_name'] for row in registered if row['field_type'] == 'list'}
    numbers = ('number', 'float', 'int', 'integer')
    promoted = {row['field_name'] for row in registered if row['is_promoted']}
    promoted_numeric = {row['field_name'] for row in registered if row['is_promoted'] and row['field_type'] in numbers}
    datetimes = {row['field_name'] for row in registered if row['field_type'] == 'datetime'}
    promoted_datetime = {name for name in datetimes if name in promoted}
    rows = await connection.fetch(
        'SELECT field_name, unique_values FROM dataset_field_stats WHERE dataset_id=$1 AND field_name=ANY($2::text[])',
        dataset_id,
        list(LABEL_CACHES),
    )
    labels = set(LEGACY_LABEL_FIELDS)
    recorded = sum(row['unique_values'] is not None for row in rows) == len(LABEL_CACHES)
    for row in rows:
        members = set(row['unique_values'] or [])
        if row['field_name'] in LIST_ONLY_CACHES:
            members &= lists  # single classification objects and single masks are overlays, not label lists
        labels.update(members)
    return DatasetArrayColumns(
        columns,
        label_fields=labels,
        registered=[row['field_name'] for row in registered],
        list_fields=lists,
        promoted_numeric=promoted_numeric,
        datetime_fields=datetimes,
        promoted_datetime=promoted_datetime,
        unrecorded=() if recorded else lists,
    )
