import asyncio
import json
import logging
import math
import re
import struct
import threading
import traceback
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Literal, Optional, Set, Union

import asyncpg
import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field, FiniteFloat, model_validator

from .. import map_placement, map_refit, patch_import, patch_search
from ..access import require_dataset_access, require_level
from ..api_errors import CodedHTTPException
from ..coordinates import (
    CLEAR_OTHER_PLACES_3D,
    DELETE_OFF_FLAT_VIEW,
    DELETE_OTHER_ROWS,
    SAVE_COORDINATES,
    SAVE_COORDINATES_3D,
    SAVE_FLAT_PLACES,
    SAVE_PROJECTED_COORDINATES,
    MapManaged,
    MapModelChanged,
    MapRefitActive,
    check_map_fence,
    check_map_identity,
    lock_map_places,
    scale_tiles,
    tile_scale,
)
from ..database import db, planned_for_any_values
from ..diskspace import COORDINATE_ROW_BYTES, INGEST_ROW_BYTES, estimate_viz_rank_bytes, require_free_space
from ..field_registry import RESERVED_METADATA_KEYS, lock_field_lifecycle, map_swap_holder, map_swap_refusal
from ..index_jobs import ann_index_name
from ..local_fields import local_field
from ..map_artifacts import LocalArtifactStore
from ..request_limits import guest_heavy
from .auth import require_role

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/datasets/{id}/embeddings",
    tags=["embeddings"],
    dependencies=[Depends(require_dataset_access)],
)

# Safe field name pattern — alphanumeric and underscores only
_SAFE_FIELD_RE = re.compile(r'^[a-zA-Z_][a-zA-Z0-9_]*$')
_DIRECT_FIELDS = frozenset(['filepath', 'tags', 'id', 'dataset_id', 'created_at'])


def _validate_field_name(fn: str) -> bool:
    return bool(_SAFE_FIELD_RE.match(fn))


async def _valid_sample_ids(dataset_id: int, sample_ids: list) -> set:
    """Return the subset of `sample_ids` that actually belong to `dataset_id`.

    Used by the embedding-write endpoints to reject any forged sample_id that
    points at another dataset (cross-dataset write protection). Legitimate
    callers only ever pass sample_ids from the dataset they're ingesting, so
    this is a no-op for them.
    """
    if not sample_ids:
        return set()
    # Each by its id, and the dataset checked on the row found (OFFSET 0 keeps it out of the lookup): one that samples'
    # statistics have not seen counts as one row, and with it in the lookup this read that whole dataset.
    rows = await db.fetch(
        """SELECT found.id FROM unnest($2::int[]) AS asked
           CROSS JOIN LATERAL (SELECT id, dataset_id FROM samples WHERE id = asked OFFSET 0) AS found
           WHERE found.dataset_id = $1""",
        dataset_id,
        list({int(s) for s in sample_ids}),
    )
    return {r['id'] for r in rows}


_PATCH_SCALE_RE = re.compile(r'_patch_\d+x\d+$')
_PATCH_RC_RE = re.compile(r'_r(\d+)c(\d+)$')


def _is_patch_scale_field(field: str) -> bool:
    """Check if field is a patch scale virtual field like 'clip_patch_4x4' (not 'clip_patch_4x4_r0c0')."""
    return bool(_PATCH_SCALE_RE.search(field))


def _build_include_fields(
    include_fields: Optional[List[str]],
    table_prefix: str = "s",
    array_fields: Optional[Set[str]] = None,
):
    """Build qualified (s.col) and unqualified (col) select field lists from include_fields.

    array_fields: registered array-field COLUMN names for the dataset (field_type='array',
    e.g. inferred_tags). They're real samples columns, not metadata keys, so they must be
    selected as s.<col> — otherwise include/color-by returns NULL because
    metadata->>'<col>' misses the column entirely (the 2026-06-20 color-by bug)."""
    qualified = []
    unqualified = []
    if include_fields:
        for fn in include_fields:
            try:
                local = local_field(fn)  # a mirror's own field: local_metadata, or the local_tags array
            except ValueError:
                continue  # a name no query can use, as below
            if local is not None:
                # Aliased as dotted names are ("@local.weeds" → "@local_weeds"), quoted for the `@`.
                alias = fn.replace('.', '_')
                expr = (
                    f"{table_prefix}.local_tags" if local.array else f"{table_prefix}.local_metadata->>'{local.name}'"
                )
                qualified.append(f'{expr} as "{alias}"')
                unqualified.append(f'"{alias}"')
            elif '.' in fn:
                # Dotted path like "detections.label"
                # Handles both nested objects (metadata->'detections'->>'label')
                # and arrays of objects (metadata->'detections'->0->>'label')
                parts = fn.split('.', 1)
                if not all(_validate_field_name(p) for p in parts):
                    continue
                parent, child = parts
                alias = fn.replace('.', '_')
                if parent in RESERVED_METADATA_KEYS:
                    # Into a stored key named as a sample's own field: null, as the plain name gives.
                    qualified.append(f"NULL::text as {alias}")
                    unqualified.append(alias)
                    continue
                qualified.append(
                    f"COALESCE("
                    f"{table_prefix}.metadata->'{parent}'->0->>'{child}', "
                    f"{table_prefix}.metadata->'{parent}'->>'{child}'"
                    f") as {alias}",
                )
                unqualified.append(alias)
            elif not _validate_field_name(fn):
                continue
            elif fn in _DIRECT_FIELDS or (array_fields is not None and fn in array_fields):
                qualified.append(f"{table_prefix}.{fn}")
                unqualified.append(fn)
            elif fn in RESERVED_METADATA_KEYS:
                # A stored key named as a sample's own field is no field: null, as where no sample has the key.
                qualified.append(f"NULL::text as {fn}")
                unqualified.append(fn)
            else:
                qualified.append(f"{table_prefix}.metadata->>'{fn}' as {fn}")
                unqualified.append(fn)
    return qualified, unqualified


async def _array_field_names(dataset_id: int) -> Set[str]:
    """Registered array-field column names for a dataset (field_type='array', e.g.
    inferred_tags). They're real samples columns, so include/color-by must read them
    as s.<col>, not metadata->>'<col>'."""
    from .datasets import get_dataset_array_columns

    return await get_dataset_array_columns(dataset_id)


class EmbeddingUpload(BaseModel):
    sample_id: int
    vector: List[float]
    field_name: str = "clip"


class EmbeddingsRequest(BaseModel):
    field: str = "clip"
    filters: Optional[Dict[str, Any]] = None
    include_fields: Optional[List[str]] = None
    sample_pct: int = 30  # 0-100, 0 or 100 = all
    # With format=bin and one include field: give its values as numbers where every one of them is a number
    # (_value_numbers). The panel asks this for a field its schema calls a number.
    value_numbers: bool = False
    # Also give each point's place in the map's 3D layout (x3, y3, z3): none for a point that has no place in it.
    # The points are the same ones, chosen the same way, so one answer draws the map in 2D and in 3D.
    include_3d: bool = False


class ReduceRequest(BaseModel):
    field_name: str = "clip"
    n_neighbors: int = 15
    min_dist: float = 0.1
    # -1 = no cap (reduce ALL points). The SDK Dataset.compute_visualization
    # (float32 streaming + RAM-scaled fit) is the preferred path for very large
    # datasets; this server-side reduce fits on all selected rows in RAM.
    max_embeddings: int = -1
    # 2: the map. 3: its 3D layout (fitted here for a whole-image map only). Left out: what the dataset's layouts
    # setting says.
    dims: Optional[Literal[2, 3]] = None
    # A fit's request: the setting it started with, a 409 where the dataset has another now.
    map_dims: Optional[str] = None


class LayoutCompleteRequest(BaseModel):
    """A fit's last call: the setting it started with and the ids its uploads were answered with."""

    field_name: str
    map_dims: str
    layout_id: Optional[str] = None
    layout3_id: Optional[str] = None


class RegionSelectRequest(BaseModel):
    field: str = "clip"
    filters: Optional[Dict[str, Any]] = None
    # One of the two: an outline on the 2D map, or the cuts of a region of the 3D layout, as the region filter holds
    # them.
    polygon: Optional[List[List[float]]] = None  # [[x,y], [x,y], ...] in UMAP coordinates
    cuts: Optional[list] = None


class CoordinateUpdate(BaseModel):
    sample_id: int
    x: FiniteFloat
    y: FiniteFloat
    vector_version: Optional[str] = None


class Coordinate3Update(BaseModel):
    """A sample's place in its map's 3D layout."""

    sample_id: int
    x3: FiniteFloat
    y3: FiniteFloat
    z3: FiniteFloat


class FlatPlaces(BaseModel):
    """3D places with the flat view of them that a flat map's 2D places are (fridge.flat_view)."""

    places: List[Coordinate3Update]
    flat_projection: List[float]


# --- Helper ---


def _build_where(id, field, filter_obj=None, array_columns=None, numeric_indexed_fields=None):
    """Build WHERE clause for embedding queries."""
    # Patch scale virtual fields (e.g. "clip_patch_4x4") match via LIKE
    if _is_patch_scale_field(field):
        conditions = ["s.dataset_id = $1", "e.field_name LIKE $2", "e.x IS NOT NULL"]
        args = [id, f"{field}_%"]
    else:
        conditions = ["s.dataset_id = $1", "e.field_name = $2", "e.x IS NOT NULL"]
        args = [id, field]
    arg_idx = 3

    if filter_obj:
        from ..routers.datasets import SAMPLES_JOIN_FIELD_MAPPING, parse_filter_node

        filter_sql, arg_idx = parse_filter_node(
            filter_obj,
            args,
            arg_idx,
            field_mapping=SAMPLES_JOIN_FIELD_MAPPING,
            numeric_indexed_fields=numeric_indexed_fields,
            dataset_id=id,
            array_columns=array_columns,
        )
        if filter_sql and filter_sql != "TRUE":
            conditions.append(filter_sql)

    return " AND ".join(conditions), args, arg_idx


def _parse_vector(vector_str) -> List[float]:
    """Parse a vector string like '[1.0,2.0,3.0]' into a list of floats."""
    if not vector_str:
        raise ValueError("Empty vector")
    return [float(x) for x in vector_str.strip('[]').split(',')]


def _patch_field_name(field_name: str, patch_scale: str, patch_row: int, patch_col: int) -> str:
    """Build the internal field_name for a patch embedding."""
    return f"{field_name}_patch_{patch_scale}_r{patch_row}c{patch_col}"


# --- Upload ---


class PatchEmbeddingUpload(BaseModel):
    sample_id: int
    vector: List[float]
    field_name: str = "clip"
    patch_scale: str  # e.g. "2x2", "4x4"
    patch_row: int = 0
    patch_col: int = 0

    @model_validator(mode='after')
    def validate_patch(self):
        if not _SAFE_FIELD_RE.match(self.field_name):
            raise ValueError(f"Invalid field_name: {self.field_name}")
        if not re.match(r'^\d+x\d+$', self.patch_scale):
            raise ValueError(f"Invalid patch_scale: {self.patch_scale}")
        rows, cols = (int(x) for x in self.patch_scale.split('x'))
        if self.patch_row < 0 or self.patch_row >= rows:
            raise ValueError(f"patch_row must be 0..{rows - 1}")
        if self.patch_col < 0 or self.patch_col >= cols:
            raise ValueError(f"patch_col must be 0..{cols - 1}")
        return self


async def validate_embedding_dims(dataset_id: int, field_dims: Dict[str, Set[int]]) -> None:
    """Reject an embedding write whose vector length disagrees with the field's established
    dimension in this dataset, or is internally inconsistent within the request.

    Embedding dimension is a property of the dataset's field_name (the model that produced it) — search,
    concepts and quality all cast to `vector(D)` probed from an existing row, so a wrong-dim
    vector silently POISONS the field (query-time cast errors / garbage results) with no signal
    at ingest. A brand-new field is accepted and establishes the dimension. Raises 422 on a
    mismatch. field_dims maps field_name -> the set of vector lengths in this request.
    """
    for field_name, dims in field_dims.items():
        dims = {d for d in dims if d and d > 0}
        if not dims:
            continue
        if len(dims) > 1:
            raise HTTPException(
                status_code=422,
                detail=f"Inconsistent embedding dimensions for field '{field_name}' in one request: {sorted(dims)}",
            )
        incoming = next(iter(dims))
        established = await db.fetchval(
            "SELECT vector_dims(vector) FROM embeddings WHERE dataset_id = $1 AND field_name = $2 "
            "AND vector IS NOT NULL LIMIT 1",
            dataset_id,
            field_name,
        )
        if established is None:
            # No vectors remain (a new field, or every vector was deleted), but a per-field ANN index keeps the
            # dimension it was built for and rejects any other on insert.
            indexed = await db.fetchval(
                """SELECT substring(pg_get_indexdef(i.indexrelid) from 'vector\\((\\d+)\\)')::int
                   FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_am am ON am.oid = c.relam
                   WHERE i.indrelid = to_regclass($2) AND am.amname = 'hnsw'
                     AND position($1 in pg_get_indexdef(i.indexrelid)) > 0
                   LIMIT 1""",
                f"field_name = '{field_name}'",
                f'embeddings_d{int(dataset_id)}',
            )
            if indexed is not None and indexed != incoming:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"Embedding dimension mismatch for field '{field_name}': got {incoming}, but the field's "
                        f"ANN index ({ann_index_name(dataset_id, field_name)}) was built for {indexed}-d vectors "
                        f"and no vectors "
                        f"remain to show the field's dimension. Remove the index (Indexes panel, admin) before "
                        f"uploading {incoming}-d vectors, or use a distinct field_name."
                    ),
                )
        if established is not None and established != incoming:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Embedding dimension mismatch for field '{field_name}': got {incoming}, "
                    f"field is {established}-d in this dataset. The dimension is fixed per field name "
                    f"within a dataset — use a distinct field_name for a different model/dimension."
                ),
            )


class PatchVectorImport(BaseModel):
    prefix: str  # s3://bucket/path/ holding info.json and the Parquet files (backend/patch_import.py)
    field_name: str = "clip"
    build_indexes: bool = True

    @model_validator(mode='after')
    def validate_field(self):
        if not _SAFE_FIELD_RE.match(self.field_name):
            raise ValueError(f"Invalid field_name: {self.field_name}")
        return self


@router.post("/patches/import", status_code=202)
async def import_patch_vectors(id: int, request: PatchVectorImport, user: dict = Depends(require_role("admin"))):
    """Import patch vectors computed elsewhere from Parquet files under an S3 prefix, as a background job (202 with
    its id). The bucket must be one this dataset may read, its info.json valid, and the vector length the one its
    fields already have; the import then matches rows to samples by filepath."""
    from ..job_wait import accepted

    prefix, info = await patch_import.check_prefix(db.pool, id, request.prefix)
    fields = patch_import.patch_fields(request.field_name, info['scale'])
    await validate_embedding_dims(id, {field: {info['shape'][1]} for field in fields})
    job = await patch_import.enqueue(db.pool, id, user['id'], prefix, info, request.field_name, request.build_indexes)
    return accepted(job)


@router.post("/patches")
async def upload_patch_embeddings(
    id: int,
    embeddings: List[PatchEmbeddingUpload],
    user: dict = Depends(require_level("edit")),
):
    """Upload patch embeddings. The field_name encoding is handled internally —
    callers just provide sample_id, vector, scale, row, col."""
    submitted = len(embeddings)
    if not embeddings:
        return {"message": "No embeddings provided", "written": 0, "submitted": 0, "skipped": 0}

    # Reject the entire request if any sample is absent or belongs to another dataset.
    valid = await _valid_sample_ids(id, [e.sample_id for e in embeddings])
    rejected = sorted({e.sample_id for e in embeddings} - valid)
    if rejected:
        raise HTTPException(
            status_code=422,
            detail={
                "message": "Embedding sample IDs are absent or do not belong to this dataset",
                "unknown_sample_ids": rejected,
            },
        )

    values = []
    field_dims: Dict[str, Set[int]] = {}
    for e in embeddings:
        fn = _patch_field_name(e.field_name, e.patch_scale, e.patch_row, e.patch_col)
        field_dims.setdefault(fn, set()).add(len(e.vector))
        values.append((e.sample_id, str(e.vector), fn, id))
    await validate_embedding_dims(id, field_dims)
    async with db.pool.acquire() as conn:  # a full disk mid-ingest PANICs Postgres
        await require_free_space(conn, len(values) * INGEST_ROW_BYTES, f"adding {len(values)} patch embeddings")

    query = """
        INSERT INTO embeddings (dataset_id, sample_id, vector, field_name)
        VALUES ($4, $1, $2, $3)
        ON CONFLICT (dataset_id, sample_id, field_name)
        DO UPDATE SET vector = EXCLUDED.vector
    """

    try:
        async with db.pool.acquire() as conn, conn.transaction(), planned_for_any_values(conn, 'samples'):
            await conn.executemany(query, values)
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Database error: {str(e)}")

    return {
        "message": f"Uploaded {len(values)} patch embeddings",
        "written": len(values),
        "submitted": submitted,
        "skipped": submitted - len(values),
    }


