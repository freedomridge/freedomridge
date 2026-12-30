"""Authoritative field definitions; statistics are optional, derived measurements."""

import asyncio
import json
import math
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, NamedTuple

import asyncpg
from fastapi import HTTPException

from .api_errors import CodedHTTPException
from .datetimes import parse_instant
from .field_descriptions import BUILT_IN_FIELDS
from .label_fields import (
    DISCOVERY_TYPES,
    LABEL_CACHES,
    LEGACY_GEOMETRY_FIELDS,
    LEGACY_LABEL_FIELDS,
    LIST_ONLY_CACHES,
    label_context,
    overlay_type,
    record_type,
)

FIELD_TYPES = frozenset({'unknown', 'boolean', 'number', 'string', 'datetime', 'list', 'object'})
SYSTEM_FIELDS = frozenset(
    {
        'tags',
        'media_type',
        'detections.label',
        'ground_truth.label',
        'predictions.label',
        'polygons.label',
        'segmentation.labels',
        '__heatmap_fields__',
        '__probability_fields__',
        '__mask_overlay_fields__',
        '__cuboid_fields__',
        '__keypoint_fields__',
        '__detection_fields__',
        '__polyline_fields__',
        '__classification_fields__',
    },
)
# A mirror's own fields (docs/FOLLOWERS.md), stored in samples.local_metadata and local_tags, never in metadata: a
# metadata key with this prefix is refused, and the registry's `@local.` names are origin 'local' only.
LOCAL_PREFIX = '@local.'


def canonical_type(field_type: str) -> str:
    return {
        'bool': 'boolean',
        'int': 'number',
        'integer': 'number',
        'float': 'number',
        'date': 'datetime',
        'array': 'list',
        'dict': 'object',
        'enum': 'string',
    }.get(field_type, field_type if field_type in FIELD_TYPES else 'unknown')


# The names a metadata key can't have: a sample's own fields, which every filter, list and statistic by that name
# reads. Stored in metadata, `id`, `dataset_id`, `filepath`, `created_at` and `last_modified_at` were registered as
# fields beside the real ones; `tags` and `media_type` were never listed, filtered or shown, but for a field renamed or
# cloned onto one, which stood in the field list in place of the sample's own. All seven are refused wherever metadata
# is written: added, edited, set in bulk, a field's new name in a rename or clone, a quality score's field. An edit of
# one sample may send one back with exactly the value the sample stores (unchanged_column_keys): a stored `created_at`
# can be the only copy of an original date, so the five stay where they are stored, until removed. A stored one is no
# field: it is never registered (infer_fields, without_reserved_fields; migration 0043 turned existing registrations
# back into the sample's own field's row), and a filter, a histogram or a value search by its name doesn't read it.
# `tags` and `media_type` (PROTECTED_METADATA_KEYS) are also taken out of what is kept: migration 0042 removed stored
# ones and such fields, and a version revert leaves them out. `heading` stays allowed: no filter or list names its
# column, so a metadata key of that name is a field like any other.
RESERVED_METADATA_KEYS = frozenset(
    {'id', 'dataset_id', 'filepath', 'created_at', 'last_modified_at', 'tags', 'media_type'},
)
PROTECTED_METADATA_KEYS = frozenset({'tags', 'media_type'})


def refuse_column_keys(names: Iterable[str], refused: frozenset[str] = RESERVED_METADATA_KEYS) -> None:
    """ValueError for metadata keys among `refused`, names of a sample's own fields. Removing such a key is no
    setting of it: callers pass the keys a write sets."""
    reserved = sorted(refused.intersection(names))
    if reserved:
        raise ValueError(f"metadata key(s) {reserved} name sample columns — set them on the sample itself")


def without_reserved_fields(definitions: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Field definitions to write (a version's, a primary's), with a metadata field named as a sample's own field
    (RESERVED_METADATA_KEYS) dealt with as forget_definitions deals with a built-in field's name: one that carries a
    description or a unit becomes the sample's own field's row holding only those, any other is left out."""
    kept = []
    for definition in definitions:
        if definition.get('field_name') in RESERVED_METADATA_KEYS and definition.get('origin') == 'metadata':
            if definition.get('description') is None and definition.get('unit') is None:
                continue
            definition = {
                **definition,
                'field_type': 'unknown',
                'origin': 'system',
                'display_type': None,
                'overlay_config': None,
                **({'is_promoted': False} if 'is_promoted' in definition else {}),
            }
        kept.append(dict(definition))
    return kept


def leftover_row_sql(alias: str = '') -> str:
    """SQL that is true for a dataset_fields row (aliased `alias`) that is a metadata field named as a sample's own
    field: one an older release registered, before migration 0043 (0042 for tags and media_type) or on a mirror until
    its next sync. Such a row is no field when read: what lists fields or reads a field's settings leaves it out, and
    only what it says about the name (description, unit, private mark) counts."""
    prefix = f'{alias}.' if alias else ''
    names = ', '.join(f"'{name}'" for name in sorted(RESERVED_METADATA_KEYS))
    return f"({prefix}origin = 'metadata' AND {prefix}field_name IN ({names}))"


def _same_json(a: Any, b: Any) -> bool:
    """Whether two decoded JSON values are the same JSON value: numbers of the same value (1 and 1.0) are, true and
    false are no numbers, null is only null, and objects and lists are the same item by item."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same_json(a[key], b[key]) for key in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_same_json(x, y) for x, y in zip(a, b))
    return type(a) is type(b) and a == b


def unchanged_column_keys(metadata: Mapping[str, Any], stored: Any) -> set[str]:
    """The keys among RESERVED_METADATA_KEYS that `metadata` (an edit's, as decoded from its request) sends with exactly
    the value `stored` (the sample's metadata as read) holds for them: sending one back is no setting of it. Both sides
    are compared as the server decodes JSON, so a value read and sent back unchanged is the same."""
    if not isinstance(stored, Mapping):
        return set()
    return {
        key
        for key in RESERVED_METADATA_KEYS.intersection(metadata)
        if key in stored and _same_json(metadata[key], stored[key])
    }


def validate_metadata(metadata: dict[str, Any], *, allow_local: bool = False) -> dict[str, Any]:
    """Reject non-finite/out-of-float8-range numbers before JSON can silently turn them into null, and keys that name
    a mirror's own fields, except in an edit that routes them there (allow_local: local_writes)."""
    reserved = sorted(key for key in metadata if key.startswith(LOCAL_PREFIX))
    if reserved and not allow_local:
        raise ValueError(f"metadata key(s) {reserved}: names starting with {LOCAL_PREFIX} are a mirror's own fields")

    def visit(value: Any, path: str) -> None:
        if isinstance(value, (float, int)) and not isinstance(value, bool):
            try:
                finite = math.isfinite(value)
            except OverflowError:
                finite = False
            if not finite:
                raise ValueError(f"metadata {path}: numbers must be finite and fit in a 64-bit float")
        elif isinstance(value, dict):
            for key, child in value.items():
                visit(child, f'{path}.{key}' if path else key)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, f'{path}[{index}]')

    visit(metadata, '')
    return metadata


