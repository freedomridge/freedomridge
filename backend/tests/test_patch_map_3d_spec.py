"""A patch map's 3D layout, the server's rules: the contract's spec tests.

A patch scale ('clip_patch_2x2') has no rows of its own: its map is one point per sample and tile
('clip_patch_2x2_r0c0', ...), and its two layout ids are on the scale's one row of embedding_layouts."""

import inspect
import json
import os
from unittest.mock import AsyncMock

import asyncpg
import numpy as np
import pytest
from fastapi import HTTPException

from backend import bulk_jobs, map_placement, stale_lassos
from backend.api_errors import CodedHTTPException
from backend.routers import datasets, embeddings
from backend.tests import test_field_registry_postgres
from backend.tests.map_answers import json_answer
from backend.tests.test_bulk_jobs import finish
from backend.tests.test_job_runner import make_worker
from backend.tests.test_layout_coordinates import USER, seed, upload
from backend.tests.test_region_3d import FRONT, RIGHT_THIRD, WHOLE, found, region

registry_database = test_field_registry_postgres.registry_database
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Disposable PostgreSQL required')

SCALE = 'clip_patch_2x2'
TILES = [f'{SCALE}_r{r}c{c}' for r in range(2) for c in range(2)]
T0, T1, T2, T3 = TILES
# Two scales that a LIKE pattern with its underscores unescaped confuses: '<ONE>_%' matches SIXTEEN's tiles.
ONE, SIXTEEN = 'clip_patch_1x1', 'clip_patch_1x16'
TOP_THIRD = [[-1, 0.25], [1, 0.25], [1, 1], [-1, 1]]
CUTS_BOTH = ((FRONT, RIGHT_THIRD), (FRONT, TOP_THIRD))  # inside both: x > 0.25 and y > 0.25
IN, OUT = (0.5, 0.5, 0.0), (-0.5, -0.5, 0.0)
RIGHT_ONLY, TOP_ONLY = (0.5, -0.5, 0.0), (-0.5, 0.5, 0.0)
# upload() puts sample i at x = i, y = i / 3: this holds samples 1 to 4.
POLYGON = [[0.5, -1], [4.5, -1], [4.5, 3], [0.5, 3]]


@pytest.fixture(autouse=True)
def free_space(monkeypatch):
    monkeypatch.setattr(embeddings, 'require_free_space', AsyncMock())


async def patch_map(db, n=8, tiles=TILES):
    """n samples with a vector in every tile, all of them on the 2D map."""
    for tile in tiles:
        await seed(db, n, field=tile)
        await upload(range(1, n + 1), field=tile)


async def upload3(tile, places):
    """The 3D upload to one tile: {sample id: (x3, y3, z3)}."""
    given = [embeddings.Coordinate3Update(sample_id=i, x3=x, y3=y, z3=z) for i, (x, y, z) in places.items()]
    return await embeddings.upload_coordinates3(1, tile, given, USER)


async def place_by_sql(db, places, scale=SCALE):
    """3D places written as the upload stores them, so that a test of READING them does not depend on the upload:
    {(sample id, tile): (x3, y3, z3)}. The scale gets a new 3D layout id, which is returned."""
    for (sample_id, tile), (x, y, z) in places.items():
        await db.execute(
            'UPDATE embedding_coordinates SET x3 = $3, y3 = $4, z3 = $5 WHERE sample_id = $1 AND field_name = $2',
            sample_id,
            tile,
            x,
            y,
            z,
        )
    return await db.fetchval('SELECT bump_map_layout3(1, $1)::text', scale)


async def ids(db, scale=SCALE):
    """(layout_id, layout3_id) of a map."""
    row = await db.fetchrow(
        'SELECT layout_id::text, layout3_id::text FROM embedding_layouts WHERE dataset_id = 1 AND field_name = $1',
        scale,
    )
    return (None, None) if row is None else tuple(row)


async def stored(db, tile):
    rows = await db.fetch(
        'SELECT sample_id, x3, y3, z3 FROM embedding_coordinates WHERE field_name = $1 AND x3 IS NOT NULL',
        tile,
    )
    return {row['sample_id']: tuple(row)[1:] for row in rows}


async def counts(db):
    return await db.fetchval(
        "SELECT (SELECT count(*) FROM samples WHERE dataset_id = 1) || '/' || (SELECT count(*) FROM embeddings)",
    )


def in_region(*cuts, field=SCALE, **more):
    return region(*cuts, field=field, **more)


def not_(node):
    return {'logic': 'NOT', 'filters': [node]}


def cuts_of(*cuts):
    return [{'matrix': m, 'polygon': p} for m, p in cuts]


async def answer_of(**request):
    return json_answer(await embeddings.get_embeddings_post(1, embeddings.EmbeddingsRequest(**request)))


def by_point(answer):
    return {(p['sample_id'], p['field_name']): p for p in answer['points']}


# --- Storing 3D places ---


def test_an_upload_to_a_tile_places_that_tiles_points_on_the_map(registry_database):
    """Rule 1. An upload to a tile stores its on-map points' places and counts the others; 2D is left as it was. An
    upload of no places to a tile (rule 23's question) is answered, not refused."""

    async def scenario(db):
        await seed(db, field=T0)
        await upload(range(1, 7), field=T0)  # 7 and 8 have a vector and no 2D row
        await patch_map(db, tiles=[T1])
        flat_before = await db.fetch('SELECT sample_id, field_name, x, y FROM embedding_coordinates ORDER BY 1, 2')
        layout_id, _ = await ids(db)

        assert (await embeddings.upload_coordinates3(1, T0, [], USER))['updated'] == 0
        result = await upload3(T0, {i: (i, 2 * i, -i) for i in range(1, 9)})
        assert (result['updated'], result['not_on_map']) == (6, 2)
        assert await stored(db, T0) == {i: (float(i), 2.0 * i, float(-i)) for i in range(1, 7)}
        assert await stored(db, T1) == {}
        assert (
            await db.fetch('SELECT sample_id, field_name, x, y FROM embedding_coordinates ORDER BY 1, 2') == flat_before
        )  # no row for 7 or 8, and no 2D place moved
        assert (await ids(db))[0] == layout_id

    registry_database(scenario)