@router.post("")
async def upload_embeddings(
    id: int,
    embeddings: List[EmbeddingUpload],
    user: dict = Depends(require_level("edit")),
):
    submitted = len(embeddings)
    if not embeddings:
        return {"message": "No embeddings provided", "written": 0, "submitted": 0, "skipped": 0}

    # Only accept embeddings for samples that belong to THIS dataset.
    valid = await _valid_sample_ids(id, [e.sample_id for e in embeddings])
    rejected = sorted({e.sample_id for e in embeddings} - valid)
    if rejected:
        raise HTTPException(
            status_code=422,
            detail={
                "message": "Embedding sample IDs are absent or do not belong to this dataset",
                "unknown_sample_ids": rejected,
            },
        )

    values = []
    field_dims: Dict[str, Set[int]] = {}
    for e in embeddings:
        field_dims.setdefault(e.field_name, set()).add(len(e.vector))
        vector_str = str(e.vector)
        values.append((e.sample_id, vector_str, e.field_name, id))
    await validate_embedding_dims(id, field_dims)
    async with db.pool.acquire() as conn:  # a full disk mid-ingest PANICs Postgres
        await require_free_space(conn, len(values) * INGEST_ROW_BYTES, f"adding {len(values)} embeddings")

    # An identical re-send keeps its row version: no new tuple or HNSW entry, and a map re-fit that
    # exported this vector still places it.
    query = """
        INSERT INTO embeddings (dataset_id, sample_id, vector, field_name)
        VALUES ($4, $1, $2, $3)
        ON CONFLICT (dataset_id, sample_id, field_name)
        DO UPDATE SET vector = EXCLUDED.vector
        WHERE embeddings.vector IS DISTINCT FROM EXCLUDED.vector
    """

    try:
        async with db.pool.acquire() as conn, conn.transaction():
            # Shared, like sample ingest: a map re-fit swaps its coordinates in under the exclusive
            # gate, so no vector can change between its check and its commit.
            await lock_field_lifecycle(conn, id)
            # A changed vector removes its point's coordinate, which waits for the dataset's rank fence:
            # held by a map re-fit's re-rank for minutes. Refuse after a few seconds (409, retried by the
            # SDK until the re-fit's end) rather than hold the request and a pooled connection meanwhile.
            await conn.execute(f"SET LOCAL lock_timeout = '{WRITE_LOCK_SECONDS}s'")
            async with planned_for_any_values(conn, 'samples'):
                await conn.executemany(query, values)
    except HTTPException:
        raise
    except asyncpg.LockNotAvailableError:
        raise await lock_refusal(id)
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Database error: {str(e)}")

    return {
        "message": f"Uploaded {len(values)} embeddings",
        "written": len(values),
        "submitted": submitted,
        "skipped": submitted - len(values),
    }


class FieldModelRegistration(BaseModel):
    field_name: str
    model: str  # HF checkpoint id or sentence-transformers name
    force: bool = False  # required to OVERWRITE a different existing registration


@router.post("/field-model")
async def register_field_model(
    id: int,
    body: FieldModelRegistration,
    user: dict = Depends(require_level("edit")),
):
    """Record which checkpoint produced an embedding field.

    Field-GLOBAL by field_name (like dim validation and HNSW indexes) — the dataset in
    the path is only the access-check scope. Text search / text concepts consult this
    to pick the matching CLIP text tower and to refuse text-less models (DINO etc.).
    The SDK's compute_embeddings registers automatically; ingest scripts using their
    own models should call this once per field.
    """
    # The registry is field-GLOBAL, so a silent overwrite would repoint text search for
    # every dataset sharing the field (last-writer-wins). Refuse a conflicting change
    # unless the caller says force=true.
    existing = await db.fetchval("SELECT model FROM embedding_field_models WHERE field_name = $1", body.field_name)
    if existing is not None and existing != body.model and not body.force:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Field '{body.field_name}' is already registered as {existing!r} (registry is "
                f"field-global across datasets). Pass force=true to overwrite, or use a distinct "
                f"field name for a different model."
            ),
        )
    await db.execute(
        "INSERT INTO embedding_field_models (field_name, model) VALUES ($1, $2) "
        "ON CONFLICT (field_name) DO UPDATE SET model = EXCLUDED.model, updated_at = CURRENT_TIMESTAMP",
        body.field_name,
        body.model,
    )
    return {"field_name": body.field_name, "model": body.model}


# --- Reduce (server-side UMAP — for SMALL fields only) ---

# Above this many vectors the in-process fit (held in the uvicorn worker) OOMs / drops the
# connection — large and patch-scale fields must use the SDK's client-side, RAM-scaled
# Dataset.compute_visualization instead. 4x4 patch grids (~100k tiles) stay under this; 8x8 (~400k+)
# correctly route to the SDK.
_MAX_IN_PROCESS_REDUCE = 200_000


def _fit_umap(vectors: np.ndarray, n_neighbors: int, min_dist: float, n_components: int = 2) -> np.ndarray:
    """The vectors' UMAP layout in 2 dimensions, or 3. Runs in a thread: importing umap (numba, pynndescent) takes
    seconds the first time in a process, and on the event loop it held up every other request until it finished."""
    import umap

    reducer = umap.UMAP(
        n_components=n_components,
        n_neighbors=n_neighbors,
        min_dist=min_dist,
        metric='cosine',
        verbose=True,
    )
    return reducer.fit_transform(vectors)


class LayoutsRefusal(CodedHTTPException):
    """A write refused for the dataset's layouts setting or a flat map: a 409 that no retry lifts."""

    def __init__(self, code: str, detail: str):
        super().__init__(status_code=409, detail=detail, code=code)


FLAT_MAP_REFUSAL = "a flat map's 2D places come from its 3D places"


async def _read_map_dims(conn, dataset_id: int, named: Optional[str], *, refused: str = 'Nothing was stored'):
    """The dataset's `map_dims` and whether it is a `mirror`, the setting held as it is until the commit. 409 where the
    request names another (a fit that started before a change of it): `refused` is what that kept from being done."""
    await map_refit.lock_map_dims(conn, dataset_id, shared=True)
    row = await conn.fetchrow(
        'SELECT map_dims, EXISTS (SELECT 1 FROM mirrors WHERE dataset_id = $1) AS mirror FROM datasets WHERE id = $1',
        dataset_id,
    )
    if named is not None and named != row['map_dims']:
        raise LayoutsRefusal(
            'map_dims_changed',
            f"{refused}: the setting changed. The request names map_dims '{named}', and the dataset has "
            f"'{row['map_dims']}' now",
        )
    return row


async def _obey_map_dims(conn, dataset_id: int, named: Optional[str], *, refused: str = 'Nothing was stored') -> str:
    """The layouts setting that a write of a map's places obeys (_read_map_dims). A mirror does not obey its copy:
    'both'."""
    row = await _read_map_dims(conn, dataset_id, named, refused=refused)
    return 'both' if row['mirror'] else row['map_dims']


async def _map_dims_outside_a_write(dataset_id: int, named: Optional[str]):
    """_read_map_dims in a transaction of its own, for a request that writes nothing yet (an upload of no places, a
    fit before it starts). It waits a few seconds for a change of the setting, or a revert that may restore '3d', and
    then answers that the dataset is busy: such a revert holds the setting for as long as it runs."""
    async with db.pool.acquire() as conn:
        try:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL lock_timeout = '{map_refit.MAP_DIMS_WAIT}'")
                return await _read_map_dims(conn, dataset_id, named)
        except asyncpg.LockNotAvailableError:
            raise await lock_refusal(dataset_id, conn)


async def _layouts_after(runner, dataset_id: int, field: str) -> Dict[str, Any]:
    """What an upload's answer says of its map: the layout ids and whether it is flat. A tile's map is its scale's."""
    row = await runner.fetchrow(
        'SELECT layout_id::text AS layout_id, layout3_id::text AS layout3_id, flat_projection IS NOT NULL AS flat '
        'FROM embedding_layouts WHERE dataset_id = $1 AND field_name = $2',
        dataset_id,
        tile_scale(field) or field,
    )
    return dict(row) if row else {'layout_id': None, 'layout3_id': None, 'flat': False}


@asynccontextmanager
async def coordinate_write(id, fields, model_id=None, *, projected=False, wait_for_rank=False):
    """Check permanent identity refusals before waiting, then recheck under publication's fences."""
    fields = sorted(set(fields))
    async with db.pool.acquire() as conn:
        try:
            async with conn.transaction():
                for field in fields:
                    state = await conn.fetchrow(
                        'SELECT model_id::text AS model_id FROM embedding_map_state '
                        'WHERE dataset_id=$1 AND field_name=$2',
                        id,
                        field,
                    )
                    check_map_identity(state, field, model_id, projected=projected)
                await conn.execute("SET LOCAL lock_timeout = '0'" if wait_for_rank else "SET LOCAL lock_timeout = '5s'")
                if wait_for_rank:
                    await conn.execute("SET LOCAL statement_timeout = '1800s'")
                await lock_field_lifecycle(conn, id, wait=wait_for_rank)
                for field in fields:
                    await check_map_fence(conn, id, field, model_id, projected=projected)
                yield conn
        except (MapRefitActive, MapModelChanged, MapManaged) as error:
            raise await map_write_refusal(id, conn, error, fields)
        except asyncpg.LockNotAvailableError:
            raise await lock_refusal(id, conn)
        except HTTPException as error:
            if error.status_code == 409 and not isinstance(error, LayoutsRefusal):
                raise await lock_refusal(id, conn)
            raise


async def map_phase_holder(conn, id, fields):
    """Only this map's running publication/rank can give its fence a retry deadline."""
    own_phase = await conn.fetchval(
        """SELECT EXISTS(SELECT 1 FROM embedding_map_state m JOIN jobs j ON j.id=m.active_job_id
           WHERE m.dataset_id=$1 AND m.field_name=ANY($2::text[]) AND j.state='running'
             AND j.checkpoint->>'phase' IN ('publish','rank'))""",
        id,
        fields,
    )
    return await map_swap_holder(conn, id) if own_phase else None


async def map_write_refusal(id, conn, error, fields):
    if isinstance(error, MapManaged):
        code = 'map_managed'
    elif isinstance(error, MapModelChanged):
        code = 'map_model_changed'
    else:
        code = 'map_refit_active'
        holder = await map_phase_holder(conn, id, fields)
        if holder is not None:
            refusal = map_swap_refusal(*holder)
            return CodedHTTPException(
                status_code=409,
                detail=refusal.detail,
                code=f'map_{holder[1]}_busy',
                headers=refusal.headers,
            )
    return CodedHTTPException(status_code=409, detail=str(error), code=code)


@router.post("/reduce")
async def reduce_embeddings(id: int, req: ReduceRequest, user: dict = Depends(require_level("edit"))):
    """Server-side UMAP reduction for SMALL fields. Fitting hundreds of thousands of vectors in the
    API worker OOMs/drops the connection, so this refuses oversized fits with a 413 pointing to the
    SDK's Dataset.compute_visualization (client-side, RAM-scaled) — the scalable path.

    It follows the dataset's layouts setting (`map_dims`): `2d` fits the map and then drops its 3D layout, `3d` fits
    a flat map (_reduce_3d), `both` the 2D layout and then the 3D one. `dims` names one layout; 422 where the setting
    lacks it. A patch scale's fit and a mirror's own do not obey the setting: without `dims` they fit 2D."""
    row = await _map_dims_outside_a_write(id, req.map_dims)
    # The setting as the fit starts, which its stores name; None where it does not apply.
    applies = not (row['mirror'] or _is_patch_scale_field(req.field_name) or tile_scale(req.field_name))
    setting = row['map_dims'] if applies else None
    if req.dims and setting not in (None, 'both', f'{req.dims}d'):
        raise HTTPException(
            status_code=422,
            detail=(
                f"This dataset's layouts setting (map_dims) is '{setting}', which has no {req.dims}D layout. A "
                f"manager of the dataset can change that: PATCH /datasets/{id} with map_dims, or the SDK's "
                f"update_dataset({id}, map_dims=...)"
            ),
        )
    fits = [req.dims] if req.dims else {'3d': [3], 'both': [2, 3]}.get(setting or '2d', [2])
    if fits == [3]:
        return await _reduce_3d(id, req, setting)
    if fits == [2]:
        return await _reduce_2d(id, req, setting)
    if req.max_embeddings > 0:
        raise HTTPException(
            status_code=400,
            detail=(
                "This dataset's map_dims is 'both', and a 3D layout is fitted for every point on the map: leave "
                "max_embeddings out, or send dims 2 to fit the 2D layout alone"
            ),
        )
    answer = await _reduce_2d(id, req, setting)
    await _reduce_3d(id, req, setting)
    return answer


async def _rank_map(dataset_id: int, field: str) -> Optional[str]:
    """Rank a map after a fit's places are committed, as /recompute-viz-rank does. None, or why it failed (logged)."""
    try:
        async with db.pool.acquire() as conn, conn.transaction():
            await conn.execute("SET LOCAL lock_timeout='0'; SET LOCAL statement_timeout='1800s'")
            await require_free_space(
                conn,
                await estimate_viz_rank_bytes(conn, dataset_id, field),
                f"a full viz-rank rebuild of {field} on dataset {dataset_id}",
            )
            await conn.fetchval('SELECT recompute_viz_rank($1, $2, TRUE)', dataset_id, field, timeout=1800)
    except Exception as error:
        logger.exception('Coordinates saved but ranking failed for dataset %s, field %s', dataset_id, field)
        return f'{type(error).__name__}: {error}'
    return None


def _rank_failed(dataset_id: int, field: str) -> CodedHTTPException:
    return CodedHTTPException(
        status_code=503,
        code='map_rank_failed',
        detail=(
            'Coordinates saved; ranking failed. The map remains usable with slower queries. '
            f'Retry ranking with POST /api/datasets/{dataset_id}/embeddings/recompute-viz-rank'
            f'?field_name={field}&full=true; there is no need to repeat the reduction.'
        ),
    )


