"""A dataset's fields digest: a short text that is equal at two moments exactly when what its fields' kinds are made of
is equal, so an open page learns from its jobs poll that a field's kind changed, whatever changed it, and asks for its
fields again (docs/architecture/JOBS.md, "Dataset indicator"). One statement makes it (_DIGEST).

Beside it, the dataset's statistics marker: an opaque text that is equal at two moments exactly when no statistics run
of the dataset finished between them (None while none ever finished), so a page that shows a field as "Statistics
pending" learns that a run finished and asks again. It is the end of the dataset's last finished run
(datasets.stats_last_updated, written only there: backend/statistics.py), as text. One function, digest_and_marker,
reads both in one statement and formats the marker, for the active-jobs answer's `fields_digest` and `stats_marker` and
for the field-stats answer's `X-Fields-Digest` and `X-Stats-Marker` headers."""

from typing import Any

from .field_registry import leftover_row_sql
from .label_fields import DISCOVERY_TYPES

# Every field's name, registered type, display type and whether it is indexed (a mirror's own `@local.` fields are
# rows of dataset_fields too), then the names in each overlay record, as one JSON value. Nothing that moves with values:
# no counts, ranges, value lists or times, and not whether a field has statistics yet (an update-mode write deletes a
# list field's statistics row; the next run writes it again). A record that is missing, NULL or empty has no names, so
# the sidebar's first scan publishing an empty one changes nothing. Both are index reads of the dataset's own rows
# (UNIQUE (dataset_id, field_name)), the fields in that index's order.
_DIGEST = f"""SELECT md5(jsonb_build_array(
    (SELECT COALESCE(jsonb_agg(jsonb_build_array(field_name, field_type, display_type, COALESCE(is_promoted, FALSE))
                               ORDER BY field_name), '[]')
     FROM dataset_fields WHERE dataset_id = $1 AND origin <> 'system' AND NOT {leftover_row_sql()}),
    (SELECT COALESCE(jsonb_agg(jsonb_build_array(field_name, ARRAY(SELECT DISTINCT unnest(unique_values) ORDER BY 1))
                               ORDER BY field_name), '[]')
     FROM dataset_field_stats WHERE dataset_id = $1 AND field_name = ANY($2::text[]) AND cardinality(unique_values) > 0)
)::text)"""


# The digest and the marker in one statement: the poll makes no statement more, and a fields answer's marker is read
# with its digest, before anything the answer reads (one more row, the dataset's own, by its key).
_DIGEST_AND_MARKER = (
    f'SELECT ({_DIGEST}) AS digest, (SELECT stats_last_updated::text FROM datasets WHERE id = $1) AS marker'
)


async def fields_digest(connection: Any, dataset_id: int) -> str:
    """The dataset's fields digest, read in one statement, so in one snapshot."""
    return await connection.fetchval(_DIGEST, dataset_id, sorted(DISCOVERY_TYPES))


async def digest_and_marker(connection: Any, dataset_id: int) -> tuple[str, str | None]:
    """The dataset's fields digest and its statistics marker (None while no run ever finished), read in one statement,
    so in one snapshot."""
    row = await connection.fetchrow(_DIGEST_AND_MARKER, dataset_id, sorted(DISCOVERY_TYPES))
    return row['digest'], row['marker']