def test_an_upload_to_a_bare_scale_name_is_told_to_name_a_tile(registry_database):
    """Rule 2."""

    async def scenario(db):
        await patch_map(db)
        with pytest.raises(HTTPException) as refused:
            await upload3(SCALE, {1: (1, 1, 1)})
        assert refused.value.status_code == 400 and 'tile' in refused.value.detail.lower(), refused.value.detail
        assert await db.fetchval('SELECT count(x3) FROM embedding_coordinates') == 0

    registry_database(scenario)


def test_the_scales_3d_layout_id_changes_when_a_point_moves_or_when_no_tile_had_a_place(registry_database):
    """Rules 3 and 18 (third state). The id is the scale's, over all its tiles."""

    async def scenario(db):
        await patch_map(db)
        places = {i: (i, i, i) for i in range(1, 9)}
        await upload3(T0, places)
        flat, first = await ids(db)
        assert first is not None
        # The rest of the first layout, tile by tile: places for points that had none, on a scale that has some.
        for tile in (T1, T2):
            await upload3(tile, places)
            assert await ids(db) == (flat, first), tile
        # The same places again: nothing moved.
        await upload3(T2, places)
        assert await ids(db) == (flat, first)
        # A point of one tile moved.
        await upload3(T1, {3: (30, 30, 30)})
        same_flat, second = await ids(db)
        assert same_flat == flat and second not in (None, first)
        # No tile has a row in embedding_layouts.
        assert [r['field_name'] for r in await db.fetch('SELECT field_name FROM embedding_layouts')] == [SCALE]

        # Every vector of every tile replaced: the places are gone and the scale keeps its id...
        await db.execute('DELETE FROM embedding_coordinates')
        for tile in TILES:
            await upload(range(1, 9), field=tile)
        assert (await ids(db))[1] == second
        # ...and the next 3D layout is a new one, though it moves no point. Once.
        await upload3(T3, places)
        third = (await ids(db))[1]
        assert third not in (None, second)
        await upload3(T0, places)
        assert (await ids(db))[1] == third

    registry_database(scenario)


def test_a_tiles_3d_upload_is_refused_on_a_map_with_scheduled_refits(registry_database):
    """Rule 4. Refused as a whole-image map's is."""

    async def scenario(db):
        await patch_map(db)
        await db.execute(
            'INSERT INTO embedding_map_state (dataset_id, field_name, model_id) VALUES (1, $1, gen_random_uuid())',
            T0,
        )
        with pytest.raises(HTTPException) as managed:
            await upload3(T0, {1: (1, 1, 1)})
        assert managed.value.status_code == 409 and getattr(managed.value, 'code', None) == 'map_managed'
        assert await db.fetchval('SELECT count(x3) FROM embedding_coordinates') == 0

    registry_database(scenario)


def test_the_3d_upload_needs_the_edit_level():
    """Rule 4. The level is the route's own (test_access_enforcement_spec.py calls the route as each level)."""
    dependency = inspect.signature(embeddings.upload_coordinates3).parameters['user'].default.dependency
    assert dependency.__fridge_level__ == 'edit'


# --- The map's answer ---


def test_the_patch_maps_answer_gives_3d_places_when_asked_and_names_the_3d_layout(registry_database):
    """Rules 5 and 6."""
    plain_keys = {'sample_id', 'x', 'y', 'field_name', 'patch_position'}

    async def scenario(db):
        await patch_map(db)
        for include_3d in (False, True):
            told = await answer_of(field=SCALE, sample_pct=100, include_3d=include_3d)
            assert told['layout3_id'] is None and len(told['points']) == 32
            assert all((p.get('x3'), p.get('y3'), p.get('z3')) == (None, None, None) for p in told['points'])

        places = {(i, tile): (float(i), float(k), -1.0) for i in range(1, 6) for k, tile in enumerate(TILES[:3])}
        layout3 = await place_by_sql(db, places)
        for filters, samples in ((None, range(1, 9)), ({'field': 'id', 'operator': '>', 'value': 3}, range(4, 9))):
            told = await answer_of(field=SCALE, sample_pct=100, filters=filters)
            assert told['layout3_id'] == layout3
            assert all(set(p) == plain_keys for p in told['points'])

            told = await answer_of(field=SCALE, sample_pct=100, include_3d=True, filters=filters)
            assert told['layout3_id'] == layout3
            assert all(set(p) == plain_keys | {'x3', 'y3', 'z3'} for p in told['points'])
            assert {key: (p['x3'], p['y3'], p['z3']) for key, p in by_point(told).items()} == {
                (i, tile): places.get((i, tile), (None, None, None)) for i in samples for tile in TILES
            }

    registry_database(scenario)


