"""Shared bulk coordinate write for the API and local projection worker."""

import json

# Last occurrence wins within a retried batch; PostgreSQL upsert cannot touch
# the same key twice. The joins preserve the existing cross-dataset/missing-key guard.
# Answers whether this is a new layout of the map (bump_map_layout): it moved a point already on the map, or it added
# points to a whole-image map whose point count (embedding_viz_meta, kept by the coordinate triggers) was 0, as after
# every sample of it was deleted. One key lookup, made only when the upload added points and moved none; a map with
# no count (a patch scale, a map never ranked) isn't asked. A whole-field delete gives the map a new id itself
# (bulk_jobs). An unchanged point isn't written, and a row the upsert updated has xmax set, one it inserted has 0.
SAVE_COORDINATES = """
WITH written AS (
INSERT INTO embedding_coordinates AS c (sample_id, field_name, x, y, dataset_id)
SELECT e.sample_id, e.field_name, v.x, v.y, $4
FROM (
    SELECT DISTINCT ON (sample_id) sample_id, x, y
    FROM unnest($1::int[], $2::float8[], $3::float8[]) WITH ORDINALITY AS u(sample_id, x, y, ord)
    ORDER BY sample_id, ord DESC
) v
JOIN samples s ON s.id = v.sample_id AND s.dataset_id = $4
JOIN embeddings e ON e.dataset_id = $4 AND e.sample_id = v.sample_id AND e.field_name = $5
ON CONFLICT (sample_id, field_name) DO UPDATE SET x = EXCLUDED.x, y = EXCLUDED.y
WHERE (c.x, c.y) IS DISTINCT FROM (EXCLUDED.x, EXCLUDED.y)
RETURNING c.xmax <> '0'::xid AS moved
), summary AS (
    SELECT COALESCE(bool_or(moved), FALSE) AS moved, COALESCE(bool_or(NOT moved), FALSE) AS added FROM written
)
-- The count as the statement found it: the insert above isn't visible here.
SELECT moved OR (added AND COALESCE(
    (SELECT total_points = 0 FROM embedding_viz_meta WHERE dataset_id = $4 AND field_name = $5),
    FALSE
))
FROM summary
"""

# Projection reads happen before model.transform. Hold a SHARE row lock while
# checking xmin and publishing, so a concurrent vector UPDATE either precedes
# this check or subsequently clears these coordinates and requeues the point.
# This lock creates no new embedding tuple or HNSW entry.
#
# $7 to $9: each point's place in the map's 3D layout, for a point that comes onto the map with one (the server's
# placement of a new sample, from its neighbours' 3D places). NULL arrays, or a NULL in them, for none: unnest fills
# the shorter arrays with NULLs. Only a new point takes them: one already on the map keeps the 3D place it has.
SAVE_PROJECTED_COORDINATES = """
WITH candidates AS MATERIALIZED (
    SELECT e.sample_id, e.field_name, e.xmin::text AS vector_version, v.x, v.y, v.expected_version, v.x3, v.y3, v.z3
    FROM (
        SELECT DISTINCT ON (sample_id) sample_id, x, y, expected_version, x3, y3, z3
        FROM unnest($1::int[], $2::float8[], $3::float8[], $6::text[], $7::float8[], $8::float8[], $9::float8[])
            WITH ORDINALITY AS u(sample_id, x, y, expected_version, x3, y3, z3, ord)
        ORDER BY sample_id, ord DESC
    ) v
    JOIN samples s ON s.id = v.sample_id AND s.dataset_id = $4
    JOIN embeddings e ON e.dataset_id = $4 AND e.sample_id = v.sample_id AND e.field_name = $5
    ORDER BY e.sample_id
    FOR SHARE OF e
)
INSERT INTO embedding_coordinates AS c (sample_id, field_name, x, y, dataset_id, x3, y3, z3)
SELECT sample_id, field_name, x, y, $4, x3, y3, z3 FROM candidates
WHERE expected_version IS NULL OR vector_version = expected_version
ON CONFLICT (sample_id, field_name) DO UPDATE SET x = EXCLUDED.x, y = EXCLUDED.y
WHERE (c.x, c.y) IS DISTINCT FROM (EXCLUDED.x, EXCLUDED.y)
"""