async def _drop_unfitted_places(
    dataset_id: int,
    field: str,
    map_dims: str,
    layout_id: Optional[str],
    layout3_id: Optional[str],
) -> tuple[bool, int, Optional[str]]:
    """What a fit leaves behind, removed once all its places are stored, in a transaction of its own: under `2d` the
    map's 3D layout, under `3d` the rows of its flat map that are not this fit's, under `both` nothing. Only if the ids
    the fit's writes were answered with are still the map's. Returns whether something was removed, how many places
    (`2d`) or rows (`3d`), and why it was held back."""
    async with coordinate_write(dataset_id, [field], wait_for_rank=True) as conn:
        setting = await _obey_map_dims(conn, dataset_id, map_dims, refused='Nothing was removed')
        if setting == 'both' or _is_patch_scale_field(field) or tile_scale(field):
            return False, 0, None
        await lock_map_places(conn, dataset_id, field)
        stored = await conn.fetchrow(
            'SELECT layout_id::text AS layout_id, layout3_id::text AS layout3_id, flat_projection '
            'FROM embedding_layouts WHERE dataset_id = $1 AND field_name = $2',
            dataset_id,
            field,
        )
        named = {'layout_id': layout_id, 'layout3_id': layout3_id}
        made = ('layout_id',) if setting == '2d' else ('layout_id', 'layout3_id')
        if stored is None or any(named[key] is None or named[key] != stored[key] for key in made):
            return (
                False,
                0,
                f"Nothing was removed: the layout of '{field}' is not the one this fit stored (another was stored "
                "since)",
            )
        if setting == '3d':
            if stored['flat_projection'] is None:
                return False, 0, None
            status = await conn.execute(DELETE_OFF_FLAT_VIEW, dataset_id, field, timeout=1800)
            removed = int(status.split()[-1])
            return removed > 0, removed, None
        places = await conn.fetchval(
            'SELECT count(x3) FROM embedding_coordinates WHERE dataset_id = $1 AND field_name = $2',
            dataset_id,
            field,
        )
        if not places and stored['layout3_id'] is None:
            return False, 0, None
        await require_free_space(conn, places * COORDINATE_ROW_BYTES, f"dropping the 3D layout of {places} points")
        # The ranks go first: the coordinates' trigger would copy each cleared place into them. The mark has readers
        # draw the map from its coordinates until it is ranked again. The rank fence first, as the triggers take it.
        await conn.execute('SELECT pg_advisory_xact_lock_shared(20261020, $1)', dataset_id)
        total = await conn.fetchval(
            'SELECT total_points FROM embedding_viz_meta WHERE dataset_id = $1 AND field_name = $2',
            dataset_id,
            field,
        )
        await conn.execute(
            'DELETE FROM embedding_viz_rank WHERE dataset_id = $1 AND field_name = $2',
            dataset_id,
            field,
            timeout=1800,
        )
        await conn.execute(
            'UPDATE embedding_viz_meta SET occupied_cells = 0, rank_stale = TRUE, total_points = $3 '
            'WHERE dataset_id = $1 AND field_name = $2',
            dataset_id,
            field,
            total,
        )
        await conn.execute(CLEAR_OTHER_PLACES_3D, dataset_id, field, [], timeout=1800)
        await conn.execute(
            'UPDATE embedding_layouts SET layout3_id = NULL, flat_projection = NULL '
            'WHERE dataset_id = $1 AND field_name = $2',
            dataset_id,
            field,
        )
        return True, places, None


async def _reduce_2d(id: int, req: ReduceRequest, setting: Optional[str]):
    """reduce_embeddings for the 2D layout."""
    # Patch scale virtual fields use LIKE matching
    is_patch_scale = _is_patch_scale_field(req.field_name)
    if is_patch_scale:
        field_condition = "e.field_name LIKE $1"
        field_arg = f"{req.field_name}_%"
    else:
        field_condition = "e.field_name = $1"
        field_arg = req.field_name

    fields = [req.field_name]
    if is_patch_scale:
        # Virtual patch names write each matched tile's real field, so fence each tile.
        fields += [
            row['field_name']
            for row in await db.fetch(
                f"SELECT DISTINCT e.field_name FROM embeddings e WHERE {field_condition} AND e.dataset_id=$2",
                field_arg,
                id,
            )
        ]
    async with coordinate_write(id, fields):
        pass  # Refuse before loading vectors or fitting; check again when publishing below.

    # Count first and REFUSE oversized reductions rather than load every vector into the worker and
    # fit UMAP in-process. Explicit 413 (not a silent cap): the full reduction stays reachable via
    # the SDK. A caller may still opt into a bounded subset via max_embeddings.
    matched = await db.fetchval(
        f"SELECT COUNT(*) FROM embeddings e JOIN samples s ON s.dataset_id = e.dataset_id AND s.id = e.sample_id "
        f"WHERE {field_condition} AND s.dataset_id = $2",
        field_arg,
        id,
    )
    fit_n = matched if req.max_embeddings <= 0 else min(matched, req.max_embeddings)
    if fit_n > _MAX_IN_PROCESS_REDUCE:
        raise HTTPException(
            status_code=413,
            detail=(
                f"{fit_n} vectors exceeds the in-process reduce limit ({_MAX_IN_PROCESS_REDUCE}); "
                f"this would OOM the worker. Use the SDK "
                f"Dataset(name).compute_visualization(field_name='{req.field_name}') "
                f"(client-side, RAM-scaled), or pass a smaller max_embeddings."
            ),
        )

    limit_clause = "" if req.max_embeddings <= 0 else f"LIMIT {req.max_embeddings}"
    if not is_patch_scale:
        # From the vectors read until the new layout is ranked, no new sample is placed from the old layout: the
        # hold is renewed for as long as this request runs. An error on the way leaves it to lapse
        # (map_placement.PLACEMENT_HOLD_SECONDS).
        await map_placement.hold(db, id, req.field_name)
        renewing = map_placement.renew_while_running(db, id, req.field_name)
    rows = await db.fetch(
        f"""
        SELECT e.id, e.vector, e.field_name
        FROM embeddings e
        JOIN samples s ON s.dataset_id = e.dataset_id AND s.id = e.sample_id
        WHERE {field_condition} AND s.dataset_id = $2
        {limit_clause}
    """,
        field_arg,
        id,
    )

    if len(rows) < 5:
        raise HTTPException(status_code=400, detail="Not enough embeddings (need at least 5)")

    emb_ids = [r['id'] for r in rows]
    vectors = [_parse_vector(r['vector']) for r in rows]

    # In a thread, so the event loop keeps answering other requests: the fit (30+ min on large datasets) and the import
    # before it (about 5 s the first time in a process).
    coords = await asyncio.to_thread(_fit_umap, np.array(vectors), min(req.n_neighbors, len(vectors) - 1), req.min_dist)

    # Write reduced coordinates separately from the vectors.
    update_values = [(float(x), float(y), emb_id) for emb_id, (x, y) in zip(emb_ids, coords)]
    write_fields = sorted(set(fields).union(r['field_name'] for r in rows))
    async with coordinate_write(id, write_fields, wait_for_rank=True) as conn:
        # The same x/y update /coordinates gates, then a full viz-rank rebuild (gated on its own
        # endpoint): a full disk mid-write PANICs Postgres.
        needed = len(update_values) * COORDINATE_ROW_BYTES
        if not is_patch_scale:
            needed += await estimate_viz_rank_bytes(conn, id, req.field_name)
        await require_free_space(conn, needed, f"saving {len(update_values)} reduced coordinates")
        if not is_patch_scale:
            await _obey_map_dims(conn, id, setting)
            await lock_map_places(conn, id, req.field_name, shared=True)
        await conn.execute(
            "INSERT INTO embedding_coordinates AS c (sample_id, field_name, x, y, dataset_id) "
            "SELECT e.sample_id, e.field_name, v.x, v.y, $4 FROM "
            "unnest($1::bigint[], $2::float8[], $3::float8[]) AS v(id, x, y) "
            "JOIN embeddings e ON e.dataset_id = $4 AND e.id = v.id "
            "WHERE e.field_name=ANY($5::text[]) "
            "ON CONFLICT (sample_id, field_name) DO UPDATE SET x = EXCLUDED.x, y = EXCLUDED.y "
            "WHERE (c.x, c.y) IS DISTINCT FROM (EXCLUDED.x, EXCLUDED.y)",
            emb_ids,
            [v[0] for v in update_values],
            [v[1] for v in update_values],
            id,
            write_fields,
        )
        if not is_patch_scale:
            await conn.execute(
                'UPDATE embedding_viz_meta SET rank_stale=TRUE, occupied_cells=0 WHERE dataset_id=$1 AND field_name=$2',
                id,
                req.field_name,
            )
            # A 2D layout of its own: a map that was flat is flat no longer.
            await conn.execute(
                'UPDATE embedding_layouts SET flat_projection = NULL '
                'WHERE dataset_id=$1 AND field_name=$2 AND flat_projection IS NOT NULL',
                id,
                req.field_name,
            )
        # A new layout of the map (a patch scale's: all its tiles), whatever it moved. Last, so its row is the last
        # lock this takes, as in an upload.
        layout_id = await conn.fetchval('SELECT bump_map_layout($1, $2)::text', id, req.field_name)

    not_removed = None
    if setting == '2d':
        try:
            _, _, not_removed = await _drop_unfitted_places(id, req.field_name, setting, layout_id, None)
        except HTTPException as refusal:
            # The 2D layout is stored and committed: it is ranked all the same, and the answer says what stayed.
            logger.warning(
                '3D layout of dataset %s, %s not removed after a 2D fit: %s',
                id,
                req.field_name,
                refusal.detail,
            )
            not_removed = str(refusal.detail)

    # The coordinate triggers hold the rank fence shared. Commit before taking it exclusive,
    # otherwise concurrent reductions can deadlock while both upgrade that fence. A failed rank
    # leaves the committed layout explicitly stale. The automatic heal only covers managed maps,
    # so tell this caller to retry ranking without fitting and replacing the saved coordinates again.
    if not is_patch_scale:
        if await _rank_map(id, req.field_name) is not None:
            raise _rank_failed(id, req.field_name)

        renewing.cancel()  # no renewal after the release
        await map_placement.release(db, id, req.field_name)

    # total_embeddings counts every vector of the field, so a max_embeddings cap that left some
    # without coordinates shows as reduced < total_embeddings instead of looking complete.
    answer = {"total_embeddings": matched, "reduced": len(emb_ids)}
    if not_removed:
        # The map's old 3D layout is still there: the next fit of the map removes it.
        answer["warning"] = f"The 2D layout is stored. The map's 3D layout was left: {not_removed}"
    return answer


async def _reduce_3d(id: int, req: ReduceRequest, setting: Optional[str]):
    """reduce_embeddings for a map's 3D layout: fit the vectors of the points that are on the map in three dimensions,
    a fit of its own with the same settings, and store their places as an upload does (_save_places_3d). The 2D map,
    its ranks and its layout id are as they were.

    Under `3d` every vector of the field is fitted and the map stored flat. A map stored flat (also one that still is,
    on a `both` dataset) has its x, y from this fit: a row the fit did not cover is deleted, and the map is ranked.

    The server's placement of new samples on the map is held from the
    vectors' reading until the layout is stored, as for a 2D fit: a sample is placed in both layouts at once, and one
    placed meanwhile would keep a 3D place from the layout being replaced.

    Every point is fitted or none: with some of them fitted, the others would keep their places of the
    layout before, two layouts under one id. So `max_embeddings` is refused here."""
    field = req.field_name
    if _is_patch_scale_field(field) or tile_scale(field):
        raise HTTPException(
            status_code=400,
            detail=(
                "The server does not fit a patch scale's 3D layout. Use the SDK "
                f"Dataset(name).compute_visualization(field_name='{tile_scale(field) or field}', dims=3)."
            ),
        )
    if req.max_embeddings > 0:
        raise HTTPException(
            status_code=400,
            detail="A 3D layout is fitted for every point on the map: max_embeddings does not apply to dims 3",
        )
    async with coordinate_write(id, [field]):
        pass  # Refuse before loading vectors or fitting; check again when storing below.

    on_map = (
        "FROM embeddings e JOIN embedding_coordinates c "
        "ON c.dataset_id = e.dataset_id AND c.sample_id = e.sample_id AND c.field_name = e.field_name "
        "WHERE e.dataset_id = $1 AND e.field_name = $2"
    )
    every_vector = (
        "FROM embeddings e JOIN samples s ON s.dataset_id = e.dataset_id AND s.id = e.sample_id "
        "WHERE e.field_name = $2 AND s.dataset_id = $1"
    )
    fitted_from = every_vector if setting == '3d' else on_map
    vectors_total = await db.fetchval(f"SELECT COUNT(*) {every_vector}", id, field)
    points = await db.fetchval(f"SELECT COUNT(*) {fitted_from}", id, field)
    if not points and setting != '3d':
        raise HTTPException(
            status_code=400,
            detail=f"'{field}' has no map yet. A 3D layout is a second layout of a map's points: lay the map out first",
        )
    if points > _MAX_IN_PROCESS_REDUCE:
        raise HTTPException(
            status_code=413,
            detail=(
                f"{points} vectors exceeds the in-process reduce limit ({_MAX_IN_PROCESS_REDUCE}); "
                f"this would OOM the worker. Use the SDK "
                f"Dataset(name).compute_visualization(field_name='{field}', dims=3) (client-side, RAM-scaled)."
            ),
        )
    if points < 5:
        raise HTTPException(status_code=400, detail="Not enough embeddings (need at least 5)")
    # Held, and renewed for as long as the fit runs. Released however it ends: a fit that failed wrote nothing.
    await map_placement.hold(db, id, field)
    renewing = map_placement.renew_while_running(db, id, field)
    try:
        rows = await db.fetch(f"SELECT e.sample_id, e.vector {fitted_from}", id, field)
        if len(rows) < 5:
            raise HTTPException(status_code=400, detail="Not enough embeddings (need at least 5)")

        vectors = np.array([_parse_vector(r['vector']) for r in rows])
        places = await asyncio.to_thread(_fit_umap, vectors, min(req.n_neighbors, len(rows) - 1), req.min_dist, 3)

        from fridge.flat_view import flat_projection  # here: importing fridge loads the whole SDK

        # The view a flat map gets: of this fit's places, all of them.
        projection = flat_projection(places)
        async with coordinate_write(id, [field], wait_for_rank=setting == '3d') as conn:
            needed = len(rows) * COORDINATE_ROW_BYTES
            if setting == '3d':
                needed += await estimate_viz_rank_bytes(conn, id, field)
            await require_free_space(conn, needed, f"saving {len(rows)} 3D coordinates")
            fitted = [r['sample_id'] for r in rows]
            saved = await _save_places_3d(
                conn,
                id,
                field,
                fitted,
                *([float(place[axis]) for place in places] for axis in range(3)),
                map_dims=setting,
                projection=projection,
            )
            flat = (await _layouts_after(conn, id, field))['flat']
            # The layout is of the points it was fitted on and of no other: a point that came onto the map
            # meanwhile, with a place from the layout this one replaces, has none in it (on a flat map: no row).
            await conn.execute(DELETE_OTHER_ROWS if flat else CLEAR_OTHER_PLACES_3D, id, field, fitted, timeout=120.0)
            if flat:
                await conn.execute(
                    'UPDATE embedding_viz_meta SET rank_stale=TRUE, occupied_cells=0 '
                    'WHERE dataset_id=$1 AND field_name=$2',
                    id,
                    field,
                )
        if flat and await _rank_map(id, field) is not None:
            raise _rank_failed(id, field)
    finally:
        renewing.cancel()  # no renewal after the release
        await map_placement.release(db, id, field)
    # reduced: the fitted points that were on the map once their places were stored. not_on_map: the samples with a
    # vector that were not fitted, having no place on the 2D map (none under `3d`).
    return {
        "dims": 3,
        "total_embeddings": vectors_total,
        "reduced": saved['on_map'],
        "not_on_map": vectors_total - points,
    }


# --- Query (visualization) ---