async def large_map(db, first, last):
    """Samples `first` to `last`, each with a point in all four tiles, spread evenly over the map: written in bulk."""
    async with test_field_registry_postgres.bulk_setup(db) as connection:
        await connection.execute(
            "INSERT INTO samples(id,dataset_id,filepath,media_type) "
            "SELECT i,1,'image-' || i,'image' FROM generate_series($1::int,$2::int) i",
            first,
            last,
        )
        await connection.execute(
            "INSERT INTO embeddings(dataset_id,sample_id,field_name,vector) "
            "SELECT 1,i,t,'[1,2,3]'::vector FROM generate_series($1::int,$2::int) i, unnest($3::text[]) t",
            first,
            last,
            TILES,
        )
        await connection.execute(
            "INSERT INTO embedding_coordinates(sample_id,field_name,x,y,dataset_id) "
            "SELECT i, t, abs(hashtext(i || t || 'x') % 100000) / 1000.0, "
            "abs(hashtext(i || t || 'y') % 100000) / 1000.0, 1 "
            "FROM generate_series($1::int,$2::int) i, unnest($3::text[]) t",
            first,
            last,
            TILES,
        )
        await connection.execute('ANALYZE samples')
        await connection.execute('ANALYZE embedding_coordinates')


async def shown(**request):
    answer = await answer_of(field=SCALE, **request)
    return {(p['sample_id'], p['field_name']) for p in answer['points']}


def test_a_sampled_patch_map_shows_the_same_points_each_time(registry_database):
    """Rules 7 and 31. 104,000 points in a 200 x 200 grid: at 5% and 30% there are more occupied cells than points."""

    async def scenario(db):
        await large_map(db, 1, 26_000)
        everything = {'field': 'id', 'operator': '>', 'value': 0}
        for pct, filters in ((5, None), (30, None), (5, everything)):
            asked = {'sample_pct': pct, 'filters': filters}
            first = await shown(**asked)
            assert 0 < len(first) <= 104_000 * pct // 100
            for more in ({}, {'include_fields': ['filepath']}, {'include_fields': ['tags']}, {'include_3d': True}):
                other = await shown(**asked, **more)
                same = other == first
                assert same, f'{pct}% {filters} {more}: {len(first - other)} of {len(first)} points changed'
        # The compact form holds the same sample.
        request = embeddings.EmbeddingsRequest(field=SCALE, sample_pct=5)
        response = await embeddings.get_embeddings_post(1, request, format='bin', tile_column=True)
        header, columns = compact(response)
        sent = {(int(i), header['tiles'][t]) for i, t in zip(columns['sample_id'], columns['tile'])}
        same = sent == await shown(sample_pct=5)
        assert same, 'the compact form holds other points than the JSON answer'

    registry_database(scenario)


def test_the_share_applies_past_100_000_points_of_tiles(registry_database):
    """Rule 8. `total` counts tiles' points; all of them at 100, at 0, or when there are 100,000 or fewer."""

    async def scenario(db):
        await large_map(db, 1, 25_000)  # exactly 100,000 points
        answer = await answer_of(field=SCALE, sample_pct=5)
        assert (answer['total'], len(answer['points']), answer['sampled']) == (100_000, 100_000, False)
        await large_map(db, 25_001, 26_000)
        answer = await answer_of(field=SCALE, sample_pct=5)
        assert answer['total'] == 104_000 and 0 < len(answer['points']) <= 5_200 and answer['sampled']
        for pct in (100, 0):
            answer = await answer_of(field=SCALE, sample_pct=pct)
            assert (answer['total'], len(answer['points']), answer['sampled']) == (104_000, 104_000, False)

    registry_database(scenario)


def test_looked_up_tiles_carry_their_3d_places_when_asked(registry_database):
    """Rule 9."""

    async def scenario(db):
        await patch_map(db)
        await place_by_sql(db, {(2, T1): (1.0, 2.0, 3.0)})
        patches = [{'sample_id': 2, 'field_name': T1}, {'sample_id': 3, 'field_name': T0}]
        plain = await embeddings.lookup_patch_coordinates(1, embeddings.PatchLookupRequest(patches=patches))
        assert all(set(p) == {'sample_id', 'x', 'y', 'field_name', 'patch_position'} for p in plain['points'])
        told = await embeddings.lookup_patch_coordinates(
            1,
            embeddings.PatchLookupRequest(patches=patches, include_3d=True),
        )
        assert {key: (p['x3'], p['y3'], p['z3']) for key, p in by_point(told).items()} == {
            (2, T1): (1.0, 2.0, 3.0),
            (3, T0): (None, None, None),
        }

    registry_database(scenario)


# --- The region filter and the tiles inside a region ---


async def regions_map(db):
    """Seven samples in four tiles, for the cuts of CUTS_BOTH:
    1 and 2 have one tile inside both (the first, the last), 5 has two; 3 is all outside; 6 has one tile inside the
    one cut and another inside the other; 7 has one place, outside; 4 has no place at all."""
    await patch_map(db, n=7)
    places = {(i, tile): OUT for i in (1, 2, 3, 5, 6) for tile in TILES}
    places.update({(1, T0): IN, (2, T3): IN, (5, T1): IN, (5, T2): IN})
    places.update({(6, T0): RIGHT_ONLY, (6, T1): TOP_ONLY, (7, T2): OUT})
    return await place_by_sql(db, places)


def test_a_region_on_a_scale_selects_an_image_by_any_one_tile_inside_all_cuts(registry_database):
    """Rules 10 and 11."""

    async def scenario(db):
        await regions_map(db)
        inside = in_region(*CUTS_BOTH)
        assert await found(db, inside) == {1, 2, 5}
        assert await found(db, in_region((FRONT, RIGHT_THIRD))) == {1, 2, 5, 6}
        # NOT: a place in the scale, and no tile inside. 4, with no place, is in neither.
        assert await found(db, not_(inside)) == {3, 6, 7}

    registry_database(scenario)