# The 3D places of points that are on the map (a point is on a map by its 2D place: this never adds one). Last
# occurrence wins, as above, and a place that is the point's already is not written. Answers how many of the samples
# given are on the map, how many places were written, whether a point that had a 3D place moved or a point that had
# none got one, and whether any point of the map had a 3D place before this write (`had_layout`): the caller tells
# from those whether this is a new 3D layout (bump_map_layout3).
#
# had_layout is read from the points, not from the map's layout3_id: the id stays when every place is lost (the
# field's vectors replaced, so each point was deleted and placed again), and the next layout must still be a new
# one. Every part of the statement reads the rows as they were before it, so the places it writes are not counted.
# One of the given points having had a place answers it at once; otherwise it is looked for among the map's other
# points, which reads all of them when none has one (2 s on a map of 3.7 million points, measured): for the first
# requests of a layout sent in many (two of them, measured on a packed map of a million points in batches of 5,000),
# as the places they write answer it for the rest.
SAVE_COORDINATES_3D = """
WITH given AS (
    SELECT DISTINCT ON (sample_id) sample_id, x3, y3, z3
    FROM unnest($1::int[], $2::float8[], $3::float8[], $4::float8[]) WITH ORDINALITY AS u(sample_id, x3, y3, z3, ord)
    ORDER BY sample_id, ord DESC
), before AS MATERIALIZED (
    SELECT c.sample_id, c.x3 IS NOT NULL AS had
    FROM embedding_coordinates c JOIN given g ON g.sample_id = c.sample_id
    WHERE c.dataset_id = $5 AND c.field_name = $6
    ORDER BY c.sample_id
    FOR UPDATE OF c
), written AS (
    UPDATE embedding_coordinates c SET x3 = g.x3, y3 = g.y3, z3 = g.z3
    FROM given g
    WHERE c.dataset_id = $5 AND c.field_name = $6 AND c.sample_id = g.sample_id
      AND (c.x3, c.y3, c.z3) IS DISTINCT FROM (g.x3, g.y3, g.z3)
    RETURNING c.sample_id
)
SELECT (SELECT count(*) FROM given) AS given,
       (SELECT count(*) FROM before) AS on_map,
       (SELECT count(*) FROM written) AS written,
       EXISTS (SELECT 1 FROM written w JOIN before b USING (sample_id) WHERE b.had) AS moved,
       EXISTS (SELECT 1 FROM written w JOIN before b USING (sample_id) WHERE NOT b.had) AS added,
       (EXISTS (SELECT 1 FROM before WHERE had)
        OR EXISTS (SELECT 1 FROM embedding_coordinates c
                   WHERE c.dataset_id = $5 AND c.field_name = $6 AND c.x3 IS NOT NULL)) AS had_layout
"""

# After a whole 3D layout was stored in one write (the server's own fit): the 3D place of every other point on the
# map goes. Such a point came onto the map while the layout was fitted and took its place from the layout being
# replaced; under the new layout's id it would be a point of another layout. It counts as not in the 3D layout.
CLEAR_OTHER_PLACES_3D = """
UPDATE embedding_coordinates c SET x3 = NULL, y3 = NULL, z3 = NULL
WHERE c.dataset_id = $1 AND c.field_name = $2 AND c.x3 IS NOT NULL AND NOT (c.sample_id = ANY($3::int[]))
"""

# A field with scheduled re-fits has one current model. Projection writes hold this
# row lock while checking it, so a re-fit's activation or publication orders against them: during a
# re-fit nothing is placed, and afterwards only the current model's results are accepted.
MAP_FENCE = """
SELECT m.model_id::text AS model_id, (j.state IN ('queued','running')) IS TRUE AS active
FROM embedding_map_state m LEFT JOIN jobs j ON j.id = m.active_job_id
WHERE m.dataset_id = $1 AND m.field_name = $2
FOR SHARE OF m
"""


class MapRefitActive(Exception):
    """A re-fit is active, or a full replacement is fenced by a queued re-fit."""


class MapModelChanged(Exception):
    """The coordinates were computed with a model that is no longer the field's current one."""


class MapManaged(Exception):
    """A manual replacement would invalidate the managed model."""


def check_map_identity(state, field_name, model_id=None, *, projected=True):
    """Permanent refusals take precedence over temporary activity or lock contention."""
    if state is None or state['model_id'] is None:
        return
    if not projected:
        raise MapManaged('This map is managed by scheduled re-fits; run a re-fit to change its layout.')
    if state['model_id'] != (str(model_id) if model_id else None):
        raise MapModelChanged(
            f"The map of '{field_name}' was re-fitted; project with its current model {state['model_id']}",
        )


async def check_map_fence(connection, dataset_id, field_name, model_id=None, *, projected=True):
    """Fence full replacements from admission; fence incremental writes only from activation.

    Incremental writes before activation are safe: the subsequent export and publication replace
    their coordinates. A managed map's state-row lock orders them against activation/publication.
    """
    # Publication takes the lifecycle gate (20261016) before the map row. Coordinate triggers
    # instead take the separate rank fence (20261020); take the lifecycle gate here first.
    await connection.execute('SELECT pg_advisory_xact_lock_shared(20261016, $1)', dataset_id)
    if not projected:
        await connection.execute(
            'SELECT pg_advisory_xact_lock_shared(hashtextextended($1, 0))',
            json.dumps(['map_refit', dataset_id, field_name]),
        )
    state = await connection.fetchrow(MAP_FENCE, dataset_id, field_name)
    check_map_identity(state, field_name, model_id, projected=projected)
    active = state is not None and state['active']
    if not projected:
        active = active or await connection.fetchval(
            "SELECT EXISTS(SELECT 1 FROM jobs WHERE kind='map_refit' AND dataset_id=$1 "
            "AND args->>'field'=$2 AND state IN ('queued','running'))",
            dataset_id,
            field_name,
        )
    if active:
        raise MapRefitActive(f"A map re-fit of '{field_name}' is in progress; new points are placed when it finishes")
