"""Shared bulk coordinate write for the API and local projection worker."""

import json
import re
from typing import Optional

# Last occurrence wins within a retried batch; PostgreSQL upsert cannot touch
# the same key twice. The joins preserve the existing cross-dataset/missing-key guard.
# Answers whether this is a new layout of the map (bump_map_layout): it moved a point already on the map, or it added
# points to a whole-image map whose point count (embedding_viz_meta, kept by the coordinate triggers) was 0, as after
# every sample of it was deleted. One key lookup, made only when the upload added points and moved none; a map with
# no count (a patch scale, a map never ranked) isn't asked. A whole-field delete gives the map a new id itself
# (bulk_jobs). An unchanged point isn't written, and a row the upsert updated has xmax set, one it inserted has 0.
# Answers `moved` and `added` too, which an upload onto a flat map is judged by.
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
)) AS new_layout, moved, added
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
#
# On a flat map (embedding_layouts.flat_projection, read here) x, y are the flat view of the 3D place given and the
# ones given are not used; x, y, x3, y3, z3 are written together, also on a point already there, or not at all (no 3D
# place given). On any other map a point given without x, y is not written: it was placed for a map that was flat.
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
), flat AS (
    SELECT flat_projection FROM embedding_layouts
    WHERE dataset_id = $4 AND field_name = $5 AND flat_projection IS NOT NULL
), placed AS (
    SELECT c.*, f.flat_projection IS NOT NULL AS on_flat, flat_place(c.x3, c.y3, c.z3, f.flat_projection) AS view
    FROM candidates c LEFT JOIN flat f ON TRUE
)
INSERT INTO embedding_coordinates AS c (sample_id, field_name, x, y, dataset_id, x3, y3, z3)
SELECT sample_id, field_name, CASE WHEN on_flat THEN view[1] ELSE x END, CASE WHEN on_flat THEN view[2] ELSE y END,
       $4, x3, y3, z3
FROM placed
WHERE (expected_version IS NULL OR vector_version = expected_version)
  AND CASE WHEN on_flat THEN x3 ELSE x END IS NOT NULL
ON CONFLICT (sample_id, field_name) DO UPDATE SET x = EXCLUDED.x, y = EXCLUDED.y,
    x3 = CASE WHEN EXISTS (SELECT 1 FROM flat) THEN EXCLUDED.x3 ELSE c.x3 END,
    y3 = CASE WHEN EXISTS (SELECT 1 FROM flat) THEN EXCLUDED.y3 ELSE c.y3 END,
    z3 = CASE WHEN EXISTS (SELECT 1 FROM flat) THEN EXCLUDED.z3 ELSE c.z3 END
WHERE (c.x, c.y) IS DISTINCT FROM (EXCLUDED.x, EXCLUDED.y)
   OR (EXISTS (SELECT 1 FROM flat) AND (c.x3, c.y3, c.z3) IS DISTINCT FROM (EXCLUDED.x3, EXCLUDED.y3, EXCLUDED.z3))
"""

# A patch scale ('clip_patch_4x4') has no rows of its own: its points are those of its tiles, the fields
# <scale>_r<row>c<column> of its grid and no others. For 3D they are named one by one, never matched by LIKE, whose `_`
# is a wildcard (clip_patch_1x1 would take clip_patch_1x16's tiles).
_TILE = re.compile(r'(.*_patch_[0-9]+x[0-9]+)_r[0-9]+c[0-9]+', re.DOTALL)
_SCALE = re.compile(r'.*_patch_([0-9]+)x([0-9]+)', re.DOTALL)


def tile_scale(field: str) -> Optional[str]:
    """The patch scale a tile's field belongs to, or None for a field that is no tile."""
    tile = _TILE.fullmatch(field)
    return tile.group(1) if tile else None


# The most tiles a patch scale may have here. A scale's tiles are named from its grid, and the grid is whatever a
# request's field name says: `x_patch_99999x99999` would have the server write ten billion names before anything asked
# whether such a map exists. 64 x 64 is sixteen times the tiles of the largest grid in use (16 x 16).
MOST_TILES = 4096


def scale_tiles(field: str) -> Optional[list[str]]:
    """The field names of a patch scale's tiles, row by row: its whole grid, as its name gives it. None for a name
    that is no patch scale's (also one that only looks like it: a line break after it, digits that are not 0 to 9) and
    for a grid of more than MOST_TILES tiles, which is none that has a 3D layout."""
    grid = _SCALE.fullmatch(field)
    if not grid or len(grid.group(1)) > 4 or len(grid.group(2)) > 4:
        return None
    rows, columns = int(grid.group(1)), int(grid.group(2))
    if not 0 < rows * columns <= MOST_TILES:
        return None
    return [f'{field}_r{row}c{column}' for row in range(rows) for column in range(columns)]