def value_type(value: Any) -> str:
    if value is None:
        return 'unknown'
    if isinstance(value, bool):
        return 'boolean'
    if isinstance(value, (int, float)):
        return 'number'
    if isinstance(value, list):
        return 'list'
    if isinstance(value, dict):
        return 'object'
    # The datetime rule (backend/datetimes.py), the one the database reads datetimes with.
    if parse_instant(value) is not None:
        return 'datetime'
    return 'string'


def infer_fields(metadata: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Infer across the entire first write, ignoring nulls; heterogeneous values are strings. A key named as a sample's
    own field (RESERVED_METADATA_KEYS) is no field: a stored one from before such keys were refused stays in its sample
    only, whatever write carries it along."""
    fields: dict[str, str] = {}
    for item in metadata:
        for name, value in item.items():
            if name in SYSTEM_FIELDS or name in RESERVED_METADATA_KEYS or name.startswith(LOCAL_PREFIX):
                continue
            inferred = value_type(value)
            previous = fields.get(name, 'unknown')
            if previous == 'unknown':
                fields[name] = inferred
            elif inferred not in ('unknown', previous):
                fields[name] = 'string'
    return fields


# A write keeps a field's type (docs/SDK.md, "A value must fit its field's type"): a value of another kind is converted
# where nothing is lost, and the write is refused where something would be. Every write a caller sends is judged here.

# The one text a number field converts: a plain decimal number. fullmatch, since `$` also matches before a final
# newline; [0-9], since `\d` is a digit of any script ("٤").
_NUMBER_TEXT = re.compile(r'-?(0|[1-9][0-9]*)(\.[0-9]+)?')
NOT_CONVERTED = object()
# The kinds of value (exactly these, as JSON decodes them) each type takes whatever the value; a datetime needs a look.
_PLAINLY_FITS: dict[str, tuple[type, ...]] = {
    'number': (int, float),
    'boolean': (bool,),
    'string': (str, int, float, bool),
    'list': (list,),
    'object': (dict,),
}


def fits(field_type: str, value: Any) -> bool:
    """Whether a field of `field_type` takes `value` as it is. null is no value and fits every type, a field with no
    type yet takes anything, and a text field takes any single value: a number and true or false too, as sent."""
    if value is None or field_type == 'unknown':
        return True
    if field_type == 'string':
        return not isinstance(value, (list, dict))
    return value_type(value) == field_type


def converted(field_type: str, value: Any) -> Any:
    """What a value that does not fit `field_type` is stored as, or NOT_CONVERTED. Into a number field, a text written
    as a plain decimal number, stored as that number sent would be: whole digits exactly, a text with a point as the
    nearest float (`"4.0"` is 4.0, `"4.50"` 4.5), within what a number sent may be (validate_metadata). Into a yes/no
    field, exactly "true" and "false". Nothing else converts: no list from one value, no date from a number, and
    true is no number."""
    if field_type == 'boolean' and value in ('true', 'false'):
        return value == 'true'
    if field_type == 'number' and isinstance(value, str) and _NUMBER_TEXT.fullmatch(value):
        try:
            number = float(value) if '.' in value else int(value)
            if math.isfinite(number):
                return number
        except (OverflowError, ValueError):  # past a float, or more digits than Python reads into an int
            pass
    return NOT_CONVERTED


class Judged(NamedTuple):
    """What judge found in a write: each value that neither fits nor converts, as (sample, field, its type, the
    value); each value it converted, as (sample, the metadata holding it, field, the value sent); and each field
    with no type whose values mix a list or an object with other kinds, as field: the kinds, in name order."""

    misfits: list[tuple[Any, str, str, Any]]
    converted: list[tuple[Any, dict[str, Any], str, Any]]
    mixed: dict[str, list[str]]


# The types a request that adds samples may name for its fields (field_types): every type but unknown.
NAMED_TYPES = FIELD_TYPES - {'unknown'}


def typed_by(declared: Mapping[str, str], named: Mapping[str, str]) -> dict[str, str]:
    """The types a write's values are judged by: each field's own, and for a field with no type yet that the request
    names (field_types) the named one. A named type never changes a field that has one."""
    return {**declared, **{name: kind for name, kind in named.items() if declared.get(name, 'unknown') == 'unknown'}}


def judge(
    declared: Mapping[str, str],
    rows: Sequence[tuple[Any, dict[str, Any]]],
    *,
    local: bool = False,
) -> Judged:
    """Judge the values a write sends against the types its fields had when it read them (`declared`, by name; a
    name not there has no type yet). `rows` are (the sample, as a refusal names it, the metadata sent for it). A value
    that fits stays; one that `converted` converts is replaced in that metadata; the rest are misfits. A field with no
    type takes its type from the write (infer_fields) and converts nothing, but a list or an object beside other kinds
    is a mix no type takes. Names infer_fields skips are no fields. `local`: a mirror's own fields, named without
    their prefix, where every name is a field (local_writes.register)."""
    misfits: list[tuple[Any, str, str, Any]] = []
    conversions: list[tuple[Any, dict[str, Any], str, Any]] = []
    shapes: dict[str, set[str]] = {}
    types: dict[str, str] = {}  # each name's type, '' for a name that is no field: decided once a request
    for sample, metadata in rows:
        for name, value in metadata.items():
            field_type = types.get(name)
            if field_type is None:
                skipped = name in SYSTEM_FIELDS or name in RESERVED_METADATA_KEYS or name.startswith(LOCAL_PREFIX)
                field_type = types[name] = '' if skipped and not local else declared.get(name, 'unknown')
            # Most values are of a kind their type takes plainly (as fits answers): a request at fault in nothing
            # costs a lookup a value.
            if value is None or not field_type or type(value) in _PLAINLY_FITS.get(field_type, ()):
                continue
            if field_type == 'unknown':
                shape = 'list' if isinstance(value, list) else 'object' if isinstance(value, dict) else 'single'
                shapes.setdefault(name, set()).add(shape)
            elif not fits(field_type, value):
                stored = converted(field_type, value)
                if stored is NOT_CONVERTED:
                    misfits.append((sample, LOCAL_PREFIX + name if local else name, field_type, value))
                else:
                    metadata[name] = stored  # a value, not a key: the dict being read keeps its size
                    conversions.append((sample, metadata, name, value))
    mixed = {
        LOCAL_PREFIX + name if local else name: sorted(
            {value_type(metadata[name]) for _, metadata in rows if metadata.get(name) is not None},
        )
        for name, seen in shapes.items()
        if len(seen) > 1
    }
    return Judged(misfits, conversions, mixed)


def sent_back(judged: Judged, stored: Mapping[tuple[Any, str], Any]) -> Judged:
    """A value sent back as the sample stores it is not judged: `stored` holds, by (sample, field), what a write that
    reads its samples found stored. Such a misfit is dropped, and such a conversion undone, so the value stays as
    stored. Sample.save() sends a sample's whole metadata, so without this a sample holding one value that does not
    fit could not be saved at all (as unchanged_column_keys does for a sample's own fields)."""

    def unchanged(sample: Any, name: str, value: Any) -> bool:
        return (sample, name) in stored and _same_json(value, stored[sample, name])

    for sample, metadata, name, value in judged.converted:
        if unchanged(sample, name, value):
            metadata[name] = value
    return judged._replace(
        misfits=[misfit for misfit in judged.misfits if not unchanged(misfit[0], misfit[1], misfit[3])],
        converted=[
            conversion for conversion in judged.converted if not unchanged(conversion[0], conversion[2], conversion[3])
        ],
    )


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def refuse(judged: Judged, key: str, *, each: int | None = 1) -> None:
    """The 422 for what judge found, if anything is at fault: nothing of the request is written. `key` is how a
    sample is named, 'filepath' where samples are added and 'id' elsewhere. `each`: how many samples one row stands
    for, a value set on every sample a request names; None where a filter names them, so no count and no sample.
    A mix (judge) has no count, sample or value: only its kinds."""
    if not judged.misfits and not judged.mixed:
        return
    fields: dict[str, dict[str, Any]] = {}
    texts: dict[str, str] = {}
    for sample, name, field_type, value in judged.misfits:
        if name not in fields:
            texts[name] = text = _json_text(value)
            named = {} if each is None else {'count': 0, 'sample': {key: sample}}
            shown = {'value': text[:200], 'value_shortened': True} if len(text) > 200 else {'value': value}
            fields[name] = {'field': name, 'type': field_type, **named, **shown}
        if each is not None:
            fields[name]['count'] += each
    for name, kinds in judged.mixed.items():
        fields[name] = {'field': name, 'type': None, 'kinds': kinds}
    entries = [fields[name] for name in sorted(fields)]
    parts = []
    for entry in entries[:5]:
        if entry['type'] is None:
            parts.append(f"{entry['field']} (no type yet): its values mix {' and '.join(entry['kinds'])}")
            continue
        text = texts[entry['field']]
        text = text if len(text) <= 40 else text[:40] + '…'
        if 'count' not in entry:
            parts.append(f"{entry['field']} ({entry['type']}): sent {text}")
            continue
        sample = entry['sample'][key]
        where = f"sample '{sample}'" if key == 'filepath' else f'sample {sample}'
        many = 's' if entry['count'] != 1 else ''
        parts.append(f"{entry['field']} ({entry['type']}): {entry['count']} value{many}, e.g. {where} sent {text}")
    if len(entries) > 5:
        parts.append(f'and {len(entries) - 5} more fields (see fields)')
    which = "a value does not fit its field's type"
    if len(entries) > 1:
        which = f'values of {len(entries)} fields do not fit their types'
    raise CodedHTTPException(
        422,
        f"Nothing was written: {which}. {'; '.join(parts)}. Change the field's type, or clear the field. "
        "Retrying won't pass.",
        'value_does_not_fit',
        body={'fields': entries},
    )


async def declared_types(connection: Any, dataset_id: int, names: Iterable[str]) -> dict[str, str]:
    """The types these fields have, by name, as register_fields reads them. A write judges its values by them under
    the lifecycle gate, where a concrete type no longer changes: set_field_type, rename and clone hold it
    exclusively. A field whose type change by hand is still converting its values takes no write until it ends
    (field_types.refuse_while_converting: a 409 the SDK waits on)."""
    from .field_types import refuse_while_converting

    wanted = sorted(set(names))
    await refuse_while_converting(connection, dataset_id, wanted)
    rows = await connection.fetch(
        'SELECT field_name, field_type FROM dataset_fields WHERE dataset_id = $1 AND field_name = ANY($2::text[])',
        dataset_id,
        wanted,
    )
    return {row['field_name']: row['field_type'] for row in rows}


def refuse_type_just_set(
    given: Mapping[str, str],
    judged: Mapping[str, str],
    declared: Mapping[str, str],
    prefix: str = '',
) -> None:
    """Two writes that first write a field at once: the field takes one's type, and the other was judged as if the
    field had none. So a field this write took for new (no type in `judged`, what it was judged by) that registration
    gave another type (`declared`) than this write gives it (`given`) refuses the write: a 409 the SDK retries, and
    the retry is judged by the type the field took. The caller's transaction rolls back, so nothing is written."""
    taken = sorted(
        name
        for name, kind in given.items()
        if kind != 'unknown' and judged.get(name, 'unknown') == 'unknown' and declared.get(name, kind) != kind
    )
    if taken:
        names = ', '.join(f"'{prefix}{name}' ({declared[name]})" for name in taken)
        raise CodedHTTPException(
            409,
            f'Nothing was written: another write just gave {names} its type. Send the request again: it is then '
            "judged by that type, and refused if a value doesn't fit.",
            'field_type_just_set',
            headers={'Retry-After': '1'},
        )


async def register_fields(
    connection: Any,
    dataset_id: int,
    metadata: Iterable[Mapping[str, Any]],
    inserted_fields: set[str] | None = None,
    judged: Mapping[str, str] | None = None,
    named: Mapping[str, str] | None = None,
    taken_over: set[str] | None = None,
) -> dict[str, str]:
    """One set-based registration per write transaction. Only unknown may become concrete.

    Existing concrete definitions are read, not locked or rewritten. Missing/unknown
    definitions are visited in name order, including concurrent first writers.
    Call once after the sample writes, using only successfully written metadata.
    A 'system' row of the name (a built-in's description, or a private flag kept when the
    field went: forget_definitions) is a placeholder the definition takes over, keeping
    its description, unit and values_private.
    `judged`: the types the write's values were judged by (declared_types, before the write);
    a field another write gave its type meanwhile refuses this one (refuse_type_just_set).
    `named`: the types the request names for its fields (field_types); a field with no type yet that the
    write carries takes the named one in place of the kind its values share, all null too. Still
    `judged` holds what was read before the request (no type), so the 409 above fires for it as well.
    `inserted_fields` gets the definitions this write inserted; `taken_over` the placeholders it took over (as read
    before its insert). No sample holds a key whose row is a placeholder: every write of a metadata key registers it in
    its own transaction, and a definition goes only once no sample holds its key. So the write holds every value of
    such a field, as of one it inserted.
    """
    fields = infer_fields(metadata)
    if named:
        fields.update({name: kind for name, kind in named.items() if name in fields})
    if not fields:
        return {}
    existing = await connection.fetch(
        'SELECT field_name, field_type, origin FROM dataset_fields '
        'WHERE dataset_id = $1 AND field_name = ANY($2::text[])',
        dataset_id,
        list(fields),
    )
    declared = {row['field_name']: row['field_type'] for row in existing}
    placeholders = {row['field_name'] for row in existing if row['origin'] == 'system'}
    candidates = sorted(name for name in fields if declared.get(name, 'unknown') == 'unknown')
    if candidates:
        registered = await connection.fetch(
            """INSERT INTO dataset_fields (dataset_id, field_name, field_type, origin)
               SELECT $1, name, kind, 'metadata'
               FROM unnest($2::text[], $3::text[]) AS definitions(name, kind) ORDER BY name
               ON CONFLICT (dataset_id, field_name) DO UPDATE SET field_type = EXCLUDED.field_type, origin = 'metadata'
               WHERE dataset_fields.origin = 'system'
                  OR (dataset_fields.field_type = 'unknown' AND EXCLUDED.field_type <> 'unknown'
                      AND dataset_fields.origin = 'metadata')
               RETURNING field_name, xmax = 0 AS inserted""",
            dataset_id,
            candidates,
            [fields[name] for name in candidates],
        )
        if inserted_fields is not None:
            inserted_fields.update(row['field_name'] for row in registered if row['inserted'])
        if taken_over is not None:
            taken_over.update(row['field_name'] for row in registered if row['field_name'] in placeholders)
        existing = await connection.fetch(
            'SELECT field_name, field_type FROM dataset_fields WHERE dataset_id = $1 AND field_name = ANY($2::text[])',
            dataset_id,
            list(fields),
        )
        declared = {row['field_name']: row['field_type'] for row in existing}
    if judged is not None:
        refuse_type_just_set(fields, judged, declared)
    return declared


# What a field definition becomes when it goes while this instance marks the field private (values_private, 0035):
# an otherwise empty 'system' row instead of none. The registry's readers pass over it, so the field shows nowhere and
# is measured by nothing; a definition of the name coming back takes the row over and is private again
# (register_fields, local_writes.register, rename and clone, a version restore, a mirror's sync).
EMPTIED_TO_FLAG = (
    "field_type = 'unknown', origin = 'system', is_promoted = FALSE, display_type = NULL, overlay_config = NULL, "
    'description = NULL, unit = NULL'
)


async def forget_definitions(connection: Any, dataset_id: int, names: Iterable[str]) -> None:
    """Remove these fields' definitions, keeping a private flag on an emptied row (EMPTIED_TO_FLAG). A 'system' row
    stays as it is: it is no definition, and holds a built-in field's description or a flag already. A metadata key
    named as a built-in field (a sample PATCH or bulk-set can write `created_at`) shares that field's row: when it goes,
    the row goes back to holding the built-in's description and unit too."""
    names = sorted(set(names))
    if not names:
        return
    await connection.execute(
        "UPDATE dataset_fields SET field_type = 'unknown', origin = 'system', is_promoted = FALSE, "
        'display_type = NULL, overlay_config = NULL '
        'WHERE dataset_id = $1 AND field_name = ANY($2::text[]) AND field_name = ANY($3::text[]) '
        "AND origin <> 'system' AND (description IS NOT NULL OR unit IS NOT NULL OR values_private)",
        dataset_id,
        names,
        sorted(BUILT_IN_FIELDS),
    )
    await connection.execute(
        f'UPDATE dataset_fields SET {EMPTIED_TO_FLAG} '
        "WHERE dataset_id = $1 AND field_name = ANY($2::text[]) AND origin <> 'system' AND values_private",
        dataset_id,
        names,
    )
    await connection.execute(
        'DELETE FROM dataset_fields '
        "WHERE dataset_id = $1 AND field_name = ANY($2::text[]) AND origin <> 'system' AND NOT values_private",
        dataset_id,
        names,
    )


REQUEST_FULL_REFRESH = (
    'UPDATE datasets SET stats_need_refresh = TRUE, stats_full_refreshed_at = NULL, '
    'stats_full_requests = stats_full_requests + 1 WHERE id = $1'
)


# How long an interactive write keeps trying the lifecycle gate before a retryable 409. It polls
# instead of queueing: a queued exclusive request would also stall every writer that arrives after
# it. A sync leaves gaps between its ingest batches (each holds the shared gate only for its own
# transaction), and polling gets in at one of them.
BOUNDED_LIFECYCLE_WAIT_SECONDS = 2.0
_LIFECYCLE_POLL_SECONDS = 0.05


async def lock_field_lifecycle(
    connection: Any,
    dataset_id: int,
    *,
    exclusive: bool = False,
    wait: bool = True,
) -> None:
    """Coordinate definition removal before taking any sample, registry, or dataset row locks.

    ``wait=False`` tries for up to BOUNDED_LIFECYCLE_WAIT_SECONDS without queueing, then raises a
    409 with ``Retry-After``. It is the first statement of its transaction, so nothing was written
    and a retry is safe (the SDK retries these).

    ``wait=True`` (ingest, embedding uploads, tags, clear/rename/revert/set-type) waits as long as the
    holder needs, keeping its place in the queue, except behind a map re-fit (map_refit), which holds
    the gate for minutes: then it answers like ``wait=False``, a fast 409 with the re-fit's end
    (``X-Map-Swap-Seconds``), so an upload never sits on the gate holding a request and a pooled
    connection for the whole swap. A re-fit cannot overtake a writer already queued: it takes the gate
    only with try-locks, which fail against a queued conflicting request, and if a writer queued in the
    instant after it got the gate it lets the writer go first (map_refit._take_gate). In case the writer
    was held up between its look and its queueing (a busy event loop) and a re-fit got the gate
    meanwhile, the first wait is bounded (QUEUE_LOOK_SECONDS) and followed by a second look.
    """
    if wait:
        await _wait_unless_swapping(connection, dataset_id, exclusive)
        return
    await _bounded(connection, dataset_id, exclusive)


# How long a writer queues before it looks for a map re-fit a second time.
QUEUE_LOOK_SECONDS = 1


async def _wait_unless_swapping(connection: Any, dataset_id: int, exclusive: bool) -> None:
    take = 'pg_advisory_xact_lock' if exclusive else 'pg_advisory_xact_lock_shared'
    try_take = 'pg_try_advisory_xact_lock' if exclusive else 'pg_try_advisory_xact_lock_shared'
    if await connection.fetchval(f'SELECT {try_take}(20261016, $1)', dataset_id):
        return
    if await map_swap_holder(connection, dataset_id) is not None:
        await _bounded(connection, dataset_id, exclusive)
        return
    if connection.is_in_transaction():
        try:
            async with connection.transaction():  # a savepoint: a lock timeout leaves the transaction usable
                previous = await connection.fetchval("SELECT current_setting('lock_timeout')")
                await connection.execute(f"SELECT set_config('lock_timeout', '{QUEUE_LOOK_SECONDS}s', true)")
                await connection.execute(f'SELECT {take}(20261016, $1)', dataset_id)
                await connection.execute("SELECT set_config('lock_timeout', $1, true)", previous)
            return
        except asyncpg.LockNotAvailableError:
            pass  # the savepoint's rollback restored lock_timeout
        if await map_swap_holder(connection, dataset_id) is not None:
            await _bounded(connection, dataset_id, exclusive)
            return
    await connection.execute(f'SELECT {take}(20261016, $1)', dataset_id)


async def _bounded(connection: Any, dataset_id: int, exclusive: bool) -> None:
    function = 'pg_try_advisory_xact_lock' if exclusive else 'pg_try_advisory_xact_lock_shared'
    deadline = time.monotonic() + BOUNDED_LIFECYCLE_WAIT_SECONDS
    while not await connection.fetchval(f'SELECT {function}(20261016, $1)', dataset_id):
        if time.monotonic() >= deadline:
            holder = await map_swap_holder(connection, dataset_id)
            if holder is not None:
                raise map_swap_refusal(*holder)
            raise HTTPException(
                status_code=409,
                detail='Dataset has an active field operation or write; retry',
                headers={'Retry-After': '1'},
            )
        await asyncio.sleep(_LIFECYCLE_POLL_SECONDS)


# A map re-fit (backend/map_refit.py) names its session `fridge map <phase> until <deadline>` while it
# holds the dataset's lifecycle gate: "swap", exclusively, while it swaps the coordinates in (every
# write waits); "rank", shared, while it re-ranks the new map (only exclusive writers wait: deletes,
# update-mode ingest, removed keys, field operations). It never holds the gate past the deadline (Unix
# seconds, on the database clock). Writers that cannot get the gate tell their callers how long to retry.
MAP_SWAP_APPLICATION = 'fridge map swap until'
MAP_RANK_APPLICATION = 'fridge map rank until'
MAP_SWAP_HEADER = 'X-Map-Swap-Seconds'


async def map_swap_holder(connection: Any, dataset_id: int) -> tuple[int, str] | None:
    """(seconds until it must end, 'swap' or 'rank') for a map re-fit holding this dataset's gate."""
    # pg_stat_activity is a snapshot taken at its first read in a transaction: clear it, so a writer
    # sees a re-fit that named itself since.
    await connection.execute('SELECT pg_stat_clear_snapshot()')
    holder = await connection.fetchrow(
        """SELECT a.application_name, extract(epoch FROM clock_timestamp())::float8 AS now
           FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
           WHERE l.locktype = 'advisory' AND l.classid = 20261016 AND l.objid = $1 AND l.objsubid = 2
             AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
             AND l.mode IN ('ExclusiveLock', 'ShareLock') AND l.granted
             AND (a.application_name LIKE $2 OR a.application_name LIKE $3)
           ORDER BY l.mode = 'ExclusiveLock' DESC LIMIT 1""",
        dataset_id,
        MAP_SWAP_APPLICATION + ' %',
        MAP_RANK_APPLICATION + ' %',
    )
    if holder is None:
        return None
    try:
        until = float(holder['application_name'].rsplit(' ', 1)[1])
    except ValueError:
        return None
    phase = 'rank' if holder['application_name'].startswith(MAP_RANK_APPLICATION) else 'swap'
    return max(1, math.ceil(until - holder['now'])), phase  # both on the database's clock


async def map_swap_seconds(connection: Any, dataset_id: int) -> int | None:
    """Seconds until the map re-fit holding this dataset's gate must end, or None if none holds it."""
    holder = await map_swap_holder(connection, dataset_id)
    return None if holder is None else holder[0]


def map_swap_refusal(seconds: int, phase: str) -> HTTPException:
    """The 409 for a write that a map re-fit holds back; the SDK retries it until the re-fit's end."""
    if phase == 'rank':
        detail = (
            'The dataset map is being re-ranked after a re-fit; ingest goes on, and deletes, update-mode '
            f'writes and field operations resume within at most {seconds} s. Retry shortly'
        )
    else:
        detail = (
            'The dataset map is being swapped in after a re-fit (usually under a minute per million points); '
            f'writes that change samples resume within at most {seconds} s. Retry shortly'
        )
    return HTTPException(status_code=409, detail=detail, headers={'Retry-After': '5', MAP_SWAP_HEADER: str(seconds)})


def _value_names(names: Iterable[str], label_fields=LEGACY_LABEL_FIELDS, registered=()) -> set[str]:
    affected = set(names)
    affected.update(
        f'{name}.label' for name in list(affected) if name in label_fields and f'{name}.label' not in registered
    )
    if 'segmentation' in affected:
        affected.add('segmentation.labels')
    return affected


# A field's kept row (dataset_field_stats) is where a writer and whoever counts the field meet, so three rules hold
# (docs/architecture/FIELD_REGISTRY.md, "A list is never said complete while it is not"):
# - where the field stays and its list has to be counted anew, a writer EMPTIES the row (empty_value_rows: no list, not
#   complete) and does not delete it; a writer that joins its values to an emptied row leaves it without a list, and
#   writes it all the same, so that a count measured before finds the row changed;
# - a row that is made for a field that was there before is MARKED as counted by nobody for good (sample_count NULL):
#   another writer, open since before the row, may have looked for it and found none;
# - a list without a row, or with a marked one, is said complete only behind the dataset's lifecycle gate held
#   alone, when no writer can be open: by a run (statistics._publish_field) and by an opened page alike
#   (cached_distinct_values, label_fields.discover_fields). It is tried, never waited for.


async def empty_value_rows(connection: Any, dataset_id: int, names: Iterable[str]) -> None:
    """Forget these fields' kept lists and keep their rows (above). A field without a row stays without one."""
    await connection.execute(
        'UPDATE dataset_field_stats SET unique_values = NULL, values_complete = FALSE '
        'WHERE dataset_id = $1 AND field_name = ANY($2::text[])',
        dataset_id,
        sorted(names),
    )


async def make_first_rows(connection: Any, dataset_id: int) -> None:
    """The kept rows of the lists every dataset has (its tags, its media types and the overlay records), made with the
    dataset, in its own transaction: it has no sample, so each is empty and complete, and no writer can be open. The
    first upload meets them and joins its values."""
    types = {'tags': 'enum', 'media_type': 'enum', **{cache: record_type(cache) for cache in DISCOVERY_TYPES}}
    await connection.execute(
        """INSERT INTO dataset_field_stats
               (dataset_id, field_name, field_type, sample_count, unique_values, values_complete, last_updated)
           SELECT $1, name, kind, 0, '{}', TRUE, now() FROM unnest($2::text[], $3::text[]) AS first(name, kind)""",
        dataset_id,
        list(types),
        list(types.values()),
    )


async def lock_value_rows(connection: Any, dataset_id: int, names: Iterable[str]) -> None:
    """Lock every cache row a writer will touch in one shared, deterministic order."""
    context = await label_context(connection, dataset_id)
    affected = _value_names(names, context.may_have_labels, context.registered)
    if affected:
        await connection.fetch(
            'SELECT field_name FROM dataset_field_stats WHERE dataset_id = $1 AND field_name = ANY($2::text[]) '
            'ORDER BY field_name FOR UPDATE',
            dataset_id,
            sorted(affected),
        )


async def invalidate_values(connection: Any, dataset_id: int, names: Iterable[str]) -> None:
    """Invalidate changed fields and derived label lists in the data-write transaction. A field without a row gets a
    marked one (above), a label list none."""
    original_names = set(names)
    context = await label_context(connection, dataset_id)
    affected = _value_names(original_names, context.may_have_labels, context.registered)
    if affected:
        await lock_value_rows(connection, dataset_id, affected)
        await connection.execute(
            """INSERT INTO dataset_field_stats (dataset_id, field_name, field_type, last_updated, sample_count)
               SELECT $1, candidate.name, COALESCE(definition.field_type, 'enum'), NULL, NULL
               FROM unnest($2::text[]) candidate(name)
               LEFT JOIN dataset_fields definition
                 ON definition.dataset_id = $1 AND definition.field_name = candidate.name
               WHERE definition.field_name IS NOT NULL OR candidate.name IN ('tags', 'media_type')
               ORDER BY candidate.name
               ON CONFLICT (dataset_id, field_name) DO NOTHING""",
            dataset_id,
            sorted(original_names),
        )
        await connection.execute(
            'UPDATE dataset_field_stats SET values_complete = FALSE '
            'WHERE dataset_id = $1 AND field_name = ANY($2::text[])',
            dataset_id,
            sorted(affected),
        )


async def prune_fields(connection: Any, dataset_id: int, names: Iterable[str]) -> None:
    """Remove unused implicit declarations under the exclusive gate with first-match existence probes. A field someone
    gave a setting (an index, a display type, an overlay, a description, a unit) stays declared; one only marked
    private goes, its flag kept (forget_definitions)."""
    candidates = sorted(set(names) - SYSTEM_FIELDS)
    if candidates:
        eligible = await connection.fetch(
            """SELECT field_name FROM dataset_fields WHERE dataset_id = $1
               AND field_name = ANY($2::text[]) AND origin = 'metadata'
               AND NOT is_promoted AND display_type IS NULL AND overlay_config IS NULL
               AND description IS NULL AND unit IS NULL
               ORDER BY field_name""",
            dataset_id,
            candidates,
        )
        unused = []
        for field in eligible:
            if (
                await connection.fetchval(
                    'SELECT 1 FROM samples WHERE dataset_id = $1 AND metadata ? $2 LIMIT 1',
                    dataset_id,
                    field['field_name'],
                )
                is None
            ):
                unused.append(field['field_name'])
        if unused:
            await forget_definitions(connection, dataset_id, unused)
            await connection.execute(
                'DELETE FROM dataset_field_stats WHERE dataset_id = $1 AND field_name = ANY($2::text[])',
                dataset_id,
                unused,
            )


async def merge_annotation_values(connection: Any, dataset_id: int, metadata, inserted_fields: set[str]) -> None:
    """Merge effective written labels atomically, preserving rather than inventing completeness. A list this write makes
    for a field that was there before is marked, and an emptied one stays without a list (empty_value_rows)."""
    context = await label_context(connection, dataset_id)
    known = context.label_fields | {
        name
        for row in metadata
        for name, value in row.items()
        if isinstance(value, list)
        and overlay_type(value) in ('detections', 'polygons', 'keypoints', 'classification', 'masks')
    }
    for parent in sorted({name for row in metadata for name in row}):
        # The name `segmentation` is read for its `labels` as a single mask only: a list of that name is a label list
        # like any other.
        single_segmentation = parent == 'segmentation' and not any(
            isinstance(row.get(parent), list) for row in metadata
        )
        if not single_segmentation and (parent not in known or f'{parent}.label' in context.registered):
            continue
        if single_segmentation:
            raw_labels = [
                value
                for row in metadata
                if isinstance(row.get(parent), dict) and isinstance(row[parent].get('labels'), list)
                for value in row[parent]['labels']
            ]
            field_name = parent + '.labels'
        else:
            raw_labels = [
                item.get('label')
                for row in metadata
                if isinstance(row.get(parent), list)
                for item in row[parent]
                if isinstance(item, dict)
            ]
            field_name = parent + '.label'
        compatible = all(value in (None, '') or isinstance(value, str) for value in raw_labels)
        labels = sorted({value for value in raw_labels if isinstance(value, str) and value})
        if not labels:
            if not compatible:
                await invalidate_values(connection, dataset_id, [parent])
            continue
        await connection.execute(
            """INSERT INTO dataset_field_stats
                   (dataset_id, field_name, field_type, sample_count, unique_values, values_complete)
               VALUES ($1, $2, 'enum', CASE WHEN $5 THEN 0 END, $3, $4)
               ON CONFLICT (dataset_id, field_name) DO UPDATE SET
                   unique_values = CASE WHEN dataset_field_stats.unique_values IS NOT NULL THEN
                       ARRAY(SELECT DISTINCT unnest(
                           dataset_field_stats.unique_values || $3::text[]) ORDER BY 1 LIMIT 200) END,
                   values_complete = dataset_field_stats.values_complete AND $4
                       AND (SELECT count(*) FROM (SELECT DISTINCT unnest(
                           dataset_field_stats.unique_values || $3::text[]) LIMIT 201) values) <= 200
               """,
            dataset_id,
            field_name,
            labels[:200],
            compatible
            and len(labels) <= 200
            and (
                parent in inserted_fields
                or await connection.fetchval(
                    'SELECT values_complete FROM dataset_field_stats WHERE dataset_id = $1 AND field_name = $2',
                    dataset_id,
                    field_name,
                )
                is True
            ),
            parent in inserted_fields,
        )


async def _briefly_try_lifecycle(connection: Any, dataset_id: int, function: str) -> bool:
    """Try the lifecycle gate a few times over ~0.2 s: a reader's own placeholder insert holds it for
    only a moment, and the sidebar measures several value lists in parallel."""
    for _ in range(10):
        if await connection.fetchval(f'SELECT {function}(20261016, $1)', dataset_id):
            # The seal takes the exclusive gate, so this check also covers a seal
            # between measurement and publication. Reads may return an uncached preview.
            return await connection.fetchval('SELECT NOT deleting FROM datasets WHERE id=$1', dataset_id) is True
        await asyncio.sleep(0.02)
    return False


async def cached_distinct_values(
    pool: Any,
    dataset_id: int,
    field_name: str,
    query: str,
    args: Iterable[Any],
    cap: int | None = 200,
) -> tuple[list[str], bool]:
    """Publish a bounded preview only if no writer changed its cache during measurement.

    The caller's query returns ``val`` and at most ``cap + 1`` rows, or every
    distinct value when ``cap`` is None. A new
    placeholder commits under a try-only exclusive lifecycle gate so writers cannot
    miss an uncommitted row; a row marked as counted by nobody (above) is read under it too,
    since a writer from before that row may still be open. A busy gate returns an incomplete
    uncached preview, and keeps nothing.
    Measurement holds no row or lifecycle locks. Its
    publication compares the row's MVCC identity, never an increasing checkpoint;
    a competing write makes the returned preview explicitly incomplete.
    """
    async with pool.acquire() as connection:
        kept_row = (
            'SELECT xmin::text AS token, sample_count FROM dataset_field_stats '
            'WHERE dataset_id = $1 AND field_name = $2'
        )
        cached = await connection.fetchrow(kept_row, dataset_id, field_name)
        if cached is None or cached['sample_count'] is None:
            cached = None
            async with connection.transaction():
                can_publish = await _briefly_try_lifecycle(connection, dataset_id, 'pg_try_advisory_xact_lock')
                if can_publish:
                    await connection.execute(
                        """INSERT INTO dataset_field_stats (dataset_id, field_name, field_type)
                           VALUES ($1, $2, 'enum') ON CONFLICT (dataset_id, field_name) DO NOTHING""",
                        dataset_id,
                        field_name,
                    )
                    cached = await connection.fetchrow(kept_row, dataset_id, field_name)
        rows = await connection.fetch(query, *args)
        values = [row['val'] for row in rows[:cap] if row['val'] is not None and row['val'] != '']
        complete = cap is None or len(rows) <= cap
        if cached is None:
            return values, False
        async with connection.transaction():
            if not await _briefly_try_lifecycle(connection, dataset_id, 'pg_try_advisory_xact_lock_shared'):
                return values, False
            status = await connection.execute(
                """WITH writable AS (
                       SELECT id FROM dataset_field_stats
                       WHERE dataset_id = $1 AND field_name = $2 AND xmin::text = $5
                       FOR UPDATE SKIP LOCKED
                   )
                   UPDATE dataset_field_stats cache SET unique_values = $3, values_complete = $4,
                       field_type = 'enum', last_updated = now(), sample_count = COALESCE(cache.sample_count, 0)
                   FROM writable WHERE cache.id = writable.id""",
                dataset_id,
                field_name,
                values,
                complete,
                cached['token'],
            )
        return values, complete and status == 'UPDATE 1'


def presentation_type(field: Mapping[str, Any]) -> str:
    """The single mapping from declared type + display override + completeness to UI type."""
    declared = canonical_type(field['field_type'])
    if field.get('origin') == 'native_array' or field.get('field_name') == LOCAL_PREFIX + 'tags':
        return 'array'  # `@local.tags`, a mirror's own tags, is a native array too
    if field.get('display_type'):
        return field['display_type']
    if declared == 'string' and (
        field.get('is_promoted') or field.get('values_complete') or field.get('unique_values')
    ):
        return 'enum'
    return declared


async def field_stats(connection: Any, dataset_id: int) -> list[dict[str, Any]]:
    """Read declared fields even before measurements exist; never discover from cache keys."""
    rows = await connection.fetch(
        """SELECT f.field_name, f.field_type, f.origin, f.is_promoted, f.display_type,
                  s.sample_count,
                  CASE WHEN field_type_canonical(s.field_type) = f.field_type THEN s.min_value END AS min_value,
                  CASE WHEN field_type_canonical(s.field_type) = f.field_type THEN s.max_value END AS max_value,
                  CASE WHEN f.origin = 'native_array' OR f.field_name = '@local.tags'
                            OR field_type_canonical(s.field_type) = f.field_type
                       THEN s.unique_values END AS unique_values,
                  COALESCE(s.values_complete AND (f.origin = 'native_array' OR f.field_name = '@local.tags'
                      OR field_type_canonical(s.field_type) = f.field_type), FALSE)
                      AS values_complete,
                  (s.id IS NULL OR s.last_updated IS NULL) AND f.origin IN ('metadata', 'local') AS stats_pending,
                  f.owner
           FROM dataset_fields f LEFT JOIN dataset_field_stats s
             ON s.dataset_id = f.dataset_id AND s.field_name = f.field_name
           WHERE f.dataset_id = $1 AND f.origin <> 'system'
             -- a metadata row of a name a metadata key can't have is no field (an older release's, before 0043)
             AND NOT (f.origin = 'metadata' AND f.field_name = ANY($5::text[]))
           UNION ALL
           SELECT s.field_name, field_type_canonical(s.field_type), 'system', FALSE,
                  CASE WHEN s.field_type = 'enum' THEN 'enum' END,
                  s.sample_count, s.min_value, s.max_value, s.unique_values, s.values_complete, FALSE,
                  CASE WHEN EXISTS (SELECT 1 FROM mirrors WHERE dataset_id = $1) THEN 'primary' ELSE 'self' END
           FROM dataset_field_stats s WHERE s.dataset_id = $1
             AND NOT EXISTS (SELECT 1 FROM dataset_fields own WHERE own.dataset_id=s.dataset_id
                             AND own.field_name=s.field_name AND own.origin<>'system'
                             AND NOT (own.origin = 'metadata' AND own.field_name = ANY($5::text[])))
             AND ((s.field_name = ANY($2::text[]) AND s.field_name NOT LIKE '%.label') OR (
                 s.field_name LIKE '%.label' AND (left(s.field_name,-6)=ANY($4::text[]) OR EXISTS (
                     SELECT 1 FROM dataset_field_stats discovery WHERE discovery.dataset_id=s.dataset_id
                     AND discovery.field_name=ANY($3::text[])
                     AND left(s.field_name,-6)=ANY(discovery.unique_values)
                     AND (NOT discovery.field_name=ANY($6::text[]) OR EXISTS (
                         SELECT 1 FROM dataset_fields parent WHERE parent.dataset_id=s.dataset_id
                         AND parent.field_name=left(s.field_name,-6) AND parent.field_type='list'))))))
             AND ((s.field_name NOT LIKE '%.label' AND s.field_name <> 'segmentation.labels')
                  OR EXISTS (SELECT 1 FROM dataset_fields parent
                             WHERE parent.dataset_id = s.dataset_id
                               AND parent.field_name = CASE WHEN s.field_name='segmentation.labels' THEN 'segmentation'
                                                       ELSE left(s.field_name,-6) END
                               AND parent.origin = 'metadata'))
           ORDER BY field_name""",
        dataset_id,
        sorted(SYSTEM_FIELDS),
        list(LABEL_CACHES),
        sorted(LEGACY_GEOMETRY_FIELDS),
        sorted(RESERVED_METADATA_KEYS),
        list(LIST_ONLY_CACHES),
    )
    return [dict(row) for row in rows]