def test_a_region_names_a_scale_and_bad_shapes_are_refused(registry_database):
    """Rules 12 and 13. No cut at all takes nothing, as on a whole-image map."""

    async def scenario(db):
        await regions_map(db)
        with pytest.raises(HTTPException) as tile:
            await found(db, in_region((FRONT, WHOLE), field=T0))
        assert tile.value.status_code == 400
        for cut in ((FRONT, WHOLE[:2]), (FRONT, [[0, 0], [1, 1], [0, 0]]), (FRONT[:15], WHOLE)):
            for bad in (cut, (FRONT[:15] + [float('inf')], WHOLE)):
                with pytest.raises(HTTPException) as refused:
                    await found(db, in_region(bad))
                assert refused.value.status_code == 400 and 'list of cuts' in refused.value.detail, refused.value.detail
        assert await found(db, {**in_region(), 'value': []}) == set()

    registry_database(scenario)


async def select(**request):
    return await embeddings.select_region(1, embeddings.RegionSelectRequest(**request))


def patches_of(answer):
    return sorted((p['sample_id'], p['field_name']) for p in answer['patches'])


def test_select_region_with_cuts_answers_the_tiles_inside_all_of_them(registry_database):
    """Rule 14 (with 14b's whole-image field and layout-less map)."""

    async def scenario(db):
        await regions_map(db)
        answer = await select(field=SCALE, cuts=cuts_of(*CUTS_BOTH))
        assert patches_of(answer) == [(1, T0), (2, T3), (5, T1), (5, T2)] and answer['total'] == 3
        answer = await select(
            field=SCALE,
            cuts=cuts_of(*CUTS_BOTH),
            filters={'field': 'id', 'operator': '>', 'value': 1},
        )
        assert patches_of(answer) == [(2, T3), (5, T1), (5, T2)] and answer['total'] == 2
        # A 2D polygon is answered as before.
        answer = await select(field=SCALE, polygon=[[0.5, -1], [1.5, -1], [1.5, 1], [0.5, 1]])
        assert patches_of(answer) == [(1, tile) for tile in TILES] and answer['total'] == 1

        # A whole-image map: its samples inside all cuts, and no patches.
        await patch_map(db, n=7, tiles=['clip'])
        await place_by_sql(db, {(1, 'clip'): IN, (2, 'clip'): RIGHT_ONLY, (3, 'clip'): IN}, scale='clip')
        answer = await select(field='clip', cuts=cuts_of(*CUTS_BOTH))
        assert answer['total'] == 2 and 'patches' not in answer
        # Maps with no 3D layout.
        await patch_map(db, n=7, tiles=['dino', 'dino_patch_2x2_r0c0'])
        for field in ('dino', 'dino_patch_2x2'):
            assert (await select(field=field, cuts=cuts_of((FRONT, WHOLE))))['total'] == 0, field

    registry_database(scenario)


def test_select_region_takes_every_point_of_a_large_map(registry_database):
    """Rule 14. Every point of the map, not the sample the panel draws."""

    async def scenario(db):
        await large_map(db, 1, 26_000)
        async with test_field_registry_postgres.bulk_setup(db) as connection:
            await connection.execute('UPDATE embedding_coordinates SET x3 = x / 200, y3 = y / 200, z3 = 0')
        await db.fetchval('SELECT bump_map_layout3(1, $1)', SCALE)
        answer = await select(field=SCALE, cuts=cuts_of((FRONT, WHOLE)))
        assert (len(answer['patches']), answer['total']) == (104_000, 26_000)

    registry_database(scenario)


def test_select_region_and_the_region_filter_agree_edges_included(registry_database):
    """Rule 14a. Each outline has lattice points strictly inside it and others on its edge or corner (and, with
    `deep`, on the near and far planes): the two agree about every one of them, whichever side an edge falls on."""
    levels = (-0.5, 0.0, 0.5)
    lattice = [(x, y, z) for x in levels for y in levels for z in levels]
    edged = [[-0.25, -0.75], [0.5, -0.75], [0.5, 0], [-0.25, 0]]  # x = 0.5 and y = 0 run through lattice points
    triangle = [[-0.75, -0.75], [0.75, 0.75], [-0.75, 0.75]]  # its long side runs through lattice points
    lower = [[-0.75, -0.75], [0.75, -0.75], [0.75, 0.25], [-0.75, 0.25]]
    deep = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 2, 0, 0, 0, 0, 1]  # z = +-0.5 lies on the planes

    async def scenario(db):
        await patch_map(db, n=len(lattice))
        await place_by_sql(db, {(i + 1, TILES[i % 4]): place for i, place in enumerate(lattice)})
        some = {'field': 'id', 'operator': '>', 'value': 9}
        for cuts in (((FRONT, edged),), ((FRONT, triangle),), ((deep, edged),), ((FRONT, edged), (deep, lower))):
            for filters in (None, some):
                answer = await select(field=SCALE, cuts=cuts_of(*cuts), filters=filters)
                node = in_region(*cuts)
                wanted = await found(db, {'logic': 'AND', 'filters': [node, filters]} if filters else node)
                assert wanted, cuts
                assert {p['sample_id'] for p in answer['patches']} == wanted, cuts
                assert answer['total'] == len(wanted)

    registry_database(scenario)


def test_select_region_refuses_both_neither_and_bad_cuts(registry_database):
    """Rule 14b."""
    triangle = [[0, 0], [9, 0], [9, 9]]

    async def scenario(db):
        await regions_map(db)
        refused = [
            {'cuts': cuts_of((FRONT, WHOLE)), 'polygon': triangle},
            {},
            {'cuts': cuts_of((FRONT[:15], WHOLE))},
            {'cuts': cuts_of((FRONT, WHOLE[:2]))},
            {'cuts': [WHOLE]},
        ]
        for request in refused:
            with pytest.raises(HTTPException) as error:
                await select(field=SCALE, **request)
            assert error.value.status_code == 400, request

    registry_database(scenario)