# The 3D places of points that are on the map (a point is on a map by its 2D place: this never adds one). Last
# occurrence wins, as above, and a place that is the point's already is not written. Answers how many of the samples
# given are on the map, how many places were written, whether a point that had a 3D place moved or a point that had
# none got one, and whether any point of the map had a 3D place before this write (`had_layout`): the caller tells
# from those whether this is a new 3D layout (bump_map_layout3).
#
# The map is the field's ($6), or for a tile its whole scale ($7: the map's fields), whose one 3D layout it is.
#
# had_layout is read from the points, not from the map's layout3_id: the id stays when every place is lost (the
# field's vectors replaced, so each point was deleted and placed again), and the next layout must still be a new
# one. Every part of the statement reads the rows as they were before it, so the places it writes are not counted.
# One of the given points having had a place answers it at once, and so does another tile of one of the given samples
# (a scale uploaded tile by tile, found by the primary key); otherwise it is looked for among the map's other
# points, which reads all of them when none has one (2 s on a map of 3.7 million points, measured): for the first
# requests of a layout sent in many (two of them, measured on a packed map of a million points in batches of 5,000),
# as the places they write answer it for the rest.
#
# Each sample given is looked up by the primary key (OFFSET 0 keeps it one look-up a sample) and its row locked, in
# the order of the samples; the rows are then written through that key, by an upsert that always meets its row (it
# is locked, so it cannot go) and updates the three columns. A join of the samples given to the map's rows left the
# planner the choice of where to begin, and with no statistics of the field yet (a first map, or a field added since
# the table was last analysed, which is what a fit of both layouts meets: the 3D places come seconds after the 2D
# ones) it began at the map: measured for 10,000 places on a map of 50,000, 4.8 s and 3.5 s
# against 0.12 s with statistics, and once 45 s. And the rows are not written by their address: after a wait for
# another write of a row, the lock holds the row's new version, which this statement's own snapshot does not see, so
# a write by address stores nothing there and says nothing (a tile's writers are not kept apart by a lock of their
# own).
SAVE_COORDINATES_3D = """
WITH given AS (
    SELECT DISTINCT ON (sample_id) sample_id, x3, y3, z3
    FROM unnest($1::int[], $2::float8[], $3::float8[], $4::float8[]) WITH ORDINALITY AS u(sample_id, x3, y3, z3, ord)
    ORDER BY sample_id, ord DESC
), before AS MATERIALIZED (
    SELECT g.sample_id, g.x3, g.y3, g.z3, point.x, point.y, point.had, point.same
    FROM given g
    CROSS JOIN LATERAL (
        SELECT c.x, c.y, c.x3 IS NOT NULL AS had,
               (c.x3, c.y3, c.z3) IS NOT DISTINCT FROM (g.x3, g.y3, g.z3) AS same
        FROM embedding_coordinates c
        WHERE c.sample_id = g.sample_id AND c.field_name = $6 AND c.dataset_id = $5
        OFFSET 0
        FOR UPDATE OF c
    ) point
), written AS (
    INSERT INTO embedding_coordinates AS c (sample_id, field_name, x, y, dataset_id, x3, y3, z3)
    SELECT b.sample_id, $6, b.x, b.y, $5, b.x3, b.y3, b.z3
    FROM before b
    WHERE NOT b.same
    ORDER BY b.sample_id
    ON CONFLICT (sample_id, field_name) DO UPDATE SET x3 = EXCLUDED.x3, y3 = EXCLUDED.y3, z3 = EXCLUDED.z3
    RETURNING 1
)
SELECT (SELECT count(*) FROM given) AS given,
       (SELECT count(*) FROM before) AS on_map,
       (SELECT count(*) FROM written) AS written,
       EXISTS (SELECT 1 FROM before WHERE had AND NOT same) AS moved,
       EXISTS (SELECT 1 FROM before WHERE NOT had AND NOT same) AS added,
       (EXISTS (SELECT 1 FROM before WHERE had)
        OR (cardinality($7::text[]) > 1 AND EXISTS (SELECT 1 FROM given g CROSS JOIN LATERAL (
                SELECT 1 FROM embedding_coordinates c WHERE c.sample_id = g.sample_id
                AND c.dataset_id = $5 AND c.field_name = ANY($7::text[]) AND c.x3 IS NOT NULL OFFSET 0) other))
        OR EXISTS (SELECT 1 FROM embedding_coordinates c
                   WHERE c.dataset_id = $5 AND c.field_name = ANY($7::text[]) AND c.x3 IS NOT NULL)) AS had_layout
"""