async def _run_grid_sampled_query(
    runner,
    from_clause: str,
    where_clause: str,
    args: List[Any],
    next_arg_idx: int,
    base_fields_q: List[str],
    extra_qualified: List[str],
    outer_clause: str,
    sample_pct: int,
):
    """Shared sampling pipeline used by both filtered and unfiltered paths.

    `runner` is anything with `.fetch/.fetchval/.fetchrow` (an asyncpg connection
    or the `db` singleton). `from_clause` and `where_clause` define the row set;
    everything else mirrors the original inline logic.

    This is the FALLBACK grid window-sort, used only when the field has no
    precomputed ranks (see _fast_rank_rows) — e.g. patch scatter, or before backfill.
    """
    total = await runner.fetchval(f"SELECT COUNT(*) FROM {from_clause} WHERE {where_clause}", *args)
    # "All" (pct>=100) returns every point — NO artificial cap (view-everything). The
    # sample-% selector (default 30%, options down to 5%) is the lever for weaker machines;
    # "All" is an explicit, reachable opt-in for capable ones.
    pct = max(0, min(100, sample_pct))
    max_points = total if pct == 0 or pct >= 100 or total <= 100000 else int(total * pct / 100)

    inner_select = ", ".join(base_fields_q + extra_qualified)

    if max_points >= total:
        rows = await runner.fetch(f"SELECT {inner_select} FROM {from_clause} WHERE {where_clause}", *args)
        return rows, total

    extent = await runner.fetchrow(
        f"SELECT MIN(e.x) AS xn, MAX(e.x) AS xx, MIN(e.y) AS yn, MAX(e.y) AS yx "
        f"FROM {from_clause} WHERE {where_clause}",
        *args,
    )
    if not extent or extent['xn'] is None:
        return None, 0

    xn, xx = float(extent['xn']), float(extent['xx'])
    yn, yx = float(extent['yn']), float(extent['yx'])
    xr = xx - xn or 1.0
    yr = yx - yn or 1.0
    grid = 200

    p_xn, p_xr, p_grid, p_grid_max = (
        f"${next_arg_idx}",
        f"${next_arg_idx + 1}",
        f"${next_arg_idx + 2}",
        f"${next_arg_idx + 3}",
    )
    p_yn, p_yr = f"${next_arg_idx + 4}", f"${next_arg_idx + 5}"
    grid_args = [xn, xr, grid, grid - 1, yn, yr]
    all_args = list(args) + grid_args

    grid_expr_x = f"LEAST(FLOOR((e.x - {p_xn}) / {p_xr} * {p_grid})::int, {p_grid_max})"
    grid_expr_y = f"LEAST(FLOOR((e.y - {p_yn}) / {p_yr} * {p_grid})::int, {p_grid_max})"

    occupied = await runner.fetchval(
        f"SELECT COUNT(*) FROM ("
        f"  SELECT DISTINCT {grid_expr_x}, {grid_expr_y} FROM {from_clause} WHERE {where_clause}"
        f") cells",
        *all_args,
    )
    per_cell = max(1, max_points // max(1, occupied))

    # The same points each time the same map is read, whatever columns are asked for: a cell gives its points in the
    # order of a hash of sample and field, and the limit takes every cell's first before any cell's second.
    pick = "hashtextextended(e.field_name, e.sample_id)"

    p_per_cell = f"${next_arg_idx + 6}"
    p_limit = f"${next_arg_idx + 7}"
    sample_args = all_args + [per_cell, max_points]

    rows = await runner.fetch(
        f"SELECT {outer_clause} FROM ("
        f"  SELECT {inner_select}, {pick} AS pick,"
        f"    ROW_NUMBER() OVER ("
        f"      PARTITION BY {grid_expr_x}, {grid_expr_y}"
        f"      ORDER BY {pick}"
        f"    ) AS rn"
        f"  FROM {from_clause} WHERE {where_clause}"
        f") sub WHERE sub.rn <= {p_per_cell} ORDER BY sub.rn, sub.pick LIMIT {p_limit}",
        *sample_args,
    )
    return rows, total


# A point's place in its map's 3D layout, as the rank rows name it.
_PLACE_3D_RANK = ["r.x3", "r.y3", "r.z3"]


async def _fast_rank_rows(
    runner,
    dataset_id: int,
    field: str,
    extra_qualified: List[str],
    sample_pct: int,
    meta,
    fids_join: bool,
    include_3d: bool = False,
):
    """Fast scatter sampler: read precomputed even-coverage ranks from
    embedding_viz_rank (WHERE dataset_id=? AND field_name=? AND rank < per_cell) — an
    index range scan, no window-sort. `fids_join` adds the per-request _fids temp table
    (filtered path, which already encodes the user filter); include_fields add a
    `samples s` join for the extra metadata. Returns (rows, total) with the same column
    shape (sample_id, x, y [, extras]) as the grid path. `include_3d` adds the points' 3D places (x3, y3, z3), which
    the rank rows carry so that this stays a read of one table (coordinates_sync_viz_rank keeps them in step).
    """
    select = ", ".join(["r.sample_id", "r.x", "r.y"] + (_PLACE_3D_RANK if include_3d else []) + extra_qualified)
    from_sql = "embedding_viz_rank r"
    if fids_join:
        from_sql += " JOIN _fids f ON r.sample_id = f.id"
    if extra_qualified:
        from_sql += " JOIN samples s ON r.sample_id = s.id"
    where = "r.dataset_id = $1 AND r.field_name = $2"
    args: List[Any] = [dataset_id, field]

    total = await runner.fetchval(f"SELECT COUNT(*) FROM {from_sql} WHERE {where}", *args)
    pct = max(0, min(100, sample_pct))
    max_points = total if pct == 0 or pct >= 100 or total <= 100000 else int(total * pct / 100)

    if max_points >= total:
        rows = await runner.fetch(f"SELECT {select} FROM {from_sql} WHERE {where}", *args)
        return rows, total

    if not fids_join:
        # The max_points smallest ranks across all cells: every cell gives its first k points
        # before any gives its (k+1)-th — the even coverage the per-cell quota below aims for, but
        # it fills the budget. `rank < ceil(budget / occupied)` under-filled wherever cells hold
        # fewer points than the quota: "5%" of main showed 3.2%. An
        # index-only scan in rank order (idx_embedding_viz_rank_scan): 182,761 rows in ~40 ms.
        rows = await runner.fetch(
            f"SELECT {select} FROM {from_sql} WHERE {where} ORDER BY r.rank LIMIT $3",
            *args,
            max_points,
        )
        return rows, total

    occupied = meta['occupied_cells']
    global_total = meta['total_points'] or total
    # per_cell = budget / occupied, scaled UP when a filter narrows the set (rank is
    # global) so the budget still fills; LIMIT caps the top. Ratio is 1.0 unfiltered.
    per_cell = max(1, math.ceil(max_points / occupied * max(1.0, global_total / max(1, total))))
    rows = await runner.fetch(
        f"SELECT {select} FROM {from_sql} WHERE {where} AND r.rank < $3 LIMIT $4",
        *args,
        per_cell,
        max_points,
    )
    return rows, total


async def _viz_meta(runner, dataset_id: int, field: str):
    """The embedding_viz_meta row for (dataset, field), or None if never ranked."""
    return await runner.fetchrow(
        "SELECT occupied_cells, total_points, rank_stale FROM embedding_viz_meta "
        "WHERE dataset_id = $1 AND field_name = $2",
        dataset_id,
        field,
    )


async def _query_embeddings_no_filter(
    id,
    request,
    base_fields_q,
    extra_qualified,
    outer_clause,
):
    """No filter / trivial filter. Uses precomputed ranks when available, else the
    grid window-sort fallback (patch fields, or before backfill)."""
    field = request.field
    if not _is_patch_scale_field(field):
        meta = await _viz_meta(db, id, field)
        if meta and meta['occupied_cells']:
            return await _fast_rank_rows(
                db,
                id,
                field,
                extra_qualified,
                request.sample_pct,
                meta,
                fids_join=False,
                include_3d=request.include_3d,
            )
    where_clause, args, arg_idx = _build_where(id, field, None)
    from_clause = "embedding_coordinates e JOIN samples s ON e.sample_id = s.id"
    return await _run_grid_sampled_query(
        db,
        from_clause,
        where_clause,
        args,
        arg_idx,
        base_fields_q,
        extra_qualified,
        outer_clause,
        request.sample_pct,
    )


# The membership step's bound: past it more than half the field's points are rejected, the answer isn't broad and the
# general path answers.
_MAJORITY_LIMIT = (
    "LIMIT (SELECT total_points / 2 + 1 FROM embedding_viz_meta WHERE dataset_id = $1 AND field_name = $2)"
)


def _scatter_rejections(node, args):
    """Compile only conjunctions of known exclusions; everything else keeps _fids.

    Sample predicates share the normal compiler. Duplicate leaves read their narrow membership table directly, and a
    rejected sample is looked up in the rank (the membership step). A negation shows only the rows that have a value
    (backend/negation.py), so:
    - a concept's exclude rejects the field's points that have no score that keeps them, the unscored included: one
      anti-join over the rank against the concept's scores, whose rows are rank rows already (`ranked`), so they skip
      the membership step. Its passing scores are counted first against the majority of the points: more than half
      of them passing rejects more than half the points, so the general path answers at once. The anti-join stops at
      that majority too, which covers many unscored points with few passing;
    - a tags exclusion rejects the untagged samples too. They are often most of a dataset, so the source is counted
      first, up to the admission's cap, like the probed ones: over it, the general path answers at once.
    Each source gives (id, ranked). The answer is (rejected, shape, capped, majority): `shape` holds 'ranked' when a
    source is ranked and 'large' when the tags source is there (its membership is left to the planner); `capped` the
    sources the admission counts first against the probed sources' cap, `majority` those it counts against the
    majority of the field's points."""
    from .datasets import parse_filter_node

    sources = []
    capped: List[str] = []  # counted first against the cap: the PK-probed sources and the tags source
    majority: List[str] = []  # counted first against the majority of the points: a concept's passing scores
    sample_predicates = []
    tag_predicates = []
    concept_ids = set()
    shape = set()

    def visit(part):
        if 'logic' in part or 'filters' in part:
            logic = part.get('logic', 'AND').upper()
            children = part.get('filters', [])
            if logic == 'AND':
                return all(visit(child) for child in children)
            if logic == 'NOT' and len(children) == 1:
                child = children[0]
                if child.get('field') == 'tags' and child.get('operator', '=').lower() in ('in', 'contains'):
                    sql, _ = parse_filter_node(child, args, len(args) + 1)
                    tag_predicates.append(sql)
                    return True
            return False
        op = part.get('operator', '=').lower()
        value = part.get('value')
        if 'field' not in part:
            return False
        if op == 'concept_exclude':
            cfg = value if isinstance(value, dict) else {}
            if cfg.get('concept_id') is None:
                return True
            # The normal filter is compiled first and validates the comparison.
            cmp = str(cfg.get('op', '>'))
            if cmp not in ('>', '>=', '<', '<='):
                return False
            idx = len(args) + 1
            args.extend([int(cfg['concept_id']), float(cfg.get('threshold', 0.5))])
            concept_ids.add(int(cfg['concept_id']))
            # The field's points with no score that keeps them (none, or one that passes the cut): one anti-join over
            # the rank, which holds every point, cut at the majority (reaching it, the answer isn't broad). On a
            # million points with 1% unscored it took 0.20 s, where the passing scores' PK probes took 0.21 s and the
            # two sources with the unscored probed too 0.7 s.
            sources.append(
                f"SELECT id, ranked FROM (SELECT r.sample_id AS id, TRUE AS ranked FROM embedding_viz_rank r "
                f"WHERE r.dataset_id = $1 AND r.field_name = $2 AND NOT EXISTS (SELECT 1 "
                f"FROM embedding_concept_scores _s WHERE _s.concept_id = ${idx} AND _s.sample_id = r.sample_id "
                f"AND NOT (_s.score {cmp} ${idx + 1})) {_MAJORITY_LIMIT}) _ranked{idx}",
            )
            majority.append(
                f"SELECT 1 FROM embedding_concept_scores WHERE concept_id = ${idx} AND score {cmp} ${idx + 1}",
            )
            shape.add('ranked')
            return True
        if op == 'collapse_duplicates':
            if value:
                args.append(value)
                sources.append(
                    f"SELECT DISTINCT sample_id AS id, FALSE AS ranked FROM sample_dup_secondary "
                    f"WHERE dataset_id = $1 AND hash_config = ${len(args)}",
                )
                capped.append(
                    f"SELECT 1 FROM sample_dup_secondary WHERE dataset_id = $1 AND hash_config = ${len(args)}",
                )
            return True
        positive = None
        if part['field'] == 'media_type' and op == '!=' and value == 'object':
            positive = {**part, 'operator': '='}
        elif part['field'] == 'tags' and op == 'not in':
            sql, _ = parse_filter_node({**part, 'operator': 'in'}, args, len(args) + 1)
            tag_predicates.append(sql)
            return True
        if positive is None:
            return False
        sql, _ = parse_filter_node(positive, args, len(args) + 1)
        sample_predicates.append(sql)
        return True

    if not visit(node):
        return None
    if sample_predicates:
        sources.append(
            'SELECT id, FALSE AS ranked FROM samples WHERE dataset_id = $1 AND ('
            + ' OR '.join(sample_predicates)
            + ')',
        )
    if tag_predicates:
        # The samples a tags exclusion rejects: those with a tag it names, and those with no tags.
        tagged = ' OR '.join([*tag_predicates, 'array_length(tags, 1) IS NULL'])
        sources.append(f'SELECT id, FALSE AS ranked FROM samples WHERE dataset_id = $1 AND ({tagged})')
        capped.append(f'SELECT 1 FROM samples WHERE dataset_id = $1 AND ({tagged})')
        shape.add('large')
    if not sources:
        return None
    # UNION makes overlapping rejections unique. The final rank membership lookup scopes every source that isn't
    # ranked to the requested dataset/field and excludes missing coords; a ranked source is rank rows of it already.
    rejected = ' UNION '.join(sources)
    if concept_ids:
        # One guard for every concept, outside the sources (as parse_filter_node places it). That they are the
        # dataset's is checked before the statement runs (_query_broad_exclusions).
        args.append(sorted(concept_ids))
        rejected = (
            f"SELECT id, ranked FROM ({rejected}) _rejected WHERE (SELECT require_concept_scores(${len(args)}::int[]))"
        )
    return rejected, frozenset(shape), capped, majority


# Probing the rank primary key once per duplicate rejection only beats the general
# path while those rejections are a modest share of the field. The admission threshold
# limits random index probes; larger sources go straight to the general path.
PROBED_REJECTION_SHARE = 0.30


async def _query_broad_exclusions(dataset_id, request):
    if _is_patch_scale_field(request.field) or request.include_fields:
        return None
    args: List[Any] = [dataset_id, request.field]
    compiled = _scatter_rejections(request.filters, args)
    if compiled is None:
        return None
    rejected, shape, capped, majority = compiled
    # The concepts are the dataset's (a 400), before the statement's readiness guard could name another dataset's.
    from .datasets import require_known_concepts

    await require_known_concepts(request.filters, dataset_id)
    pct = max(0, min(100, request.sample_pct))
    # Admission: a bounded count of each counted source (the probed ones, index-only, and the tags source), before
    # any probe runs. The sum bounds the probes and the tags source's size (overlaps count twice, which only makes the
    # bound stricter). A concept's passing scores are counted against the majority of the points instead (each is a
    # rejected point when it is on the map; scores off the map only fall back sooner). Over a bound, the meta row is
    # filtered out, nothing below runs, and the caller falls back.
    checks = []
    if capped:
        bound = ' + '.join(
            f'(SELECT count(*) FROM ({source} LIMIT (SELECT n + 1 FROM cap)) c{i})' for i, source in enumerate(capped)
        )
        checks.append(f'{bound} <= n')
    checks += [
        f'(SELECT count(*) FROM ({source} LIMIT (SELECT half + 1 FROM cap)) m{i}) <= half'
        for i, source in enumerate(majority)
    ]
    admission = ''
    admitted = ''
    if checks:
        admission = f"""cap AS MATERIALIZED (
            SELECT floor(total_points * {PROBED_REJECTION_SHARE})::bigint AS n, total_points / 2 AS half
            FROM embedding_viz_meta WHERE dataset_id = $1 AND field_name = $2
        ), admitted AS MATERIALIZED (SELECT {' AND '.join(checks)} AS ok FROM cap),
        """
        admitted = ' AND (SELECT ok FROM admitted)'
    # The membership step: narrow sources benefit from PK probes, and they stop once a majority is rejected (only the
    # broad branch consumes the total below). The tags source can be larger, so its join strategy is left to the
    # planner (as in the measured queries; a LIMIT biases it toward nested loops). A ranked source's rows are rank rows
    # already and skip the step.
    large = 'large' in shape
    limit = _MAJORITY_LIMIT
    membership = (
        "SELECT j.id FROM rejected j CROSS JOIN LATERAL (SELECT 1 FROM embedding_viz_rank r "
        f"WHERE r.dataset_id = $1 AND r.field_name = $2 AND r.sample_id = j.id{'' if large else ' OFFSET 0'}) matched"
        f"{' WHERE NOT j.ranked' if 'ranked' in shape else ''}{'' if large else ' ' + limit}"
    )
    excluded = f"SELECT id FROM rejected WHERE ranked UNION ({membership})" if 'ranked' in shape else membership
    # With the 3D places the rank-range scan below is no longer answered from the index alone: it reads the rank rows.
    place3 = ", r.x3, r.y3, r.z3" if request.include_3d else ""
    none3 = ", NULL::real AS x3, NULL::real AS y3, NULL::real AS z3" if request.include_3d else ""
    names3 = ", x3, y3, z3" if request.include_3d else ""
    rows = await db.fetch(
        f"""WITH {admission}rejected AS MATERIALIZED ({rejected}),
        excluded AS MATERIALIZED ({excluded}), meta AS MATERIALIZED (
            SELECT total_points, occupied_cells, total_points - (SELECT count(*) FROM excluded) AS total
            FROM embedding_viz_meta WHERE dataset_id = $1 AND field_name = $2 AND occupied_cells > 0{admitted}
        ), budget AS MATERIALIZED (
            SELECT *, CASE WHEN {pct} IN (0, 100) OR total <= 100000 THEN total
                           ELSE floor(total::double precision * {pct} / 100)::bigint END AS max_points
            FROM meta
        ), points AS (
            -- OFFSET 0 keeps the covering rank-range scan; the anti-join (not NOT IN, which
            -- degrades to a per-row rescan when the ids exceed work_mem) is applied on top.
            SELECT r.sample_id, r.x, r.y{place3} FROM (
                SELECT r.sample_id, r.x, r.y{place3} FROM embedding_viz_rank r
                WHERE r.dataset_id = $1 AND r.field_name = $2
                  AND (SELECT total * 2 >= total_points FROM budget)
                  AND r.rank <= (
                      SELECT (CASE WHEN max_points >= total THEN 2147483647 ELSE
                          greatest(1, ceil(max_points::double precision / occupied_cells *
                              greatest(1.0, total_points::double precision / greatest(1, total)))) - 1 END)::integer
                      FROM budget
                  )
                OFFSET 0
            ) r
            WHERE NOT EXISTS (SELECT 1 FROM excluded x WHERE x.id = r.sample_id)
            LIMIT (SELECT max_points + 1 FROM budget)
        )
        SELECT NULL::integer AS sample_id, NULL::real AS x, NULL::real AS y{none3},
               total, max_points, total * 2 >= total_points AS broad FROM budget
        UNION ALL SELECT sample_id, x, y{names3}, NULL::bigint, NULL::bigint, NULL::boolean FROM points""",
        *args,
    )
    if not rows or rows[0]['sample_id'] is not None or not rows[0]['broad']:
        return None
    # The old filtered LIMIT has no ORDER BY. If the quota overfills, a different
    # plan could pick a different subset; retain that path for saturated quotas.
    if len(rows) - 1 > rows[0]['max_points']:
        return None
    return rows[1:], rows[0]['total']


async def _query_embeddings_with_filter(
    id,
    request,
    base_fields_q,
    extra_qualified,
    outer_clause,
    needs_samples_join,
    filter_sql,
    filter_args,
):
    """Filtered path: materialize matching sample IDs into a temp table once,
    then run all sub-queries against it. Avoids re-scanning the heap per
    sub-query (4× speedup on JSONB-key filters)."""
    broad = await _query_broad_exclusions(id, request)
    if broad is not None:
        return broad

    # Embedding-side conditions only — sample filter lives in the temp table
    if _is_patch_scale_field(request.field):
        e_cond = "e.field_name LIKE $1 AND e.x IS NOT NULL"
        e_args: List[Any] = [f"{request.field}_%"]
    else:
        e_cond = "e.field_name = $1 AND e.x IS NOT NULL"
        e_args = [request.field]

    async with db.pool.acquire() as conn:
        async with conn.transaction():
            # Materialize filtered sample IDs. $1 is dataset_id, filter_sql
            # references $2..$N (we constructed it with arg_idx=2 above).
            await conn.execute(
                f"CREATE TEMP TABLE _fids ON COMMIT DROP AS "
                f"SELECT id FROM samples WHERE dataset_id = $1 AND {filter_sql}",
                id,
                *filter_args,
            )
            await conn.execute("CREATE INDEX ON _fids(id)")
            await conn.execute("ANALYZE _fids")

            # Fast path: precomputed ranks joined to the filtered _fids set.
            if not _is_patch_scale_field(request.field):
                meta = await _viz_meta(conn, id, request.field)
                if meta and meta['occupied_cells']:
                    return await _fast_rank_rows(
                        conn,
                        id,
                        request.field,
                        extra_qualified,
                        request.sample_pct,
                        meta,
                        fids_join=True,
                        include_3d=request.include_3d,
                    )

            from_clause = "embedding_coordinates e JOIN _fids f ON e.sample_id = f.id"
            if needs_samples_join:
                from_clause += " JOIN samples s ON e.sample_id = s.id"

            return await _run_grid_sampled_query(
                conn,
                from_clause,
                e_cond,
                e_args,
                len(e_args) + 1,
                base_fields_q,
                extra_qualified,
                outer_clause,
                request.sample_pct,
            )


def _value_codes(rows, key: str):
    """Each row's value under `key` as a number, and the list those numbers index: every different value once, in the
    order first met. A row without the key has no value (None), as the JSON answer leaves the key out of its point.
    Values are told apart by type too (Python holds True equal to 1), and a list, an array field's value, by its items.
    """
    codes = np.empty(len(rows), dtype='<u4')
    seen: dict = {}
    values: list = []
    for at, row in enumerate(rows):
        value = row[key] if key in row else None
        mark = (type(value), tuple(value) if isinstance(value, list) else value)
        try:
            code = seen.get(mark)
        except TypeError:  # a value that cannot be a dictionary key (a list holding lists): told by its JSON text
            mark = (type(value), json.dumps(jsonable_encoder(value), sort_keys=True))
            code = seen.get(mark)
        if code is None:
            code = seen[mark] = len(values)
            values.append(value)
        codes[at] = code
    return codes, values


# A number as PostgreSQL writes a JSON one and as a person would type one: JavaScript's Number() and Python's float()
# read exactly these alike. Not a blank, a padded number, hexadecimal, "Infinity" or digits with "_": the two read
# those differently, or the panel has a rule of its own for them. The digits are 0 to 9 and no others: `\d` would
# also take the digits of every other script, which float() reads as numbers and Number() does not.
_PLAIN_NUMBER = re.compile(r'[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?')


def _value_numbers(rows, key: str):
    """Each row's value under `key` as a float64, NaN where it has no number, or None when the values cannot be told
    as numbers for certain. The panel colours a number field by `Number(value)` of a number or a non-blank text, kept
    if finite (frontend/components/embeddings-panel.tsx, finiteNumericValue), and what is sent here must give it the
    same numbers: a number is itself, a text that is a plain number is that number, no value and true or false are no
    number, and a number too large to be finite is none either. Any other text (a word, a blank, a padded or
    hexadecimal number) makes this None: the caller then sends the values as they are and the panel applies its rule.
    """
    numbers = np.full(len(rows), np.nan, dtype='<f8')
    for at, row in enumerate(rows):
        value = row[key] if key in row else None
        if value is None or isinstance(value, bool):
            continue
        if isinstance(value, str):
            if not _PLAIN_NUMBER.fullmatch(value):
                return None
        elif not isinstance(value, (int, float)):
            return None
        number = float(value)
        if math.isfinite(number):
            numbers[at] = number
    return numbers


def _tile_columns(tiles: List[str]) -> List[str]:
    """The compact form's columns for a point's tile, in place of e.field_name, so that no name is held per point:
    `tile_number`, the tile's place in the scale's grid (`tiles`: coordinates.scale_tiles) counted from 1, and
    `tile_name` only where the name is no tile of this scale (the map's query matches more loosely: clip_patch_1x1 takes
    clip_patch_1x16's points). The grid's names are compared one by one: taking the number out of each name with a
    pattern made the whole answer of a 665,920-point map take 7.5 s, measured, where this takes 1.9 s. They go into
    the SQL: a safe name only."""
    names = ", ".join(f"'{name}'" for name in tiles)
    number = f"array_position(ARRAY[{names}]::text[], e.field_name::text)"
    return [f"{number} AS tile_number", f"CASE WHEN {number} IS NULL THEN e.field_name END AS tile_name"]


def _tile_codes(rows, grid: List[str]):
    """Each row's tile (_tile_columns) as an index into the list of the tile names that occur in `rows`, and that
    list, by the tiles' row and then column."""
    met: dict = {}  # a tile's number, or its name, -> its code in the order first met
    codes = np.empty(len(rows), dtype='<u4')
    for at, row in enumerate(rows):
        tile = row['tile_number'] if row['tile_name'] is None else row['tile_name']
        codes[at] = met.setdefault(tile, len(met))
    names = [tile if isinstance(tile, str) else grid[tile - 1] for tile in met]

    def place(code: int):
        m = _PATCH_RC_RE.search(names[code])
        return (int(m.group(1)), int(m.group(2)), names[code]) if m else (math.inf, math.inf, names[code])

    order = sorted(range(len(names)), key=place)
    ordered = np.empty(len(order), dtype='<u4')
    ordered[order] = np.arange(len(order), dtype='<u4')
    return ordered[codes], [names[code] for code in order]


def _embeddings_binary_response(
    rows,
    total: int,
    rank_stale: bool = False,
    map_state=None,
    layout_id=None,
    value_key: Optional[str] = None,
    value_numbers: bool = False,
    layout3_id=None,
    include_3d: bool = False,
    tiles: Optional[List[str]] = None,
    flat: bool = False,
) -> Response:
    """Pack the scatter's points as a columnar binary payload: a 4-byte LE header length, a JSON header (space-padded
    to a 4-byte boundary), then int32[count] sample_id, float32[count] x, float32[count] y. ~½ the bytes of JSON and
    no big-array JSON.parse on the client — the typed arrays drop straight into the scatter's Float32Array storage.

    With `value_key` (the one include field, the map's colour-by) a fourth column follows, uint32[count]: each point's
    value as an index into the header's `value.values`, which lists every different value once, exactly as the JSON
    answer gives it under `value.key`. A million points with one field are then 16 MB plus the different values,
    where the JSON answer repeats the field's name and value in every point.

    A patch map (`tiles`: its scale's grid) has one more column before the value's, uint32[count] `tile`: each point's
    tile as an index into the header's `tiles`, the tile field names in the answer by row and then column
    (_tile_codes).

    A field whose every value differs (a measurement) would list as many values as there are points. With
    `value_numbers`, and when every value is a number for certain (_value_numbers), the fourth column is instead
    float64[count], NaN where a point has no number, and the header's `value` is `{"key", "numbers": true}`. It starts
    4 bytes off an 8-byte boundary when the count is odd: a reader copies it out before reading it as float64.

    With `include_3d` three more float32[count] columns follow y, before any tile or value column: x3, y3, z3, each
    point's place in the map's 3D layout, NaN in all three where it has none. The header's `layout3_id` names that
    layout in every answer, asked for or not (null: the map has no 3D layout).
    """
    n = len(rows)
    ids = np.fromiter((r['sample_id'] for r in rows), dtype='<i4', count=n)
    xs = np.fromiter((r['x'] for r in rows), dtype='<f4', count=n)
    ys = np.fromiter((r['y'] for r in rows), dtype='<f4', count=n)
    described: dict = {
        "count": n,
        "total": total,
        "sampled": n < total,
        "rank_stale": rank_stale,
        "map_state": map_state,
        "layout_id": layout_id,
        "layout3_id": layout3_id,
        "flat": flat,
        "fields": ["sample_id", "x", "y"],
    }
    columns = ids.tobytes() + xs.tobytes() + ys.tobytes()
    if include_3d:
        described["fields"] += ["x3", "y3", "z3"]
        for name in ("x3", "y3", "z3"):
            places = (np.nan if r[name] is None else r[name] for r in rows)
            columns += np.fromiter(places, dtype='<f4', count=n).tobytes()
    if tiles is not None:
        codes, described["tiles"] = _tile_codes(rows, tiles)
        described["fields"] = [*described["fields"], "tile"]
        columns += codes.tobytes()
    if value_key is not None:
        described["fields"] = [*described["fields"], "value"]
        numbers = _value_numbers(rows, value_key) if value_numbers else None
        if numbers is not None:
            described["value"] = {"key": value_key, "numbers": True}
            columns += numbers.tobytes()
        else:
            codes, values = _value_codes(rows, value_key)
            described["value"] = {"key": value_key, "values": values}
            columns += codes.tobytes()
    # `default` is asked only for a value JSON has no form for (a datetime): the form the JSON answer gives it.
    header = json.dumps(described, default=jsonable_encoder).encode("utf-8")
    header += b" " * ((-len(header)) % 4)  # pad so the columns start 4-byte aligned
    return Response(content=struct.pack("<I", len(header)) + header + columns, media_type="application/octet-stream")


async def _map_status(dataset_id: int, field: str):
    # layout_id: the map's current layout (embedding_layouts). Null, with no row, until the map is first laid out
    # again after the upgrade that added it: a lasso saved without a layout id was drawn on that layout, so it is
    # stale only once this is set or changes.
    # layout3_id: the map's 3D layout, of its own (a 2D layout laid out again does not change it). Null: it has none.
    # flat: its x, y are a view of its 3D places.
    return await db.fetchrow(
        """SELECT (SELECT rank_stale FROM embedding_viz_meta WHERE dataset_id = $1 AND field_name = $2) AS rank_stale,
                  m.model_id, m.refitted_at, l.layout_id::text AS layout_id, l.layout3_id::text AS layout3_id,
                  l.flat_projection IS NOT NULL AS flat
           FROM (SELECT 1) one LEFT JOIN embedding_map_state m ON m.dataset_id = $1 AND m.field_name = $2
           LEFT JOIN embedding_layouts l ON l.dataset_id = $1 AND l.field_name = $2""",
        dataset_id,
        field,
    )


# How many points one json.dumps call encodes in the map query's JSON answer. The call holds the interpreter lock
# from start to end, and nothing else in the worker runs meanwhile: a slice of this size takes a few milliseconds,
# where the whole answer of a map of 3.7M points took 4 seconds, and 9 with 3D places. Measured on that map with 3D
# places (2026-12-23), a trivial request to the same worker during the encoding took 119 ms at the median with slices
# of 50,000 points, 54 ms with 10,000 and 37 ms with 2,000, and the encoding was no slower for the smaller slices.
POINTS_PER_ENCODE = 2_000


class RequestGone(Exception):
    """Raised in the thread that encodes an answer when its request was cancelled meanwhile: a thread cannot be
    cancelled, so it looks before every slice and ends there."""


class PointsJSON(Response):
    """The map query's JSON answer, sent as the pieces it was built in. They are never joined, so a body of a
    gigabyte is held once; its length is known, so the client gets the Content-Length it always got."""

    media_type = "application/json"

    def __init__(self, pieces: List[bytes]):
        super().__init__()
        self.pieces = pieces
        self.headers["content-length"] = str(sum(len(piece) for piece in pieces))

    async def __call__(self, scope, receive, send) -> None:
        await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
        last = len(self.pieces) - 1
        for at, piece in enumerate(self.pieces):
            await send({"type": "http.response.body", "body": piece, "more_body": at < last})


def points_json(
    rows,
    request: "EmbeddingsRequest",
    is_patch: bool,
    tail: Dict[str, Any],
    gone: threading.Event,
) -> List[bytes]:
    """The map query's JSON answer, `{"points": [...], **tail}`, as pieces of bytes: the bytes FastAPI's own encoding
    of that dict gives (JSONResponse after jsonable_encoder), made without either.

    It runs in a thread (get_embeddings_post), so the event loop serves other requests meanwhile, and it builds and
    encodes the points a slice at a time straight from the rows, so no encoding call holds the interpreter lock for
    long and no list of every point's dict is ever held. jsonable_encoder is json.dumps' `default` here: it is called
    for a value that is not JSON's own (an include field's date, decimal or id), not run over the whole answer, which
    was three quarters of the time. A value JSON cannot hold (NaN) raises, before any byte is sent.

    It takes the rows from the caller: each slice's rows are let go once they are encoded (the list keeps its length,
    with None in their places). Released in one go when the handler returns, the rows of a map of 3.7M points held
    the event loop for a quarter of a second; a slice's go in a few milliseconds, in this thread, and the memory
    they held is free while the answer grows.

    `gone` is set when the request was cancelled: the encoding ends before its next slice (RequestGone). The server
    cancels a handler whose client left only for a guest on a public server (RequestLimitsMiddleware); for any other
    caller the encoding runs to its end."""

    def encode(value: Any) -> bytes:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            default=jsonable_encoder,
        ).encode("utf-8")

    pieces = [b'{"points":[']
    for start in range(0, len(rows), POINTS_PER_ENCODE):
        if gone.is_set():
            raise RequestGone
        points = []
        for row in rows[start : start + POINTS_PER_ENCODE]:
            r = {"sample_id": row['sample_id'], "x": row['x'], "y": row['y']}
            if request.include_3d:
                r.update(x3=row['x3'], y3=row['y3'], z3=row['z3'])
            if is_patch and 'field_name' in row:
                r['field_name'] = row['field_name']
                # Extract position label for color-by (e.g. "r2c3" from "clip_patch_4x4_r2c3")
                m = _PATCH_RC_RE.search(row['field_name'])
                if m:
                    r['patch_position'] = f"r{m.group(1)}c{m.group(2)}"
            if request.include_fields:
                for fn in request.include_fields:
                    # Dotted fields are aliased: "detections.label" → "detections_label"
                    alias = fn.replace('.', '_') if '.' in fn else fn
                    if alias in row:
                        r[alias] = row[alias]
                    elif fn in row:
                        r[fn] = row[fn]
            points.append(r)
        # Without its brackets, and after the first with the comma that joins it to the slice before.
        pieces.append(b"," + encode(points)[1:-1] if start else encode(points)[1:-1])
        _let_go(rows, start)
    pieces.append(b"]," + encode(tail)[1:])
    return pieces


