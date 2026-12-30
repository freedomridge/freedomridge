"""Set-based sample ingestion with the existing duplicate and inline-artifact contract."""

import os
from collections import defaultdict
from typing import Any

from .api_errors import CodedHTTPException
from .database import planned_for_any_values
from .field_registry import (
    declared_types,
    empty_value_rows,
    invalidate_values,
    judge,
    lock_value_rows,
    merge_annotation_values,
    prune_fields,
    refuse,
    register_fields,
    sent_back,
    typed_by,
)
from .label_fields import append_discovery
from .routers.hashes import hash_upsert_sql


def media_type(filepath):
    extension = os.path.splitext(filepath)[1].lower()
    for kind, extensions in (
        ('image', {'.jpg', '.jpeg', '.png', '.gif', '.bmp', '.webp', '.tiff'}),
        ('video', {'.mp4', '.avi', '.mov', '.mkv', '.webm'}),
        ('audio', {'.mp3', '.wav', '.ogg', '.flac'}),
    ):
        if extension in extensions:
            return kind
    return 'unknown'


def _insert_query(array_fields, on_duplicate, replace_tags):
    """The insert of a chunk of samples. A list field is written as sent: a list, or no value (NULL) for null or for a
    field the sample leaves out. Added again (update), a sample keeps each stored list field it sends no list for: one
    it leaves out keeps what is stored (docs/SDK.md, add_samples), whatever the other samples of the request name. An
    explicit null unsets it, by a statement of its own after this one (_unset_query)."""
    columns = ''.join(f', "{name}"' for name in array_fields)
    values = ''.join(
        f", CASE WHEN jsonb_typeof(payload.array_fields->'{name}') = 'array' "
        f"THEN ARRAY(SELECT jsonb_array_elements_text(payload.array_fields->'{name}')) END"
        for name in array_fields
    )
    conflict = 'DO NOTHING'
    if on_duplicate == 'update':
        assignments = [
            'media_type = EXCLUDED.media_type',
            "tags = ARRAY(SELECT DISTINCT tag FROM unnest("
            + ("" if replace_tags else "COALESCE(samples.tags, '{}') || ")
            + "EXCLUDED.tags) tag ORDER BY tag)",
            'metadata = EXCLUDED.metadata',
            'location = EXCLUDED.location',
            'heading = EXCLUDED.heading',
            'last_modified_at = now()',
            *(f'"{name}" = COALESCE(EXCLUDED."{name}", samples."{name}")' for name in array_fields),
        ]
        conflict = 'DO UPDATE SET ' + ', '.join(assignments)
    return f"""
        INSERT INTO samples
            (dataset_id, filepath, media_type, tags, metadata, location, heading, created_at{columns})
        SELECT $1, payload.filepath, payload.media_type, payload.tags, payload.metadata,
            CASE WHEN payload.location->'coordinates' IS NOT NULL
                 THEN ST_SetSRID(ST_MakePoint((payload.location->'coordinates'->>0)::float8,
                                             (payload.location->'coordinates'->>1)::float8), 4326) END,
            payload.heading, COALESCE(payload.created_at, now()){values}
        FROM jsonb_to_recordset($2::jsonb) AS payload(
            filepath text, media_type text, tags text[], metadata jsonb, location jsonb,
            heading float8, created_at timestamptz, array_fields jsonb, position integer)
        ORDER BY payload.position
        ON CONFLICT (dataset_id, filepath) {conflict}
        RETURNING id, filepath
    """


def _unset_query(names):
    """Samples added again (update) that sent null for a list field of `names` (the key there, its value null): the
    field becomes never set where it holds a list. $1: the dataset; $2: [{id, unset: [the names it sent null for]}]."""
    assignments = ', '.join(
        f'"{name}" = CASE WHEN \'{name}\' = ANY(unsets.unset) THEN NULL ELSE samples."{name}" END' for name in names
    )
    holds = ' OR '.join(f'(\'{name}\' = ANY(unsets.unset) AND samples."{name}" IS NOT NULL)' for name in names)
    return f"""
        UPDATE samples SET {assignments}
        FROM jsonb_to_recordset($2::jsonb) AS unsets(id integer, unset text[])
        WHERE samples.id = unsets.id AND samples.dataset_id = $1 AND ({holds})
    """