# The 3D places of points of a flat map, or of a map this write makes one: x, y (flat_place) and x3, y3, z3 are
# written together. $7: the nine numbers the request brings or the server computed from it; NULL: the map's own, read
# here, so that a change of them after the caller's look-up cannot mix. $8: a sample with a vector that is not on the
# map is put on it. Last occurrence wins, and a row that is that already is not written. Answers how many samples were
# given, how many of them are on the map now, how many rows were written, and whether one that was on it changed.
#
# No join to embedding_coordinates or to embeddings: each sample given is looked up by the tables' keys (OFFSET 0
# keeps the look-up one a sample), and the rows are written through the primary key (ON CONFLICT). A join left the
# planner the choice of walking the whole map once for each sample given, which it took on a table it had no
# statistics of yet (a first map, written again within the minute): measured, 58 s for 20,000 points against 0.7 s.
SAVE_FLAT_PLACES = """
WITH given AS (
    SELECT DISTINCT ON (sample_id) sample_id, x3, y3, z3
    FROM unnest($1::int[], $2::float8[], $3::float8[], $4::float8[]) WITH ORDINALITY AS u(sample_id, x3, y3, z3, ord)
    ORDER BY sample_id, ord DESC
), placed AS MATERIALIZED (
    SELECT g.sample_id, g.x3, g.y3, g.z3, known.on_map, known.has_vector,
           flat_place(g.x3, g.y3, g.z3, COALESCE($7::float8[], (
               SELECT flat_projection FROM embedding_layouts WHERE dataset_id = $5 AND field_name = $6))) AS flat
    FROM given g
    CROSS JOIN LATERAL (
        SELECT EXISTS (SELECT 1 FROM embedding_coordinates c
                       WHERE c.sample_id = g.sample_id AND c.field_name = $6 AND c.dataset_id = $5) AS on_map,
               EXISTS (SELECT 1 FROM embeddings e
                       WHERE e.dataset_id = $5 AND e.sample_id = g.sample_id AND e.field_name = $6) AS has_vector
        OFFSET 0
    ) known
), written AS (
    INSERT INTO embedding_coordinates AS c (sample_id, field_name, x, y, dataset_id, x3, y3, z3)
    SELECT p.sample_id, $6, p.flat[1], p.flat[2], $5, p.x3, p.y3, p.z3
    FROM placed p
    WHERE p.on_map OR ($8::boolean AND p.has_vector)
    ORDER BY p.sample_id
    ON CONFLICT (sample_id, field_name)
        DO UPDATE SET x = EXCLUDED.x, y = EXCLUDED.y, x3 = EXCLUDED.x3, y3 = EXCLUDED.y3, z3 = EXCLUDED.z3
        WHERE (c.x, c.y, c.x3, c.y3, c.z3)
              IS DISTINCT FROM (EXCLUDED.x, EXCLUDED.y, EXCLUDED.x3, EXCLUDED.y3, EXCLUDED.z3)
    RETURNING c.xmax <> '0'::xid AS was_there
)
SELECT (SELECT count(*) FROM given) AS given,
       (SELECT count(*) FROM placed WHERE on_map) + (SELECT count(*) FROM written WHERE NOT was_there) AS on_map,
       (SELECT count(*) FROM written) AS written,
       EXISTS (SELECT 1 FROM written WHERE was_there) AS moved
"""

# After a whole 3D layout was stored in one write (the server's own fit): the 3D place of every other point on the
# map goes. Such a point came onto the map while the layout was fitted and took its place from the layout being
# replaced; under the new layout's id it would be a point of another layout. It counts as not in the 3D layout.
CLEAR_OTHER_PLACES_3D = """
UPDATE embedding_coordinates c SET x3 = NULL, y3 = NULL, z3 = NULL
WHERE c.dataset_id = $1 AND c.field_name = $2 AND c.x3 IS NOT NULL AND NOT (c.sample_id = ANY($3::int[]))
"""

# The server's own 3D fit on a flat map: a row of the map the fit did not cover ($3: the samples it did) goes, and its
# trigger queues the sample to be placed again. Its x, y would be a view of a layout that is no more.
DELETE_OTHER_ROWS = """
DELETE FROM embedding_coordinates WHERE dataset_id = $1 AND field_name = $2 AND NOT (sample_id = ANY($3::int[]))
"""

# After a '3d' fit's uploads: the rows of its flat map that are not the flat view of their own 3D place by the map's
# projection (none, of an older layout, or another fit's). Plain equality: x, y came from flat_place with these numbers.
DELETE_OFF_FLAT_VIEW = """
DELETE FROM embedding_coordinates c USING embedding_layouts l
WHERE c.dataset_id = $1 AND c.field_name = $2 AND l.dataset_id = $1 AND l.field_name = $2
  AND l.flat_projection IS NOT NULL
  AND (c.x3 IS NULL OR c.x <> (flat_place(c.x3, c.y3, c.z3, l.flat_projection))[1]
       OR c.y <> (flat_place(c.x3, c.y3, c.z3, l.flat_projection))[2])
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


async def lock_map_places(connection, dataset_id: int, field: str, *, shared: bool = False) -> None:
    """For the transaction: a write of 3D places, which may make a map flat or change its view, excludes every other
    write of the map's places. 2D uploads and the placement of new samples share it."""
    function = 'pg_advisory_xact_lock_shared' if shared else 'pg_advisory_xact_lock'
    key = json.dumps(['map_places', dataset_id, field])
    await connection.execute(f'SELECT {function}(hashtextextended($1, 0))', key)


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