def _let_go(rows, start: int) -> None:
    """Release one slice of an answer's rows, in the thread that built from them (points_json)."""
    rows[start : start + POINTS_PER_ENCODE] = [None] * len(rows[start : start + POINTS_PER_ENCODE])


def _binary_answer(rows, *described) -> Response:
    """The binary answer (_embeddings_binary_response), built in a thread, which then lets the rows go a slice at a
    time as points_json does, instead of leaving them to be released in one go on the event loop."""
    response = _embeddings_binary_response(rows, *described)
    for start in range(0, len(rows), POINTS_PER_ENCODE):
        _let_go(rows, start)
    return response


@router.post("/query")
@guest_heavy
async def get_embeddings_post(id: int, request: EmbeddingsRequest, format: str = "json", tile_column: bool = False):
    """Get embeddings for scatter plot visualization.

    For large datasets, samples points (precomputed even-coverage ranks from
    embedding_viz_rank when available, else grid-stratified) to bound the client cost
    while keeping spatial coverage of the UMAP space, including sparse outlier regions.
    Use /select-region for lasso selection which queries ALL points.

    `format=bin` returns a columnar binary payload — see _embeddings_binary_response: the points, and with one
    include field (the map's colour-by) its values as one more column. A patch map is answered so only with
    `tile_column` (each point's tile is one more column): a page loaded before there was one reads JSON. Falls back to
    JSON for more than one include field.

    Every answer names the map's 3D layout (`layout3_id`, null when it has none). With `include_3d` each point also
    carries its place in it (x3, y3, z3), or none where it has no place: the points are the ones the answer would
    hold without it, so a map drawn in 3D leaves those out and can say how many. A patch scale's 3D layout is one
    for all its tiles, so it is asked of the scale: not of a tile (400).
    """
    if request.include_3d and tile_scale(request.field):
        raise HTTPException(
            status_code=400,
            detail=f"A tile has no 3D layout of its own: ask for its patch scale, {tile_scale(request.field)}",
        )
    # Build SELECT — qualified for direct JOIN, unqualified for subquery wrapper
    array_fields = await _array_field_names(id) if request.include_fields else None
    extra_qualified, extra_unqualified = _build_include_fields(request.include_fields, array_fields=array_fields)
    is_patch = _is_patch_scale_field(request.field)
    # Binary: the points, and one include field's values with them. A patch map only when its tiles are asked for as a
    # column, and under a name that can go into the SQL (_tile_columns), as every uploaded patch field's can, with a
    # grid no larger than a real one (scale_tiles). More than one include field stays JSON.
    tiles = scale_tiles(request.field) if is_patch and tile_column and _validate_field_name(request.field) else None
    binary = format == "bin" and len(request.include_fields or []) <= 1 and (not is_patch or tiles is not None)
    base_fields_q = ["e.sample_id", "e.x", "e.y"]
    base_fields_u = ["sample_id", "x", "y"]
    if is_patch:
        base_fields_q += _tile_columns(tiles) if binary and tiles is not None else ["e.field_name"]
        base_fields_u += ["tile_number", "tile_name"] if binary else ["field_name"]
    if request.include_3d:
        base_fields_q += ["e.x3", "e.y3", "e.z3"]
        base_fields_u += ["x3", "y3", "z3"]
    outer_clause = ", ".join(base_fields_u + extra_unqualified)
    needs_samples_join = bool(extra_qualified)

    # When explicit filters are present, the sample filter is run 4× per
    # request (count, extent, occupied cells, sample). On large filtered
    # row sets the planner picks a nested-loop join with a wildly low row
    # estimate — performance collapses. We materialize matching sample IDs
    # into a per-request temp table once so all sub-queries hash-join
    # against a small set with accurate cardinality.
    use_temp = request.filters is not None

    if use_temp:
        # Build sample-side filter SQL (without dataset_id; we add it explicitly)
        from ..routers.datasets import get_promoted_numeric_fields, parse_filter_node

        filter_args: List[Any] = []
        assert request.filters is not None  # use_temp ⇒ filters present (set just above)
        # Pass dataset_id so cross-grain ops (cg_self/parent_matches/has_matching_object, sent by
        # the grain-wrapped scatter filter) scope their subquery to this dataset. The temp-table
        # query is `FROM samples` (no alias), so the ops' default `samples.*` references resolve.
        filter_sql, _ = parse_filter_node(
            request.filters,
            filter_args,
            2,
            None,
            await get_promoted_numeric_fields(id),
            id,
            array_columns=await _array_field_names(id),
        )
        # parse_filter_node may return TRUE for empty/no-op filters; treat as no filter
        if not filter_sql or filter_sql == "TRUE":
            use_temp = False

    # A map re-fit publishes all of a map's points in one transaction, and each query below reads one
    # snapshot. Reading the map's identity before and after makes the points and the map_state (and
    # layout ids) they are reported with agree: if a new layout was written in between, read the points again.
    before = await _map_status(id, request.field)
    for _ in range(2):
        if not use_temp:
            # Fast path: no explicit filters. Filter on dataset_id directly via
            # the embeddings → samples join.
            rows, total = await _query_embeddings_no_filter(
                id,
                request,
                base_fields_q,
                extra_qualified,
                outer_clause,
            )
        else:
            rows, total = await _query_embeddings_with_filter(
                id,
                request,
                base_fields_q,
                extra_qualified,
                outer_clause,
                needs_samples_join,
                filter_sql,
                filter_args,
            )
        status = await _map_status(id, request.field)
        if all(status[key] == before[key] for key in ('model_id', 'layout_id', 'layout3_id')):
            break
        before = status

    if rows is None:
        rows, total = [], 0

    # Coverage-rank staleness: x/y are always current (the embeddings
    # coordinate-table trigger keeps the rank table in sync), but the even-coverage ORDER may
    # predate a re-projection until the next full recompute_viz_rank.
    rank_stale = bool(status['rank_stale'])
    map_state = map_state_summary(status)

    if binary:
        value_key = None
        if request.include_fields:
            # The key the JSON answer below gives this field's value: a dotted name's alias, or the name.
            fn = request.include_fields[0]
            alias = fn.replace('.', '_')
            value_key = alias if not rows or alias in rows[0] else fn
        # Built in a thread, as the JSON answer below is: 0.6 s for a map of 3.7M points, 1.5 s with their 3D places
        # (measured 2026-12-23), in which the loop serves other requests. It is one pass with no place to stop, so a
        # request that was cancelled meanwhile costs that pass and no more.
        return await asyncio.to_thread(
            _binary_answer,
            rows,
            total,
            rank_stale,
            map_state,
            status['layout_id'],
            value_key,
            request.value_numbers,
            status['layout3_id'],
            request.include_3d,
            tiles,
            status['flat'],
        )

    tail = {
        "total": total,
        "sampled": len(rows) < total,
        "rank_stale": rank_stale,
        "map_state": map_state,
        "layout_id": status['layout_id'],
        "layout3_id": status['layout3_id'],
        "flat": status['flat'],
    }
    # The rows are in memory and every statement above gave its connection back: the answer is built in a thread
    # (points_json), with the event loop and the database's connections free for other requests meanwhile.
    gone = threading.Event()
    try:
        pieces = await asyncio.to_thread(points_json, rows, request, is_patch, tail, gone)
    except asyncio.CancelledError:
        gone.set()  # this request was cancelled: the thread, which cannot be, ends before its next slice
        raise
    return PointsJSON(pieces)