# --- Stale regions and deletes ---


def lasso(**recorded):
    return {'field': SCALE, 'operator': 'embedding_polygon', 'value': POLYGON, **recorded}


def test_a_region_on_a_scale_is_stale_once_a_tile_moves_in_3d(registry_database):
    """Rule 15."""

    async def scenario(db):
        await patch_map(db)
        await upload([1], shift=1, field=T0)  # a 2D layout with an id that a lasso can record
        now = await place_by_sql(db, {(i, tile): (0, 0, 0) for i in range(1, 9) for tile in TILES})
        flat = (await ids(db))[0]
        drawn = in_region((FRONT, WHOLE), layout3_id=now)
        assert await stale_lassos.stale_maps(db, 1, not_(drawn)) == []
        # A new 2D layout: the lasso is stale, the region is not.
        await upload([1], shift=5, field=T2)
        assert await stale_lassos.stale_maps(db, 1, drawn) == []
        assert await stale_lassos.stale_maps(db, 1, lasso(layout_id=flat)) == [SCALE]
        flat = (await ids(db))[0]
        # The last tile moves in 3D: the region is stale, the lasso is not.
        await upload3(T3, {1: (9, 9, 9)})
        assert await stale_lassos.stale_maps(db, 1, not_(drawn)) == [SCALE]
        assert await stale_lassos.stale_maps(db, 1, lasso(layout_id=flat)) == []

    registry_database(scenario)


def test_a_bulk_delete_by_a_stale_region_on_a_scale_is_refused_and_a_tag_goes_ahead(registry_database):
    """Rule 16."""

    async def scenario(db):
        await patch_map(db)
        await place_by_sql(db, {(i, T0): (0, 0, 0) for i in range(1, 5)})
        stale = in_region((FRONT, WHOLE), layout3_id='an-earlier-layout')
        before = await counts(db)
        for submit in (
            lambda: datasets.bulk_delete_samples(1, datasets.BulkTargetRequest(filters=stale), USER),
            lambda: datasets.bulk_delete_embeddings(1, T1, datasets.BulkTargetRequest(filters=stale), USER),
        ):
            with pytest.raises(CodedHTTPException) as refused:
                await submit()
            assert refused.value.status_code == 409 and refused.value.code == 'stale_lasso'
            assert f'earlier layout of the {SCALE} map' in refused.value.detail
        assert await counts(db) == before

        tagged = await datasets.bulk_tag_samples(1, datasets.BulkTagRequest(filters=stale, add_tags=['near']), USER)
        assert json.loads(tagged.body)['stale_lassos'] == [SCALE]
        result = (await finish(db))['result']
        assert result['updated_count'] == 4 and result['stale_lassos'] == [SCALE]
        edited = await datasets.bulk_set_metadata(
            1,
            datasets.BulkSetRequest(filters=stale, metadata={'near': True}),
            USER,
        )
        assert json.loads(edited.body)['stale_lassos'] == [SCALE]

    registry_database(scenario)


def test_a_delete_stops_when_a_tile_moves_in_3d_before_its_unit_runs(registry_database):
    """Rule 17."""

    async def scenario(db):
        await patch_map(db)
        now = await place_by_sql(db, {(i, tile): (0, 0, 0) for i in range(1, 9) for tile in TILES})
        submitted = await datasets.bulk_delete_samples(
            1,
            datasets.BulkTargetRequest(filters=in_region((FRONT, WHOLE), layout3_id=now)),
            USER,
        )
        job_id = json.loads(submitted.body)['job_id']
        before = await counts(db)
        await upload3(T2, {8: (0.1, 0.1, 0.1)})
        worker = await make_worker(
            db,
            {bulk_jobs.KIND: bulk_jobs.handler(db.pool)},
            policies={bulk_jobs.KIND: bulk_jobs.POLICY},
        )
        for _ in range(20):
            job = await db.fetchrow('SELECT state, error FROM jobs WHERE id = $1::uuid', job_id)
            if job['state'] in ('succeeded', 'failed', 'cancelled'):
                break
            await worker.run_once()
        assert job['state'] == 'failed'
        assert 'laid out again after this delete was submitted' in job['error']['message']
        assert await counts(db) == before

    registry_database(scenario)


def test_a_region_on_a_scale_with_no_3d_layout_is_named_apart(registry_database, monkeypatch):
    """Rule 18."""
    monkeypatch.setattr(datasets, 'get_optional_user', AsyncMock(return_value=None))
    monkeypatch.setattr(datasets, 'check_dataset_access', AsyncMock())

    async def scenario(db):
        await patch_map(db)
        assert (await datasets.get_dataset(1, request=None))['map_layouts3'] == {}  # type: ignore[arg-type]
        drawn = in_region((FRONT, WHOLE), layout3_id='11111111-2222-3333-4444-555555555555')
        assert await stale_lassos.maps_without_3d_layout(db, 1, not_(drawn)) == [SCALE]
        answer = await datasets.list_samples_post(1, datasets.SamplesRequest(limit=10, filters=drawn))
        assert answer['maps_without_3d_layout'] == [SCALE] and answer['total'] == 0 and 'stale_lassos' not in answer
        before = await counts(db)
        with pytest.raises(CodedHTTPException) as refused:
            await datasets.bulk_delete_samples(1, datasets.BulkTargetRequest(filters=drawn), USER)
        assert refused.value.status_code == 409 and refused.value.code == 'stale_lasso'
        assert f'the {SCALE} map has no 3D layout here' in refused.value.detail
        assert 'earlier layout' not in refused.value.detail
        assert await counts(db) == before
        tagged = await datasets.bulk_tag_samples(1, datasets.BulkTagRequest(filters=drawn, add_tags=['near']), USER)
        assert json.loads(tagged.body)['maps_without_3d_layout'] == [SCALE]
        assert (await finish(db))['result']['updated_count'] == 0

        layout3 = await place_by_sql(db, {(1, T3): (0, 0, 0)})
        answered = await datasets.get_dataset(1, request=None)  # type: ignore[arg-type]
        assert answered['map_layouts3'] == {SCALE: layout3}

    registry_database(scenario)