async def insert_samples(
    connection,
    dataset_id,
    samples,
    on_duplicate,
    array_fields,
    replace_tags=False,
    field_types=None,
):
    """replace_tags (update mode only): an existing sample's tags become the ones sent, instead of both. field_types:
    the types the request names for its metadata fields (only those that are), which a field with no type yet takes
    and its values are judged by."""
    previous_keys = set()
    if on_duplicate == 'update':
        previous_keys = set(
            await connection.fetchval(
                """SELECT array_agg(DISTINCT key) FROM samples CROSS JOIN LATERAL jsonb_object_keys(metadata) key
               WHERE dataset_id = $1 AND filepath = ANY($2::text[])""",
                dataset_id,
                [sample.filepath for sample in samples],
            )
            or [],
        )
    grouped: dict[str, dict[str, Any]] = {}
    for sample in samples:
        row = sample.model_dump(mode='json')
        row['media_type'] = sample.media_type or media_type(sample.filepath)
        row['embeddings'] = sample.embeddings or {}
        previous = grouped.get(sample.filepath)
        if previous is None:
            grouped[sample.filepath] = row
        elif on_duplicate == 'update':
            row['created_at'] = previous['created_at']
            if not replace_tags:
                row['tags'] = sorted(set(previous['tags'] or []) | set(row['tags'] or []))
            row['embeddings'] = {**(previous['embeddings'] or {}), **(row['embeddings'] or {})}
            row['hashes'] = {**(previous['hashes'] or {}), **(row['hashes'] or {})}
            # A list field the later copy leaves out keeps what the earlier one wrote, as a stored one is kept.
            if previous.get('array_fields') or row.get('array_fields'):
                row['array_fields'] = {**(previous.get('array_fields') or {}), **(row.get('array_fields') or {})}
            grouped[sample.filepath] = row

    # A write keeps a field's type (field_registry.judge): the copy of each filepath the request keeps is judged, and
    # what converts is converted, before anything is inserted, under every on_duplicate: a promoted field's index must
    # never meet a value the judge refuses or converts. A sample added again (update) that sends a value back as it
    # stores it isn't judged for it (sent_back); a duplicate that error or skip won't write isn't judged at all. Both
    # read the stored samples for the samples at issue only, so a request with nothing at fault pays nothing.
    declared = await declared_types(
        connection,
        dataset_id,
        {name for row in grouped.values() for name in row['metadata']},
    )
    typed = typed_by(declared, field_types or {})
    judged = judge(typed, [(filepath, row['metadata']) for filepath, row in grouped.items()])
    taken_for_stored: set[str] = set()
    sent_back_to: dict[str, int] = {}  # update: the samples a value was sent back to (sent_back), by the id read
    if on_duplicate == 'update':
        if judged.misfits or judged.converted:
            pairs = [(misfit[0], misfit[1]) for misfit in judged.misfits]
            pairs += [(conversion[0], conversion[2]) for conversion in judged.converted]
            found = await connection.fetch(
                """SELECT pair.filepath, pair.key, samples.id, samples.metadata->pair.key AS value
                   FROM unnest($2::text[], $3::text[]) AS pair(filepath, key)
                   JOIN samples ON samples.dataset_id = $1 AND samples.filepath = pair.filepath
                   WHERE samples.metadata ? pair.key""",
                dataset_id,
                [pair[0] for pair in pairs],
                [pair[1] for pair in pairs],
            )
            judged = sent_back(judged, {(row['filepath'], row['key']): row['value'] for row in found})
            at_issue = {(misfit[0], misfit[1]) for misfit in judged.misfits}
            at_issue.update((conversion[0], conversion[2]) for conversion in judged.converted)
            passed = {filepath for filepath, key in pairs if (filepath, key) not in at_issue}
            sent_back_to = {row['filepath']: row['id'] for row in found if row['filepath'] in passed}
    elif judged.misfits or judged.mixed:
        at_fault = {misfit[0] for misfit in judged.misfits}
        at_fault.update(filepath for filepath, row in grouped.items() if judged.mixed.keys() & row['metadata'].keys())
        stored = await connection.fetchval(
            'SELECT array_agg(filepath) FROM samples WHERE dataset_id = $1 AND filepath = ANY($2::text[])',
            dataset_id,
            sorted(at_fault),
        )
        if stored:
            taken_for_stored = set(stored)
            judged = judge(
                typed,
                [(filepath, row['metadata']) for filepath, row in grouped.items() if filepath not in taken_for_stored],
            )
    refuse(judged, 'filepath')

    query = _insert_query(array_fields, on_duplicate, replace_tags)
    written = {}
    rows = list(grouped.values())
    # The insert's plans, its triggers' and its keys' are made for any dataset, never for the row's own (the helper says
    # why): each object of a dataset the statistics had not seen read the whole of it twice, in its trigger and in the
    # key that checks its image. Around each chunk, as the first ones of an installation find the table empty. The
    # insert and its row triggers never read embeddings, so a generic plan can't lock its partitions.
    for start in range(0, len(rows), 500):
        payloads = [
            {
                **{key: value for key, value in row.items() if key not in ('embedding', 'embeddings', 'hashes')},
                'position': position,
            }
            for position, row in enumerate(rows[start : start + 500])
        ]
        async with planned_for_any_values(connection, 'samples'):
            inserted = await connection.fetch(query, dataset_id, payloads)
        written.update({row['filepath']: row['id'] for row in inserted})
    if taken_for_stored & written.keys():
        # A sample at fault read as stored, and so not judged, was written after all: the read holds no lock, and a
        # bulk delete's unit deletes samples under the shared gate. Judged now, it refuses the request, which rolls
        # back. (A promoted field's index may have answered first, in its own words: refused either way.)
        refuse(
            judge(typed, [(filepath, row['metadata']) for filepath, row in grouped.items() if filepath in written]),
            'filepath',
        )
    if any(written.get(filepath) != sample_id for filepath, sample_id in sent_back_to.items()):
        # A value sent back as its sample stores it was not judged, but the sample was deleted after the read (which
        # holds no lock; a bulk delete's unit deletes under the shared gate), and the insert added it anew holding
        # that value unjudged. Nothing is written; the retry meets a new sample, judged as any other.
        raise CodedHTTPException(
            409,
            'Nothing was written: a sample of the request was deleted while it was being written. Send the request '
            "again: the sample is then added anew, and judged as a new one (refused if a value doesn't fit).",
            'sample_deleted_meanwhile',
            headers={'Retry-After': '1'},
        )
    if on_duplicate == 'update':
        # A sample added again that sent null for a list field: the insert kept its stored list (COALESCE), and null
        # unsets it (rule 1.5). Only when a sample of the request did: one statement more, in the same transaction.
        unsets = []
        for filepath, row in grouped.items():
            unset = sorted(
                name
                for name, value in (row.get('array_fields') or {}).items()
                if value is None and name in array_fields
            )
            if unset and filepath in written:
                unsets.append({'id': written[filepath], 'unset': unset})
        if unsets:
            names = sorted({name for entry in unsets for name in entry['unset']})
            await connection.execute(_unset_query(names), dataset_id, unsets)

    existing = {}
    if on_duplicate == 'error':
        found = await connection.fetch(
            'SELECT filepath, id FROM samples WHERE dataset_id = $1 AND filepath = ANY($2::text[])',
            dataset_id,
            list(grouped),
        )
        found_ids = {row['filepath']: row['id'] for row in found}
        seen = set()
        for sample in samples:
            if sample.filepath in seen or sample.filepath not in written:
                existing[sample.filepath] = found_ids[sample.filepath]
            seen.add(sample.filepath)

    written_metadata = [grouped[filepath]['metadata'] for filepath in written]
    inserted_fields: set[str] = set()
    taken_over: set[str] = set()
    declared = await register_fields(
        connection,
        dataset_id,
        written_metadata,
        inserted_fields,
        judged=declared,
        named=field_types,
        taken_over=taken_over,
    )
    await append_discovery(connection, dataset_id, written_metadata)
    await lock_value_rows(
        connection,
        dataset_id,
        previous_keys | set(declared) | set(array_fields) | {'tags', 'media_type'},
    )
    if on_duplicate == 'update':
        await invalidate_values(connection, dataset_id, previous_keys | set(declared))
        retained_keys = {name for metadata in written_metadata for name in metadata}
        await prune_fields(connection, dataset_id, previous_keys - retained_keys)
    await merge_annotation_values(connection, dataset_id, written_metadata, inserted_fields)

    for name in sorted({'tags', 'media_type', *array_fields}):
        values = sorted(
            {
                value
                for filepath in written
                for value in (
                    [grouped[filepath]['media_type']]
                    if name == 'media_type'
                    else (grouped[filepath]['tags'] or [])
                    if name == 'tags'
                    else (grouped[filepath].get('array_fields') or {}).get(name) or []
                )
            },
        )
        # Merged tags only add values to the list; replaced ones may take some away, so it is counted again. An emptied
        # list stays emptied (this write's values are not all of it), its row written all the same (empty_value_rows).
        if on_duplicate == 'update' and (name != 'tags' or replace_tags):
            await empty_value_rows(connection, dataset_id, [name])
        elif values:
            await connection.execute(
                """UPDATE dataset_field_stats SET
                       unique_values = CASE WHEN unique_values IS NOT NULL THEN
                           ARRAY(SELECT DISTINCT unnest(unique_values || $3::text[]) ORDER BY 1 LIMIT 200) END,
                       values_complete = values_complete AND $4 AND
                           (SELECT count(*) FROM (SELECT DISTINCT unnest(unique_values || $3::text[])
                            LIMIT 201) distinct_values) <= 200
                   WHERE dataset_id = $1 AND field_name = $2""",
                dataset_id,
                name,
                values[:200],
                len(values) <= 200,
            )

    vectors = []
    hashes = defaultdict(list)
    for filepath, sample_id in written.items():
        payload = grouped[filepath]
        for field, vector in (payload['embeddings'] or {}).items():
            vectors.append({'sample_id': sample_id, 'field_name': field, 'vector': str(vector)})
        for field, value in (payload['hashes'] or {}).items():
            hashes[len(value)].append((sample_id, field, value))
    if vectors:
        async with planned_for_any_values(connection, 'samples'):
            for start in range(0, len(vectors), 500):
                await connection.execute(
                    """INSERT INTO embeddings (dataset_id, sample_id, field_name, vector)
                       SELECT $2, sample_id, field_name, vector::vector FROM jsonb_to_recordset($1::jsonb)
                           AS payload(sample_id integer, field_name text, vector text)
                       ON CONFLICT (dataset_id, sample_id, field_name) DO UPDATE SET vector = EXCLUDED.vector
                       WHERE embeddings.vector IS DISTINCT FROM EXCLUDED.vector""",
                    vectors[start : start + 500],
                    dataset_id,
                )
    for length, values in hashes.items():
        await connection.executemany(hash_upsert_sql(length), values)
    sample_ids = (
        [written[sample.filepath] for sample in samples]
        if on_duplicate == 'update'
        else [written[filepath] for filepath in grouped if filepath in written]
    )
    # The fields this write created: the definitions it inserted, and the placeholders it took over, no sample holding
    # their keys before (register_fields). The route counts a new statistics row only for these.
    created = inserted_fields | taken_over
    return sample_ids, existing, len(samples) - len(sample_ids), written_metadata, declared, created