# --- Region selection (full dataset, not sampled) ---


@router.post("/select-region")
@guest_heavy
async def select_region(id: int, request: RegionSelectRequest):
    """Return ALL sample IDs within a UMAP polygon, or with `cuts` within a region of the map's 3D layout.

    For a polygon: uses bounding box as a fast pre-filter, then exact point-in-polygon
    test on the results. For cuts: the database tests each point, as the region filter does.
    Queries the full dataset, not just the sampled visualization points.
    """
    poly, cuts = request.polygon, request.cuts
    if (poly is None) == (cuts is None):
        raise HTTPException(status_code=400, detail="Give either a polygon or cuts")
    is_patch = _is_patch_scale_field(request.field)
    if cuts is not None and tile_scale(request.field):
        raise HTTPException(
            status_code=400,
            detail="A region of a 3D layout is of a patch scale or a whole-image field, not one tile of a scale",
        )

    from .datasets import _region_3d_cuts, get_promoted_numeric_fields, region_points_sql

    if poly is not None and len(poly) < 3:
        return {"token": None, "total": 0}
    views = _region_3d_cuts(cuts) if poly is None else []

    where_clause, args, arg_idx = _build_where(
        id,
        request.field,
        request.filters,
        await _array_field_names(id),
        await get_promoted_numeric_fields(id) if request.filters else None,
    )
    if poly is not None:
        # Bounding box pre-filter
        xs = [p[0] for p in poly]
        ys = [p[1] for p in poly]
        args.extend([min(xs), max(xs), min(ys), max(ys)])
        area = f"e.x >= ${arg_idx} AND e.x <= ${arg_idx + 1} AND e.y >= ${arg_idx + 2} AND e.y <= ${arg_idx + 3}"
    elif views:
        # The region filter's own test, which also keeps a scale's match to its tiles exactly.
        area, _ = region_points_sql(request.field, views, args, arg_idx, row='e')
    else:
        area = "FALSE"

    select_fields = "e.sample_id, e.x, e.y" + (", e.field_name" if is_patch else "")

    rows = await db.fetch(
        f"""
        SELECT {select_fields} FROM embedding_coordinates e
        JOIN samples s ON e.sample_id = s.id
        WHERE {where_clause} AND {area}
    """,
        *args,
    )

    # Inside is what the outline goes around, however often (the winding number is not 0): how the database's
    # ST_Contains reads a ring that crosses itself, so this count and the `embedding_polygon` filter agree on the
    # middle of a star drawn in one stroke. (Counting crossings, odd meaning inside, left it out.)
    def point_in_polygon(px: float, py: float) -> bool:
        assert poly is not None
        winding = 0
        for i in range(len(poly)):
            (xj, yj), (xi, yi) = poly[i - 1][:2], poly[i][:2]  # the edge from j to i
            side = (xi - xj) * (py - yj) - (px - xj) * (yi - yj)
            if yj <= py < yi and side > 0:
                winding += 1
            elif yi <= py < yj and side < 0:
                winding -= 1
        return winding != 0

    selected = rows if poly is None else [r for r in rows if point_in_polygon(r['x'], r['y'])]
    sample_ids = list(set(r['sample_id'] for r in selected))

    # The embeddings lasso now filters via the live `embedding_polygon` operator
    # (re-evaluated per query, ANDed with the other filters), so we no longer
    # materialize the selection into region_selections — that token was unused and a
    # big lasso wrote millions of throwaway rows. Return the total (+ patches for
    # patch fields) only; `token` stays for response-shape compatibility.
    result: Dict[str, Any] = {"token": None, "total": len(sample_ids)}
    if is_patch:
        result["patches"] = [{"sample_id": r['sample_id'], "field_name": r['field_name']} for r in selected]
    return result


# --- Lookup coordinates for specific sample IDs ---


class CoordinateLookupRequest(BaseModel):
    field: str = "clip"
    sample_ids: List[int]
    include_fields: Optional[List[str]] = None
    # Also each sample's place in the map's 3D layout (x3, y3, z3: null where it has none), as /query gives it.
    include_3d: bool = False


@router.post("/lookup")
@guest_heavy
async def lookup_coordinates(id: int, request: CoordinateLookupRequest):
    """Get UMAP coordinates for specific sample IDs.

    Used to highlight grid-selected samples on the embeddings panel even
    when they aren't in the sampled visualization points.
    """
    if not request.sample_ids:
        return {"points": []}

    array_fields = await _array_field_names(id) if request.include_fields else None
    extra_qualified, extra_unqualified = _build_include_fields(request.include_fields, array_fields=array_fields)
    places = ["e.sample_id", "e.x", "e.y"] + (["e.x3", "e.y3", "e.z3"] if request.include_3d else [])
    select_clause = ", ".join(places + extra_qualified)

    # Scope to THIS dataset so a foreign sample_id can't leak coordinates/metadata
    # from a dataset the caller has no access to (the path dataset access was
    # already verified by require_dataset_access).
    if extra_qualified:
        rows = await db.fetch(
            f"""
            SELECT {select_clause}
            FROM embedding_coordinates e
            JOIN samples s ON e.sample_id = s.id
            WHERE e.field_name = $1 AND e.sample_id = ANY($2) AND e.x IS NOT NULL
              AND s.dataset_id = $3
        """,
            request.field,
            request.sample_ids,
            id,
        )
    else:
        rows = await db.fetch(
            f"""
            SELECT {select_clause}
            FROM embedding_coordinates e
            JOIN samples s ON e.sample_id = s.id
            WHERE e.field_name = $1 AND e.sample_id = ANY($2) AND e.x IS NOT NULL
              AND s.dataset_id = $3
        """,
            request.field,
            request.sample_ids,
            id,
        )

    results = []
    for r in rows:
        point = {"sample_id": r['sample_id'], "x": r['x'], "y": r['y']}
        if request.include_3d:
            point.update(x3=r['x3'], y3=r['y3'], z3=r['z3'])
        for fn in extra_unqualified:
            if fn in r:
                point[fn] = r[fn]
        results.append(point)

    return {"points": results}


class PatchLookupRequest(BaseModel):
    """Lookup coordinates for specific (sample_id, field_name) pairs."""

    patches: List[Dict[str, Any]]  # [{sample_id: int, field_name: str}, ...]
    # Also each tile's place in the scale's 3D layout (x3, y3, z3: null where it has none), as /query gives it.
    include_3d: bool = False


@router.post("/lookup-patches")
@guest_heavy
async def lookup_patch_coordinates(id: int, request: PatchLookupRequest):
    """Get UMAP coordinates for specific patch embeddings by field_name."""
    if not request.patches:
        return {"points": []}

    # Extract unique field_names and sample_ids
    sample_ids = list(set(p['sample_id'] for p in request.patches if 'sample_id' in p))
    field_names = list(set(p['field_name'] for p in request.patches if 'field_name' in p))

    if not sample_ids or not field_names:
        return {"points": []}

    places = ", e.x3, e.y3, e.z3" if request.include_3d else ""
    rows = await db.fetch(
        f"""
        SELECT e.sample_id, e.x, e.y, e.field_name{places}
        FROM embedding_coordinates e
        JOIN samples s ON e.sample_id = s.id
        WHERE e.sample_id = ANY($1) AND e.field_name = ANY($2) AND e.x IS NOT NULL
          AND s.dataset_id = $3
    """,
        sample_ids,
        field_names,
        id,
    )

    # Filter to only the requested pairs
    requested = set(
        (p['sample_id'], p['field_name']) for p in request.patches if 'sample_id' in p and 'field_name' in p
    )
    points = []
    for row in rows:
        if (row['sample_id'], row['field_name']) not in requested:
            continue
        r = {"sample_id": row['sample_id'], "x": row['x'], "y": row['y'], "field_name": row['field_name']}
        if request.include_3d:
            r.update(x3=row['x3'], y3=row['y3'], z3=row['z3'])
        m = _PATCH_RC_RE.search(row['field_name'])
        if m:
            r['patch_position'] = f"r{m.group(1)}c{m.group(2)}"
        points.append(r)

    return {"points": points}