async def delete_field(db, field):
    """A delete of the whole field, run to its end."""
    await datasets.bulk_delete_embeddings(1, field, datasets.BulkTargetRequest(filters={}), USER)
    await finish(db)


def test_deleting_a_whole_tile_renews_or_ends_the_scales_3d_layout(registry_database):
    """Rule 19."""

    async def scenario(db):
        await patch_map(db)
        first = await place_by_sql(db, {(i, tile): (i, i, i) for i in range(1, 9) for tile in (T0, T1)})
        await delete_field(db, T0)
        second = (await ids(db))[1]
        assert second not in (None, first), 'another tile has places: a new 3D layout'
        assert await stale_lassos.stale_maps(db, 1, in_region((FRONT, WHOLE), layout3_id=first)) == [SCALE]
        await delete_field(db, T1)  # the last tile with places; two tiles without them are left
        assert (await ids(db))[1] is None
        assert await stale_lassos.maps_without_3d_layout(db, 1, in_region((FRONT, WHOLE))) == [SCALE]

    registry_database(scenario)


def test_deleting_a_tile_of_a_scale_never_laid_out_in_3d_gives_it_no_3d_id(registry_database):
    """Rule 19, last sentence."""

    async def scenario(db):
        await patch_map(db)
        await delete_field(db, T0)
        assert (await ids(db))[1] is None

    registry_database(scenario)


# --- What stays refused ---


def test_the_servers_own_3d_fit_points_to_the_sdk(registry_database):
    """Rule 20."""

    async def scenario(db):
        await patch_map(db)
        for field in (SCALE, T0):
            with pytest.raises(HTTPException) as refused:
                await embeddings.reduce_embeddings(1, embeddings.ReduceRequest(field_name=field, dims=3), USER)
            detail = refused.value.detail
            assert refused.value.status_code == 400 and 'compute_visualization' in detail and 'dims=3' in detail, detail

    registry_database(scenario)


def test_new_samples_are_not_placed_on_a_patch_map_and_no_hold_is_taken(registry_database):
    """Rule 21."""

    async def scenario(db):
        await patch_map(db)
        await place_by_sql(db, {(i, tile): (0, 0, 0) for i in range(1, 9) for tile in TILES})
        for field in (SCALE, *TILES):
            assert (await embeddings.hold_placement(1, field, USER))['held_until'] is None, field
        # Sample 9 arrives, with a vector in every tile.
        await db.execute("INSERT INTO samples(id,dataset_id,filepath,media_type) VALUES (9,1,'image-9','image')")
        await db.execute(
            "INSERT INTO embeddings(dataset_id,sample_id,field_name,vector) "
            "SELECT 1,9,t,'[1,2,3]'::vector FROM unnest($1::text[]) t",
            TILES,
        )
        assert await map_placement.schedule_placements(db.pool) == []
        assert await db.fetchval('SELECT count(*) FROM embedding_coordinates WHERE sample_id = 9') == 0

    registry_database(scenario)


# --- The compact form ---


def compact(response):
    """A binary scatter answer (_embeddings_binary_response): its header, and each column by its name."""
    body = bytes(response.body)
    size = int.from_bytes(body[:4], 'little')
    header = json.loads(body[4 : 4 + size])
    assert size % 4 == 0
    at, columns = 4 + size, {}
    for name in header['fields']:
        dtype = {'sample_id': '<i4', 'tile': '<u4'}.get(name, '<f4')
        if name == 'value':
            dtype = '<f8' if header['value'].get('numbers') else '<u4'
        columns[name] = np.frombuffer(body, dtype, header['count'], at)
        at += columns[name].nbytes
    assert at == len(body)
    return header, columns


async def both_forms(**request):
    """One request's compact answer and its JSON answer, each point by (sample, tile) with its places as float32."""
    asked = embeddings.EmbeddingsRequest(**request)
    header, columns = compact(await embeddings.get_embeddings_post(1, asked, format='bin', tile_column=True))
    names = ['x', 'y'] + (['x3', 'y3', 'z3'] if asked.include_3d else [])
    sent = {
        (int(columns['sample_id'][k]), header['tiles'][columns['tile'][k]]): tuple(
            None if np.isnan(columns[n][k]) else float(columns[n][k]) for n in names
        )
        for k in range(header['count'])
    }
    told = json_answer(await embeddings.get_embeddings_post(1, asked))
    expected = {
        key: tuple(None if p[n] is None else float(np.float32(p[n])) for n in names)
        for key, p in by_point(told).items()
    }
    assert len(sent) == header['count']
    return header, columns, sent, told, expected


def test_the_compact_answer_has_a_tile_column_and_the_json_answers_points(registry_database):
    """Rules 29 and 31. The tiles are listed by row then column, as numbers, and only those in the answer."""
    scale = 'clip_patch_12x12'
    tiles = [f'{scale}_r{r}c{c}' for r, c in ((10, 0), (2, 0), (0, 10), (0, 2))]  # written in the reverse order
    in_order = tiles[::-1]

    async def scenario(db):
        await patch_map(db, tiles=tiles)
        await patch_map(db, n=2, tiles=[f'{scale}_r1c1'])
        await place_by_sql(db, {(i, tile): (i, -i, 0.5) for i in range(3, 6) for tile in tiles[:2]}, scale=scale)
        some = {'field': 'id', 'operator': '>', 'value': 2}
        for include_3d in (False, True):
            header, columns, sent, told, expected = await both_forms(
                field=scale,
                sample_pct=100,
                include_3d=include_3d,
                filters=some,
            )
            places = ['x3', 'y3', 'z3'] if include_3d else []
            assert header['fields'] == ['sample_id', 'x', 'y', *places, 'tile']
            assert header['tiles'] == in_order
            assert sent == expected and len(sent) == 24
            whole = {
                'count',
                'total',
                'sampled',
                'rank_stale',
                'map_state',
                'layout_id',
                'layout3_id',
                'flat',
                'fields',
            }
            assert set(header) == whole | {'tiles'}
            for key in whole - {'count', 'fields'}:
                assert header[key] == told[key], key

    registry_database(scenario)


def test_the_compact_answer_carries_one_field_after_the_tile(registry_database):
    """Rule 32."""

    async def scenario(db):
        await patch_map(db)
        await db.execute("UPDATE samples SET metadata = jsonb_build_object('score', id * 1.5)")
        header, columns, sent, _, expected = await both_forms(field=SCALE, sample_pct=100, include_fields=['filepath'])
        assert header['fields'] == ['sample_id', 'x', 'y', 'tile', 'value'] and sent == expected
        assert [header['value']['values'][c] for c in columns['value']] == [f'image-{i}' for i in columns['sample_id']]
        header, columns, sent, _, expected = await both_forms(
            field=SCALE,
            sample_pct=100,
            include_fields=['score'],
            value_numbers=True,
        )
        assert header['fields'] == ['sample_id', 'x', 'y', 'tile', 'value'] and sent == expected
        assert header['value'] == {'key': 'score', 'numbers': True}
        assert columns['value'].tolist() == [i * 1.5 for i in columns['sample_id']]
        # Two fields: JSON.
        two = embeddings.EmbeddingsRequest(field=SCALE, sample_pct=100, include_fields=['filepath', 'score'])
        told = json_answer(await embeddings.get_embeddings_post(1, two, format='bin', tile_column=True))
        assert len(told['points']) == 32

    registry_database(scenario)


def test_a_patch_scale_without_tile_column_is_answered_in_json(registry_database):
    """Rule 30. A page loaded before the upgrade keeps working."""

    async def scenario(db):
        await patch_map(db)
        request = embeddings.EmbeddingsRequest(field=SCALE, sample_pct=100)
        told = json_answer(await embeddings.get_embeddings_post(1, request, format='bin'))
        assert len(told['points']) == 32 and all(p['patch_position'] for p in told['points'])

    registry_database(scenario)


def test_a_whole_image_field_ignores_tile_column(registry_database):
    """Rule 30."""

    async def scenario(db):
        await patch_map(db, tiles=['clip'])
        request = embeddings.EmbeddingsRequest(sample_pct=100)
        response = await embeddings.get_embeddings_post(1, request, format='bin', tile_column=True)
        header, _ = compact(response)
        assert header['fields'] == ['sample_id', 'x', 'y'] and 'tiles' not in header and header['count'] == 8

    registry_database(scenario)


def test_the_database_answers_a_points_tile_as_a_number_for_the_compact_form(registry_database, monkeypatch):
    """Rule 34. No statement of the request answers a tile's name once per point."""
    results = []  # (rows, how many of their values are a tile's name) of every fetch
    fetch = asyncpg.pool.PoolConnectionProxy.fetch

    async def recorded(self, query, *args, **kwargs):
        rows = await fetch(self, query, *args, **kwargs)
        results.append((len(rows), sum(value in TILES for row in rows for value in row.values())))
        return rows

    async def scenario(db):
        await patch_map(db, n=40)
        monkeypatch.setattr(asyncpg.pool.PoolConnectionProxy, 'fetch', recorded)
        for filters in (None, {'field': 'id', 'operator': '>', 'value': 0}):
            results.clear()
            request = embeddings.EmbeddingsRequest(field=SCALE, sample_pct=100, filters=filters)
            await embeddings.get_embeddings_post(1, request, format='bin', tile_column=True)
            assert max(rows for rows, _ in results) >= 160, 'the points were not read by a fetch this test sees'
            assert max(names for _, names in results) <= len(TILES), results

    registry_database(scenario)


# --- Tiles exactly ---


async def two_scales(db):
    """A point of each of clip_patch_1x1's one tile and two of clip_patch_1x16's."""
    await patch_map(db, tiles=[f'{ONE}_r0c0', f'{SIXTEEN}_r0c0', f'{SIXTEEN}_r0c1'])


def test_a_3d_upload_to_one_scale_counts_no_tile_of_the_other(registry_database):
    """Rule 28 (rule 3)."""

    async def scenario(db):
        await two_scales(db)
        await upload3(f'{SIXTEEN}_r0c0', {1: (1, 1, 1)})
        assert (await ids(db, ONE))[1] is None
        # clip_patch_1x1 with an id and no place left, beside a 1x16 that has places: its next upload is a new layout.
        old = await db.fetchval('SELECT bump_map_layout3(1, $1)::text', ONE)
        await upload3(f'{ONE}_r0c0', {1: (1, 1, 1)})
        assert (await ids(db, ONE))[1] not in (None, old)

    registry_database(scenario)