# --- GET endpoint (legacy) ---


@router.get("")
@guest_heavy
async def get_embeddings(
    id: int,
    field: str = "clip",
    filters: Optional[str] = None,
    include_fields: Optional[str] = None,
):
    filter_obj = json.loads(filters) if filters else None
    include_fields_list = [f.strip() for f in include_fields.split(",") if f.strip()] if include_fields else None
    req = EmbeddingsRequest(field=field, filters=filter_obj, include_fields=include_fields_list)
    return await get_embeddings_post(id, req)


def _split_embedding_fields(names) -> list:
    """Split raw embedding field_names into [whole-image fields] + [patch SCALE
    aggregates] (e.g. 'clip_patch_4x4_r0c0' → 'clip_patch_4x4'), both sorted."""
    # A tile by the end of its name: a whole-image field may hold `_patch_` too (`my_patch_model`). Such a name is read
    # by both of /fields' queries, so the whole-image names are a set as well.
    whole, scales = set(), set()
    for fn in names:
        scale = tile_scale(fn)
        if scale:
            scales.add(scale)
        else:
            whole.add(fn)
    return sorted(whole) + sorted(scales)


@router.get("/field-inventory")
async def get_embedding_field_inventory(id: int):
    """EVERY embedding field name stored for this dataset — the raw truth, unaggregated.

    Distinct from `/fields`, which answers a different question: "what can the scatter show?"
    That one reads embedding_viz_meta (only fields with computed COORDS) and collapses patch
    fields into pseudo-scale names like `clip_patch_4x4` — names no row actually has.

    Anything doing data movement or auditing needs this instead. `sync_between_instances` used
    `/fields` and therefore silently skipped whole embedded-but-never-projected fields (a
    dinov3 field with millions of vectors would just not be copied, under a "✅ Sync complete"), and
    asked for the pseudo-names, which match no row and returned 0 vectors.

    Returns real `field_name` values with per-field counts, so a caller can verify completeness.
    """
    rows = await db.fetch(
        """
        SELECT e.field_name, count(*) AS count
        FROM embeddings e
        JOIN samples s ON s.dataset_id = e.dataset_id AND s.id = e.sample_id
        WHERE s.dataset_id = $1
        GROUP BY e.field_name
        ORDER BY e.field_name
        """,
        id,
    )
    return [{"field_name": r['field_name'], "count": r['count']} for r in rows]


@router.get("/fields")
async def get_embedding_fields(id: int):
    """Embedding fields available to visualize (those with computed coords).

    Sourced from embedding_viz_meta — a tiny per-(dataset, field) registry maintained by
    recompute_viz_rank on every projection — so this is an instant PK lookup instead of a
    DISTINCT scan over millions of embedding rows (which was ~2.4s PER query and gated the
    whole scatter on cold load). Falls back to the scan only for a dataset that has never
    been ranked (e.g. coords uploaded without a recompute), which then self-heals on the
    next projection.
    """
    meta_rows = await db.fetch(
        "SELECT field_name FROM embedding_viz_meta WHERE dataset_id = $1",
        id,
    )
    if meta_rows:
        names = [r['field_name'] for r in meta_rows]
        # Patch fields store their 2D coords in embedding_coordinates.x/y and intentionally skip
        # viz_meta (a patch SCALE has no single field to rank — see reduce_embeddings), so
        # they're absent above. Add the reduced patch fields so their scales are selectable
        # in the scatter dropdown — same LIKE scan /patch-scales uses for the grid dropdown.
        patch_rows = await db.fetch(
            """
            SELECT DISTINCT e.field_name FROM embedding_coordinates e
            JOIN samples s ON e.sample_id = s.id
            WHERE s.dataset_id = $1 AND e.field_name LIKE '%patch%' AND e.x IS NOT NULL
            """,
            id,
        )
        names.extend(r['field_name'] for r in patch_rows)
        return _split_embedding_fields(names)

    # Fallback: never-ranked dataset — DISTINCT scan of its embedding field names (fields with
    # vectors, projected or not: the SDK's get_embedding_fields relies on this).
    rows = await db.fetch(
        """
        SELECT DISTINCT field_name FROM embeddings
        JOIN samples s ON s.dataset_id = embeddings.dataset_id AND s.id = embeddings.sample_id
        WHERE s.dataset_id = $1
    """,
        id,
    )
    return _split_embedding_fields(r['field_name'] for r in rows)


@router.get("/patch-scales")
async def get_patch_scales(id: int, field_name: str = "clip"):
    """Return available patch scales for a given embedding field, this dataset's and its followers'.

    Patch embeddings use field_name convention: "{field_name}_patch_{scale}_r{row}c{col}"
    (patch_search.patch_scales).
    """
    async with db.pool.acquire() as conn:
        scales = await patch_search.patch_scales(conn, id, field_name)
    # The scales this dataset holds, and those only a follower holds, whose patch searches go to it
    # (docs/FOLLOWERS.md): `local` false, with its `provider` and whether it's `online`.
    result = []
    for scale, source in scales.items():
        entry: dict = {"scale": scale, "local": source['local']}
        if not source['local']:
            first = source['providers'][0]
            entry.update(
                provider=first['name'],
                online=any(provider['online'] for provider in source['providers']),
                last_seen_at=first['last_seen_at'],
            )
        result.append(entry)
    return result


# --- Raw vectors (for SDK UMAP computation) ---


# Upper bound on ONE page of /vectors. This bounds the page, not what is reachable: keyset
# paging (after_id) still walks every vector in the field. Before it existed, `limit` was
# completely unvalidated, so any caller with dataset access could ask for an arbitrarily large
# page and scale the per-request CPU and memory cost with it.
_MAX_VECTOR_PAGE = 50_000

# Upper bound on the sample ids named in ONE /vectors/by-ids request (the response is ids x fields vectors).
_MAX_VECTOR_BY_IDS = 10_000


def _vectors_to_matrix(rows) -> tuple[np.ndarray, np.ndarray]:
    """Parse a /vectors page into (int32 ids, float32 [n, dim] matrix).

    pgvector comes back from asyncpg as TEXT, so this is the unavoidable parse. `np.fromstring`
    with a separator is the text-mode form (only the binary mode was deprecated) and measured
    ~35% faster than the float() list comprehension it replaces. Runs in a worker thread — see
    the callers.
    """
    n = len(rows)
    ids = np.fromiter((r['sample_id'] for r in rows), dtype='<i4', count=n)
    if n == 0:
        return ids, np.empty((0, 0), dtype='<f4')

    first = np.fromstring(rows[0]['vector'].strip('[]'), dtype='<f4', sep=',')
    dim = int(first.shape[0])
    mat = np.empty((n, dim), dtype='<f4')
    mat[0] = first
    for i in range(1, n):
        v = np.fromstring(rows[i]['vector'].strip('[]'), dtype='<f4', sep=',')
        if v.shape[0] != dim:
            # A rectangular payload can't represent a ragged field. Fail loudly naming the row
            # rather than silently truncating/padding — a mixed-dimension field is itself a bug
            # (wrong-dim upload), and the JSON format can still read it.
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Field has mixed vector dimensions: sample {rows[i]['sample_id']} is "
                    f"{v.shape[0]}-d but the page starts {dim}-d. Re-request with format=json, "
                    f"and fix the field — something uploaded the wrong dimension."
                ),
            )
        mat[i] = v
    return ids, mat


def _vectors_binary_response(rows, total: Optional[int]) -> Response:
    """Columnar binary page: 4-byte LE header length, JSON header, int32[n] ids, float32[n*dim].

    Same envelope as _embeddings_binary_response. This exists because the JSON form of a 10k x
    1024-d page is a ~208MB string that costs seconds to encode; here the bytes are already the
    client's numpy buffer.
    """
    ids, mat = _vectors_to_matrix(rows)
    header = json.dumps(
        {
            "count": int(ids.shape[0]),
            "total": total,
            "dim": int(mat.shape[1]),
            "fields": ["sample_id", "vector"],
            **(
                {"vector_versions": [r['vector_version'] for r in rows]} if rows and 'vector_version' in rows[0] else {}
            ),
        },
    ).encode("utf-8")
    header += b" " * ((-len(header)) % 4)  # pad so the columns start 4-byte aligned
    body = struct.pack("<I", len(header)) + header + ids.tobytes() + mat.tobytes()
    return Response(content=body, media_type="application/octet-stream")


def _vectors_json_response(rows, total: Optional[int]) -> Response:
    """The legacy {"items": [...], "total": n} shape, pre-rendered.

    Returning a Response rather than a dict skips FastAPI's jsonable_encoder pass over every
    vector (the route has no response_model, so it would otherwise fall through to it).

    Rendering in a thread reduces work on the event loop, but json.dumps still holds
    the GIL. The binary format avoids that serialization cost; this path is retained
    for older clients. Compact separators preserve JSONResponse's payload size.
    """
    items = [{"sample_id": r['sample_id'], "vector": _parse_vector(r['vector'])} for r in rows]
    for item, row in zip(items, rows):
        if 'vector_version' in row:
            item['vector_version'] = row['vector_version']
    return Response(
        content=json.dumps({"items": items, "total": total}, separators=(",", ":")),
        media_type="application/json",
    )


@router.get("/vectors")
@guest_heavy
async def get_vectors(
    id: int,
    field_name: str = "clip",
    limit: int = Query(10000, ge=1, le=_MAX_VECTOR_PAGE),
    offset: int = 0,
    after_id: Optional[int] = None,
    pending_only: bool = False,
    response_format: str = Query("json", alias="format", pattern="^(json|binary)$"),
):
    # Pending requests start at the small dataset/field queue, never at embeddings.
    if pending_only:
        source = (
            "embedding_projection_pending p JOIN embeddings e "
            "ON e.dataset_id = p.dataset_id AND e.sample_id = p.sample_id AND e.field_name = p.field_name"
        )
        scope = "p.field_name = $1 AND p.dataset_id = $2"
        cursor = "p.sample_id"
    else:
        source = "embeddings e JOIN samples s ON s.dataset_id = e.dataset_id AND s.id = e.sample_id"
        scope = "e.field_name = $1 AND s.dataset_id = $2"
        cursor = "e.sample_id"
    columns = "e.sample_id, e.vector" + (", e.xmin::text AS vector_version" if pending_only else "")
    if after_id is not None:
        rows = await db.fetch(
            f"SELECT {columns} FROM {source} WHERE {scope} AND {cursor} > $3 ORDER BY {cursor} LIMIT $4",
            field_name,
            id,
            after_id,
            limit,
        )
    else:
        rows = await db.fetch(
            f"SELECT {columns} FROM {source} WHERE {scope} ORDER BY {cursor} LIMIT $3 OFFSET $4",
            field_name,
            id,
            limit,
            offset,
        )

    total = None
    if offset == 0 and not after_id:
        if pending_only:
            total = await db.fetchval(
                "SELECT COUNT(*) FROM embedding_projection_pending WHERE field_name = $1 AND dataset_id = $2",
                field_name,
                id,
            )
        else:
            total = await db.fetchval(f"SELECT COUNT(*) FROM {source} WHERE {scope}", field_name, id)

    # Serialize in a worker thread. Inline, a 10k x 1024-d page cost 8.23s of CPU — pure-Python
    # float parsing, then jsonable_encoder, then json.dumps of a ~91MB string — and
    # compute_visualization pages the whole field, so ONE UMAP fit froze a uvicorn worker in ~8s
    # blocks about 320 times in a row while thumbnails, grid and map requests queued behind it.
    #
    # Measured worst-case event-loop stall for the same page:
    #   inline (before)      8226 ms
    #   json,   in a thread  2086 ms   <- json.dumps holds the GIL; a thread can't fully help
    #   binary, in a thread    28 ms   <- numpy releases it
    # So binary is the real fix and is what the SDK asks for; json stays for older clients.
    if response_format == "binary":
        return await asyncio.to_thread(_vectors_binary_response, rows, total)
    return await asyncio.to_thread(_vectors_json_response, rows, total)


class VectorsByIdsRequest(BaseModel):
    sample_ids: List[int] = Field(..., max_length=_MAX_VECTOR_BY_IDS)
    field_names: List[str] = Field(..., min_length=1)


@router.post("/vectors/by-ids")
@guest_heavy
async def get_vectors_by_ids(id: int, request: VectorsByIdsRequest):
    """Raw vectors for specific samples and fields, in one request.

    The read side `GET /vectors` can't serve: that pages a whole field, so copying a handful of samples
    between datasets (`Dataset.add_samples_from`) would have meant walking every vector in the field.
    Scoped to dataset `id`, so a foreign sample_id returns nothing instead of leaking another dataset's
    vectors. A sample without a requested field simply has no row for it.
    """
    rows = await db.fetch(
        """
        SELECT e.sample_id, e.field_name, e.vector
        FROM embeddings e JOIN samples s ON s.dataset_id = e.dataset_id AND s.id = e.sample_id
        WHERE s.dataset_id = $1 AND e.sample_id = ANY($2) AND e.field_name = ANY($3)
        ORDER BY e.sample_id, e.field_name
        """,
        id,
        request.sample_ids,
        request.field_names,
    )
    items = await asyncio.to_thread(
        lambda: [
            {"sample_id": r['sample_id'], "field_name": r['field_name'], "vector": _parse_vector(r['vector'])}
            for r in rows
        ],
    )
    return {"items": items}


# --- Coordinate upload (for SDK UMAP results) ---


@router.post("/coordinates")
async def upload_coordinates(
    id: int,
    field_name: str,
    coordinates: List[CoordinateUpdate],
    user: dict = Depends(require_level("edit")),
    model_id: Optional[str] = None,
    map_dims: Optional[str] = None,
):
    """Store 2D layout coordinates. Managed maps require their current `model_id` for incremental
    writes and refuse manual replacements. Incremental writes pause only once a re-fit is active.

    `map_dims` is a fit's request: the dataset's layouts setting it started with, a 409 where that has changed. A
    whole layout uploaded onto a flat map (one whose 2D places are a view of its 3D layout) makes it an ordinary
    map. Refused on a flat map (409): projected points, and an upload without `map_dims` that only adds points."""
    if not coordinates:
        await _map_dims_outside_a_write(id, map_dims)
        return {"message": "No coordinates provided", **await _layouts_after(db, id, field_name)}

    # One set-based upsert, scoped to this dataset and existing embeddings.
    sample_ids = [c.sample_id for c in coordinates]
    xs = [c.x for c in coordinates]
    ys = [c.y for c in coordinates]
    versions = [c.vector_version for c in coordinates]
    async with coordinate_write(id, [field_name], model_id, projected=any(versions) or model_id is not None) as conn:
        await require_free_space(
            conn,
            len(coordinates) * COORDINATE_ROW_BYTES,
            f"updating {len(coordinates)} coordinates",
        )
        await _obey_map_dims(conn, id, map_dims)
        flat = False
        if not tile_scale(field_name):  # a patch scale is never flat
            await lock_map_places(conn, id, field_name, shared=True)
            flat = (await _layouts_after(conn, id, field_name))['flat']
        if flat and any(versions):
            raise LayoutsRefusal('map_flat', f"Nothing was stored: {FLAT_MAP_REFUSAL}")
        if any(versions):
            # Projected by the caller's own model, in 2D: no 3D places come with them.
            await conn.execute(
                SAVE_PROJECTED_COORDINATES,
                sample_ids,
                xs,
                ys,
                id,
                field_name,
                versions,
                None,
                None,
                None,
                timeout=120.0,
            )
        elif flat:
            await _save_over_flat_map(conn, id, field_name, sample_ids, xs, ys, a_fits=map_dims is not None)
        else:
            saved = await conn.fetchrow(SAVE_COORDINATES, sample_ids, xs, ys, id, field_name, timeout=120.0)
            # A point already on the map moved, or points were added to a whole-image map with none: a new layout
            # (bump_map_layout). New points on a map that has some are not one. A layout uploaded in several requests
            # may count several times.
            # A fit's upload onto a map with no id gives it one too: its last call names the id its uploads were
            # answered with, and an id left out says the fit stored no 2D layout.
            if saved['new_layout'] or (
                map_dims is not None
                and saved['added']
                and not tile_scale(field_name)
                and (await _layouts_after(conn, id, field_name))['layout_id'] is None
            ):
                await conn.execute('SELECT bump_map_layout($1, $2)', id, field_name)
        after = await _layouts_after(conn, id, field_name)

    return {"message": f"Updated {len(coordinates)} coordinates", **after}