def test_deleting_a_tile_of_one_scale_leaves_the_others_3d_id(registry_database):
    """Rule 28 (rule 19)."""

    async def scenario(db):
        await two_scales(db)
        first = await place_by_sql(db, {(1, f'{ONE}_r0c0'): (0, 0, 0)}, scale=ONE)
        await place_by_sql(db, {(1, f'{SIXTEEN}_r0c0'): (0, 0, 0), (1, f'{SIXTEEN}_r0c1'): (0, 0, 0)}, scale=SIXTEEN)
        await delete_field(db, f'{SIXTEEN}_r0c0')
        assert (await ids(db, ONE))[1] == first

    registry_database(scenario)


def test_a_region_on_one_scale_takes_no_image_through_a_tile_of_the_other(registry_database):
    """Rule 28 (rules 10 and 14)."""

    async def scenario(db):
        await two_scales(db)
        await place_by_sql(db, {(1, f'{ONE}_r0c0'): IN, (2, f'{ONE}_r0c0'): OUT}, scale=ONE)
        await place_by_sql(db, {(2, f'{SIXTEEN}_r0c0'): IN, (3, f'{SIXTEEN}_r0c1'): IN}, scale=SIXTEEN)
        assert await found(db, in_region(*CUTS_BOTH, field=ONE)) == {1}
        assert await found(db, not_(in_region(*CUTS_BOTH, field=ONE))) == {2}
        answer = await select(field=ONE, cuts=cuts_of(*CUTS_BOTH))
        assert patches_of(answer) == [(1, f'{ONE}_r0c0')] and answer['total'] == 1

    registry_database(scenario)


# --- A scale's name is the caller's ---

# Names that look like a patch scale's and are none with a 3D layout: a grid larger than any real one (the server
# would name every tile of it), a line break after the name, digits that are not 0 to 9.
NO_SCALES = ('clip_patch_99999x99999', 'clip_patch_3000x3000', 'clip_patch_4x4\n', 'clip_patch_٤x٤')


def test_a_name_that_only_looks_like_a_scale_costs_nothing(registry_database):
    """Rule 35. A region filter, the tiles inside a region, the compact form and a 3D upload each answer such a name
    at once, with a refusal or as a map with no points, and never with an error of the server's own."""

    async def scenario(db):
        await patch_map(db)
        for name in NO_SCALES:
            with pytest.raises(HTTPException) as refused:
                await found(db, {**region((FRONT, WHOLE)), 'field': name})
            assert refused.value.status_code == 400, name
            with pytest.raises(HTTPException) as refused:
                await select(field=name, cuts=cuts_of((FRONT, WHOLE)))
            assert refused.value.status_code == 400, name
            # The compact form is not for it: the map's answer is the JSON one, of no points.
            request = embeddings.EmbeddingsRequest(field=name, sample_pct=100)
            answer = json_answer(await embeddings.get_embeddings_post(1, request, format='bin', tile_column=True))
            assert answer['points'] == [], name
            # A 3D upload under it stores nothing: refused, or (a name that is no tile's either) nothing is on its map.
            try:
                stored = await upload3(f'{name}_r0c0', {1: IN})
            except HTTPException as error:
                assert error.status_code == 400, name
            else:
                assert (stored['updated'], stored['not_on_map']) == (0, 1), name

    registry_database(scenario)


def test_the_tiles_inside_a_region_are_not_asked_of_one_tile(registry_database):
    """Rules 12 and 14a. /select-region refuses a tile's name with cuts, as the region filter does."""

    async def scenario(db):
        await regions_map(db)
        with pytest.raises(HTTPException) as refused:
            await select(field=T0, cuts=cuts_of((FRONT, WHOLE)))
        assert refused.value.status_code == 400

    registry_database(scenario)


# --- Three faults the tests above let through (the reviewer planted them) ---


def test_a_small_share_of_a_large_map_is_spread_over_the_whole_map(registry_database):
    """Rule 7. Where the share allows fewer points than there are occupied cells, the cut must take from every part
    of the map: cutting cell by cell left the points of 104,000 at 5% between x = 0 and 14 of 100."""

    async def scenario(db):
        await large_map(db, 1, 26_000)
        answer = await answer_of(field=SCALE, sample_pct=5)
        # The map is 100 by 100: every tenth of it, along x and along y, holds some of the points shown.
        for axis in ('x', 'y'):
            tenths = {min(int(point[axis] // 10), 9) for point in answer['points']}
            assert tenths == set(range(10)), f'{axis}: the points shown lie only in tenths {sorted(tenths)}'

    registry_database(scenario)


def test_places_for_other_samples_of_a_second_tile_are_no_new_layout(registry_database):
    """Rule 3. "Some point of the scale already has a place" is asked of every tile, also when the second tile's
    samples are not the first tile's."""

    async def scenario(db):
        await patch_map(db)
        await upload3(T0, {i: IN for i in (1, 2, 3, 4)})
        _, first = await ids(db)
        assert first is not None
        await upload3(T1, {i: IN for i in (5, 6, 7, 8)})
        assert (await ids(db))[1] == first

    registry_database(scenario)


def test_a_tile_outside_its_scales_grid_gets_no_3d_place(registry_database):
    """Rule 35. `clip_patch_2x2_r9c9` is no tile of a 2 x 2 grid: a place stored under it is one no region would
    ever find, so the upload is refused."""

    async def scenario(db):
        outside = f'{SCALE}_r9c9'
        await patch_map(db, tiles=[T0, outside])
        with pytest.raises(HTTPException) as refused:
            await upload3(outside, {1: IN})
        assert refused.value.status_code == 400

    registry_database(scenario)