async def _save_over_flat_map(conn, dataset_id: int, field: str, sample_ids, xs, ys, *, a_fits: bool):
    """A 2D layout arriving on a flat map: stored, and the map is flat no longer, with a new 2D layout id. Somebody's
    own upload (not a fit's) that only adds points to a map that has some is refused."""
    had_points = await conn.fetchval(
        'SELECT EXISTS (SELECT 1 FROM embedding_coordinates WHERE dataset_id = $1 AND field_name = $2)',
        dataset_id,
        field,
    )
    saved = await conn.fetchrow(SAVE_COORDINATES, sample_ids, xs, ys, dataset_id, field, timeout=120.0)
    if not a_fits and had_points and saved['added'] and not saved['moved']:
        raise LayoutsRefusal('map_flat', f"Nothing was stored: {FLAT_MAP_REFUSAL}")
    # None of the samples given is a point of this map: no layout arrived.
    if not await conn.fetchval(
        'SELECT EXISTS (SELECT 1 FROM embedding_coordinates WHERE dataset_id = $1 AND field_name = $2 '
        'AND sample_id = ANY($3::int[]))',
        dataset_id,
        field,
        sample_ids,
    ):
        return
    await conn.execute(
        'UPDATE embedding_layouts SET flat_projection = NULL WHERE dataset_id = $1 AND field_name = $2',
        dataset_id,
        field,
    )
    await conn.execute('SELECT bump_map_layout($1, $2)', dataset_id, field)


async def _save_places_3d(
    conn,
    dataset_id: int,
    field: str,
    sample_ids,
    x3,
    y3,
    z3,
    *,
    map_dims: Optional[str] = None,
    projection: Optional[list] = None,
):
    """Store 3D places inside the caller's coordinate_write. `map_dims` is the setting the fit started with (409 where
    the dataset has another now), `projection` the nine numbers the request brings, checked already. On a flat map, and
    on a whole-image map of a '3d' dataset, the map is written as a flat one (_save_flat_places).

    Otherwise for the given samples that are on the map of `field` (SAVE_COORDINATES_3D), with a new 3D layout named
    when it is one: a point that had a 3D place moved, or no point
    of the map had one before this write (whatever id the map still carries from a layout whose places are all
    gone). Places for points that had none, on a map where others have theirs, are not a new layout. A tile's map is
    its patch scale's. Returns the statement's counts (given, on_map, written)."""
    scale = tile_scale(field)
    map_fields = scale_tiles(scale) if scale else [field]
    if map_fields is None or field not in map_fields:
        raise HTTPException(status_code=400, detail=f"{field} is no tile of a patch scale's grid")
    setting = await _obey_map_dims(conn, dataset_id, map_dims)
    if not scale:
        await lock_map_places(conn, dataset_id, field)
        stored = await conn.fetchval(
            'SELECT flat_projection FROM embedding_layouts WHERE dataset_id = $1 AND field_name = $2',
            dataset_id,
            field,
        )
        if stored is not None or setting == '3d':
            places = dict(zip(sample_ids, zip(x3, y3, z3)))  # the last occurrence of a sample wins
            return await _save_flat_places(conn, dataset_id, field, places, stored, projection, insert=setting == '3d')
    saved = await conn.fetchrow(
        SAVE_COORDINATES_3D,
        sample_ids,
        x3,
        y3,
        z3,
        dataset_id,
        field,
        map_fields,
        timeout=120.0,
    )
    if saved['moved'] or (saved['added'] and not saved['had_layout']):
        await conn.execute('SELECT bump_map_layout3($1, $2)', dataset_id, field)
    return saved


async def _save_flat_places(conn, dataset_id: int, field: str, places: dict, stored, projection, *, insert: bool):
    """Store 3D places with their flat view on a flat map, or on a map this makes flat (`stored` None). With `insert`
    a sample that is not on the map is put on it. The view is `projection`; without one the map's own, computed from
    these places where the map is empty or not flat. Both layout ids are new when a point changed, the map was empty or
    not flat, or the view is another."""
    empty = not await conn.fetchval(
        'SELECT EXISTS (SELECT 1 FROM embedding_coordinates WHERE dataset_id = $1 AND field_name = $2)',
        dataset_id,
        field,
    )
    if projection is None and (stored is None or empty):
        from fridge.flat_view import flat_projection  # here: importing fridge loads the whole SDK

        try:
            projection = flat_projection(list(places.values()))
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error))
    saved = await conn.fetchrow(
        SAVE_FLAT_PLACES,
        list(places),
        *([place[axis] for place in places.values()] for axis in range(3)),
        dataset_id,
        field,
        projection,
        insert,
        timeout=120.0,
    )
    another_view = projection is not None and projection != stored
    if saved['on_map'] and (saved['moved'] or empty or another_view):
        await conn.execute('SELECT bump_map_layout($1, $2)', dataset_id, field)
        await conn.execute('SELECT bump_map_layout3($1, $2)', dataset_id, field)
        if another_view:
            await conn.execute(
                'UPDATE embedding_layouts SET flat_projection = $3 WHERE dataset_id = $1 AND field_name = $2',
                dataset_id,
                field,
                projection,
            )
    return saved


@router.post("/coordinates3")
async def upload_coordinates3(
    id: int,
    field_name: str,
    coordinates: Union[List[Coordinate3Update], FlatPlaces],
    user: dict = Depends(require_level("edit")),
    map_dims: Optional[str] = None,
):
    """Store the 3D layout's places of points that are on the map of `field_name`: a second layout of the same points,
    of its own (docs/architecture/DESIGN_DECISIONS.md, "A Map's 3D Layout"). A point is on a map by its 2D place, so a
    sample that has none is left out and counted in `not_on_map`; the 2D places and the map's 2D layout id are never
    touched. A patch scale's places are stored tile by tile, under each tile's name. A map with scheduled re-fits is
    laid out by them and refuses this, as it refuses a manual 2D layout; so does any map while a re-fit of it is queued
    or running.

    That is so on a map that is not flat, of a dataset whose `map_dims` is `2d` or `both`. On a `3d` dataset the map is
    written as a flat one: each point's 2D place is a view of its 3D place, a sample that is not on the map is put on
    it, and both layout ids are new. The view is `flat_projection` (the body `{"places": [...], "flat_projection":
    [nine numbers]}`), or without one the map's own, or computed from the places sent. A map that is flat already stays
    so whatever the setting, without new points unless it is `3d`. `map_dims` is as for /coordinates.

    It is a new 3D layout (a new `layout3_id`) when a point that had a 3D place moved, or when no point of the map
    had one: places for points that had none, on a map where others have theirs, are not. A layout uploaded in
    several requests may count several times, as a 2D one."""
    projection = None
    if isinstance(coordinates, FlatPlaces):
        from fridge.flat_view import check_flat_projection  # here: importing fridge loads the whole SDK

        try:
            projection = check_flat_projection(coordinates.flat_projection)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error))
        coordinates = coordinates.places
    if _is_patch_scale_field(field_name):
        raise HTTPException(
            status_code=400,
            detail=f"A patch scale's 3D places are stored tile by tile: name a tile of it, as {field_name}_r0c0",
        )
    if not coordinates:
        await _map_dims_outside_a_write(id, map_dims)
        after = await _layouts_after(db, id, field_name)
        return {"message": "No coordinates provided", "updated": 0, "not_on_map": 0, **after}

    async with coordinate_write(id, [field_name]) as conn:
        await require_free_space(
            conn,
            len(coordinates) * COORDINATE_ROW_BYTES,
            f"updating {len(coordinates)} 3D coordinates",
        )
        saved = await _save_places_3d(
            conn,
            id,
            field_name,
            [c.sample_id for c in coordinates],
            [c.x3 for c in coordinates],
            [c.y3 for c in coordinates],
            [c.z3 for c in coordinates],
            map_dims=map_dims,
            projection=projection,
        )
        after = await _layouts_after(conn, id, field_name)

    not_on_map = saved['given'] - saved['on_map']
    return {
        "message": f"Updated {saved['written']} 3D coordinates"
        + (f"; {not_on_map} samples are not on the map" if not_on_map else ""),
        "updated": saved['written'],
        "not_on_map": not_on_map,
        **after,
    }


# How long an upload waits for a lock (the rank fence, a row) before a retryable 409.
WRITE_LOCK_SECONDS = 2


async def lock_refusal(dataset_id: int, connection=None) -> HTTPException:
    """Dataset-wide contention keeps any swap/rank deadline, even for a sibling map's writer.
    Looks on ``connection`` (outside any transaction) when given, else on a pooled one."""
    if connection is not None:
        holder = await map_swap_holder(connection, dataset_id)
    else:
        async with db.pool.acquire(timeout=5) as pooled:
            holder = await map_swap_holder(pooled, dataset_id)
    if holder is not None:
        refusal = map_swap_refusal(*holder)
        return CodedHTTPException(
            status_code=409,
            detail=refusal.detail,
            code=f'map_{holder[1]}_busy',
            headers=refusal.headers,
        )
    return CodedHTTPException(
        status_code=409,
        code='dataset_busy',
        detail='The dataset is busy (a re-rank or another write holds what this write needs); retry shortly',
        headers={'Retry-After': '5'},
    )


def map_state_summary(row) -> Optional[Dict[str, Any]]:
    """What a scatter response says about the map: the current model and when it was re-fitted."""
    if row is None or row['model_id'] is None:
        return None
    return {"model_id": str(row['model_id']), "refitted_at": row['refitted_at'].isoformat()}


@router.get("/map-state")
async def get_map_state(id: int, field_name: str, user: dict = Depends(require_role("power_user"))):
    """The field's map: its points (`current_points`; 0 when the field has no map yet, so nothing is placed
    on it until a first fit), its current version (`model_id`, from the last scheduled re-fit or Run now;
    none for a map never re-fitted), when it was re-fitted, and whether a re-fit is in progress. A model
    file (`artifact_*`) is named only for a map re-fitted before re-fits stopped keeping one. Viewers get
    `map_state` with the scatter."""
    row = await db.fetchrow(
        """SELECT m.*, (j.state IN ('queued','running')) IS TRUE AS active,
                  (SELECT total_points FROM embedding_viz_meta v
                   WHERE v.dataset_id = m.dataset_id AND v.field_name = m.field_name) AS current_points
           FROM embedding_map_state m LEFT JOIN jobs j ON j.id = m.active_job_id
           WHERE m.dataset_id = $1 AND m.field_name = $2""",
        id,
        field_name,
    )
    if row is None:
        points = await db.fetchval(
            'SELECT total_points FROM embedding_viz_meta WHERE dataset_id = $1 AND field_name = $2',
            id,
            field_name,
        )
        return {
            "field_name": field_name,
            "managed": False,
            "active": False,
            "model_id": None,
            "refitted_at": None,
            "current_points": points or 0,
        }
    location = row['artifact_location']
    return {
        "field_name": field_name,
        "managed": row['model_id'] is not None,
        "active": row['active'],
        "active_job_id": str(row['active_job_id']) if row['active'] else None,
        "model_id": str(row['model_id']) if row['model_id'] else None,
        "refitted_at": row['refitted_at'].isoformat() if row['refitted_at'] else None,
        "artifact_location": location,
        # Where this server keeps it; a process on the same machine can load it from there.
        "artifact_path": str(LocalArtifactStore().path(location)) if location else None,
        "artifact_checksum": row['artifact_checksum'],
        "artifact_bytes": row['artifact_bytes'],
        "dimension": row['dimension'],
        "fit_size": row['fit_size'],
        "points_at_refit": row['points_at_refit'],
        "current_points": row['current_points'] or 0,
    }


@router.post("/recompute-viz-rank")
async def recompute_viz_rank(
    id: int,
    field_name: str,
    full: bool = True,
    user: dict = Depends(require_level("edit")),
):
    """Recompute the even-coverage scatter sample-priority (viz_cell_rank +
    embedding_viz_meta) for a field. The SDK calls this after a UMAP reduce
    (full=True → re-rank all points). full=False is a compatibility no-op:
    coordinate triggers already maintain ranks in ranked fields.

    Delegates to the recompute_viz_rank() SQL function (the same one map re-fits call), so the logic lives
    in exactly one place.
    """
    async with db.pool.acquire() as conn:
        if full:
            # A full rebuild deletes and re-inserts every rank row of the field.
            # Refuse (507) rather than fill the volume mid-write.
            await require_free_space(
                conn,
                await estimate_viz_rank_bytes(conn, id, field_name),
                f"a full viz-rank rebuild of {field_name} on dataset {id}",
            )
        ranked = await conn.fetchval(
            "SELECT recompute_viz_rank($1, $2, $3)",
            id,
            field_name,
            full,
            timeout=1800,
        )
    return {"ranked": ranked or 0, "field_name": field_name, "full": full}


@router.post("/layout-complete")
async def layout_complete(id: int, req: LayoutCompleteRequest, user: dict = Depends(require_level("edit"))):
    """A fit's last call, after all its uploads: `map_dims` is the setting it started with (409 where the dataset has
    another now) and the ids are those its uploads were answered with, one for each layout it stored. First, in a
    transaction of its own, what the fit leaves behind is removed (_drop_unfitted_places): under `2d` the 3D layout,
    under `3d` the rows of the flat map that are not this fit's. Then, where the fit stored 2D places (`layout_id`),
    the map is ranked. `reason` says why nothing was removed (another layout was stored since, or the removal was
    refused, as for want of free space: the map is ranked all the same) or why the rank failed (`ranked` false: what
    was removed stays removed); else it is null."""
    try:
        dropped, removed, reason = await _drop_unfitted_places(
            id,
            req.field_name,
            req.map_dims,
            req.layout_id,
            req.layout3_id,
        )
    except LayoutsRefusal:
        raise  # the setting changed: nothing of this call is done
    except HTTPException as refusal:
        # The fit's places are stored: the map is ranked all the same, and the answer says what stayed, as the
        # server's own fit does.
        logger.warning('Nothing removed after the fit of dataset %s, %s: %s', id, req.field_name, refusal.detail)
        dropped, removed, reason = False, 0, f'Nothing was removed: {refusal.detail}'
    ranked = None
    if req.layout_id is not None and not _is_patch_scale_field(req.field_name):
        error = await _rank_map(id, req.field_name)
        ranked = error is None
        if error is not None:
            failed = (
                f"Ranking failed ({error}); rank it again without fitting: POST "
                f"/api/datasets/{id}/embeddings/recompute-viz-rank?field_name={req.field_name}&full=true"
            )
            reason = f'{reason}. {failed}' if reason else failed
    return {'dropped': dropped, 'reason': reason, 'removed': removed, 'ranked': ranked}


@router.put("/placement-hold")
async def hold_placement(id: int, field_name: str, user: dict = Depends(require_level("edit"))):
    """Hold placement of new samples on this map while a full layout of it is written over time (the SDK's
    `compute_visualization` takes it before fetching the vectors): samples that arrive meanwhile stay queued and
    are placed on the new layout once it is released, instead of from the old one. It lasts
    `map_placement.PLACEMENT_HOLD_SECONDS`; call again within `renew_seconds` to keep it. A field without a map
    has nothing placed on it, so nothing to hold (`held_until` null)."""
    until = await map_placement.hold(db, id, field_name)
    return {
        "field_name": field_name,
        "held_until": until.isoformat() if until else None,
        "hold_seconds": map_placement.PLACEMENT_HOLD_SECONDS,
        "renew_seconds": map_placement.HOLD_RENEW_SECONDS,
    }


@router.delete("/placement-hold")
async def release_placement(id: int, field_name: str, user: dict = Depends(require_level("edit"))):
    """Release a hold on this map's placement: its waiting samples are placed after
    `map_placement.RELEASE_GRACE_SECONDS` at the latest, unless another fit of the map renews the hold meanwhile (one
    fit's end never ends another's hold). `held_until` is null here as it always was: the caller's hold is over."""
    await map_placement.release(db, id, field_name)
    return {"field_name": field_name, "held_until": None}
