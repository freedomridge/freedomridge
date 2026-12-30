"""A map's 3D layout beside its 2D one (migration 0049): where a point's 3D place is kept and what keeps it in step."""

import asyncio
import json
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import numpy as np
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from backend import map_placement
from backend.routers import datasets, embeddings
from backend.tests import test_field_registry_postgres
from backend.tests.map_answers import json_answer
from backend.tests.test_broad_scatter import TAG, populate
from backend.tests.test_bulk_jobs import finish
from backend.tests.test_layout_coordinates import USER, seed, upload

registry_database = test_field_registry_postgres.registry_database

pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Disposable PostgreSQL required')


async def rank_rows(db):
    rows = await db.fetch('SELECT sample_id, x, y, x3, y3, z3 FROM embedding_viz_rank ORDER BY sample_id')
    return {row['sample_id']: tuple(row)[1:] for row in rows}


def test_a_points_3d_place_is_kept_in_its_rank_row(registry_database, monkeypatch):
    monkeypatch.setattr(embeddings, 'require_free_space', AsyncMock())

    async def scenario(db):
        await seed(db)
        await upload(range(1, 7))
        await db.execute("SELECT recompute_viz_rank(1,'clip',TRUE)")

        # Four of the map's six points get a 3D place: their rank rows follow, and the others have none.
        await db.execute(
            'UPDATE embedding_coordinates SET x3 = sample_id * 2, y3 = -sample_id, z3 = 0.5 WHERE sample_id <= 4',
        )
        rows = await rank_rows(db)
        assert rows[3] == (3.0, 1.0, 6.0, -3.0, 0.5)
        assert rows[5][2:] == (None, None, None)
        # The 2D points did not move, so the map's even-coverage order is as good as it was.
        assert not await db.fetchval('SELECT rank_stale FROM embedding_viz_meta')

        # A full re-rank writes the rank rows anew, with the 3D places.
        await db.execute("SELECT recompute_viz_rank(1,'clip',TRUE)")
        assert (await rank_rows(db))[3] == (3.0, 1.0, 6.0, -3.0, 0.5)

        # A point moved in 2D keeps its 3D place, and the move marks the order stale as before.
        await upload([3], shift=10)
        assert (await rank_rows(db))[3] == (13.0, 11.0, 6.0, -3.0, 0.5)
        assert tuple(await db.fetchrow('SELECT x3, y3, z3 FROM embedding_coordinates WHERE sample_id = 3')) == (
            6.0,
            -3.0,
            0.5,
        )
        assert await db.fetchval('SELECT rank_stale FROM embedding_viz_meta')

        # A point put on the ranked map together with its 3D place: its new rank row has both.
        await db.execute(
            "INSERT INTO embedding_coordinates (sample_id, field_name, x, y, dataset_id, x3, y3, z3) "
            "VALUES (7, 'clip', 7, 7, 1, 1.5, 2.5, 3.5)",
        )
        assert (await rank_rows(db))[7] == (7.0, 7.0, 1.5, 2.5, 3.5)

    registry_database(scenario)


def test_a_3d_place_is_three_finite_numbers_or_none(registry_database, monkeypatch):
    monkeypatch.setattr(embeddings, 'require_free_space', AsyncMock())

    async def scenario(db):
        await seed(db)
        await upload(range(1, 4))
        for broken in (
            'x3 = 1',
            'x3 = 1, y3 = 2',
            'y3 = 2, z3 = 3',
            "x3 = 1, y3 = 2, z3 = 'Infinity'",
            "x3 = 'NaN', y3 = 2, z3 = 3",
        ):
            with pytest.raises(asyncpg.CheckViolationError):
                await db.execute(f'UPDATE embedding_coordinates SET {broken} WHERE sample_id = 1')
        await db.execute('UPDATE embedding_coordinates SET x3 = 1, y3 = 2, z3 = 3 WHERE sample_id = 1')
        await db.execute('UPDATE embedding_coordinates SET x3 = NULL, y3 = NULL, z3 = NULL WHERE sample_id = 1')

    registry_database(scenario)


def test_a_maps_3d_layout_has_an_id_of_its_own(registry_database):
    async def scenario(db):
        # A map never laid out in 3D has none; its first 3D layout gives it one and leaves the 2D layout's id.
        flat = await db.fetchval("SELECT bump_map_layout(1, 'clip')")
        assert await db.fetchval('SELECT layout3_id FROM embedding_layouts') is None
        first = await db.fetchval("SELECT bump_map_layout3(1, 'clip')")
        assert tuple(await db.fetchrow('SELECT layout_id, layout3_id FROM embedding_layouts')) == (flat, first)
        # Each new layout of either kind changes its own id only.
        second = await db.fetchval("SELECT bump_map_layout3(1, 'clip')")
        again = await db.fetchval("SELECT bump_map_layout(1, 'clip')")
        assert second != first and again != flat
        assert tuple(await db.fetchrow('SELECT layout_id, layout3_id FROM embedding_layouts')) == (again, second)
        # A map with a 3D layout and no 2D id (laid out before layouts had ids) has a row for the 3D one alone.
        only = await db.fetchval("SELECT bump_map_layout3(2, 'clip')")
        assert tuple(await db.fetchrow('SELECT layout_id, layout3_id FROM embedding_layouts WHERE dataset_id = 2')) == (
            None,
            only,
        )

    registry_database(scenario)


async def upload3(places):
    """Give samples their 3D places on dataset 1's 'clip' map: {sample id: (x3, y3, z3)}."""
    given = [embeddings.Coordinate3Update(sample_id=i, x3=x, y3=y, z3=z) for i, (x, y, z) in places.items()]
    return await embeddings.upload_coordinates3(1, 'clip', given, USER)


async def hold_left(db):
    """How many seconds placement on dataset 1's 'clip' map is still held for; None when it is not held at all."""
    return await db.fetchval(
        "SELECT extract(epoch FROM placement_held_until - clock_timestamp())::float8 "
        "FROM embedding_viz_meta WHERE dataset_id = 1 AND field_name = 'clip'",
    )


def fit_stand_in(monkeypatch, during=None):
    """A made-up fit for the server's own 3D fit: point k of those fitted goes to (1000 + k, 0, 7000). `during` is run
    inside the fit, in its thread."""

    def umap(**settings):
        def fit_transform(vectors):
            if during is not None:
                during()
            return np.array([[1000.0 + k, 0.0, 7000.0] for k in range(len(vectors))])

        return SimpleNamespace(fit_transform=fit_transform)

    monkeypatch.setitem(sys.modules, 'umap', SimpleNamespace(UMAP=umap))


async def layout_ids(db):
    row = await db.fetchrow(
        "SELECT layout_id, layout3_id FROM embedding_layouts WHERE dataset_id = 1 AND field_name = 'clip'",
    )
    return (None, None) if row is None else tuple(row)


def test_an_upload_gives_the_points_on_a_map_their_3d_places(registry_database, monkeypatch):
    monkeypatch.setattr(embeddings, 'require_free_space', AsyncMock())

    async def scenario(db):
        await seed(db)  # eight samples with a vector
        await upload(range(1, 7))  # six of them on the 2D map
        flat, none_yet = await layout_ids(db)
        assert none_yet is None

        # Places for all eight: the six on the map take theirs, and the two that are not on it are told, not added.
        result = await upload3({i: (i, 2 * i, -i) for i in range(1, 9)})
        assert (result['updated'], result['not_on_map']) == (6, 2)
        rows = await db.fetch('SELECT sample_id, x, y, x3, y3, z3 FROM embedding_coordinates ORDER BY sample_id')
        assert [tuple(row) for row in rows] == [(i, float(i), i / 3, float(i), 2.0 * i, float(-i)) for i in range(1, 7)]
        # The map's first 3D layout: it has an id now, and its 2D layout's is as it was.
        same_flat, first = await layout_ids(db)
        assert first is not None and same_flat == flat

        # The same places again write nothing and are no new layout.
        result = await upload3({i: (i, 2 * i, -i) for i in range(1, 7)})
        assert (result['updated'], result['not_on_map']) == (0, 0)
        assert await layout_ids(db) == (flat, first)

        # A point that came onto the 2D map later gets its place: the layout is the one it was.
        await upload([7])
        flat = (await layout_ids(db))[0]
        result = await upload3({7: (7, 7, 7)})
        assert (result['updated'], result['not_on_map']) == (1, 0)
        assert await layout_ids(db) == (flat, first)

        # A point moved in 3D is a new 3D layout, and still no new 2D one.
        result = await upload3({2: (20, 20, 20), 3: (3, 6, -3)})
        assert (result['updated'], result['not_on_map']) == (1, 0)
        same_flat, second = await layout_ids(db)
        assert second != first and same_flat == flat
        # The 2D places never moved.
        assert [tuple(row) for row in await db.fetch('SELECT x, y FROM embedding_coordinates ORDER BY sample_id')] == [
            (float(i), i / 3) for i in range(1, 8)
        ]

    registry_database(scenario)


def test_a_3d_upload_is_refused_where_it_does_not_belong(registry_database, monkeypatch):
    monkeypatch.setattr(embeddings, 'require_free_space', AsyncMock())

    async def scenario(db):
        await seed(db)
        await upload(range(1, 4))
        # A patch scale's places are stored tile by tile: its own name has no points.
        one = [embeddings.Coordinate3Update(sample_id=1, x3=1, y3=1, z3=1)]
        with pytest.raises(HTTPException) as refused:
            await embeddings.upload_coordinates3(1, 'clip_patch_2x2', one, USER)
        assert refused.value.status_code == 400
        # A map with scheduled re-fits is laid out by them, in 3D as in 2D.
        await db.execute(
            "INSERT INTO embedding_map_state (dataset_id, field_name, model_id) VALUES (1, 'clip', gen_random_uuid())",
        )
        with pytest.raises(HTTPException) as managed:
            await upload3({1: (1, 1, 1)})
        assert managed.value.status_code == 409 and getattr(managed.value, 'code', None) == 'map_managed'
        assert await db.fetchval('SELECT count(*) FROM embedding_coordinates WHERE x3 IS NOT NULL') == 0
        # Nothing given is nothing done.
        assert (await embeddings.upload_coordinates3(1, 'clip', [], USER))['updated'] == 0

    registry_database(scenario)


def unpacked(response):
    """A binary scatter answer: its header, and each point's 3D place (None where it has none) and value."""
    body = bytes(response.body)
    size = int.from_bytes(body[:4], 'little')
    header = json.loads(body[4 : 4 + size])
    count, start = header['count'], 4 + size
    ids = np.frombuffer(body, '<i4', count, start)
    places = {}
    if 'x3' in header['fields']:
        assert header['fields'][:6] == ['sample_id', 'x', 'y', 'x3', 'y3', 'z3']
        columns = [np.frombuffer(body, '<f4', count, start + count * 4 * k) for k in (3, 4, 5)]
        for i, *place in zip(ids, *columns):
            assert np.isnan(place).all() or not np.isnan(place).any(), 'a 3D place is whole or absent'
            places[int(i)] = None if np.isnan(place[0]) else tuple(float(v) for v in place)
    values = {}
    if 'value' in header['fields']:
        codes = np.frombuffer(body, '<u4', count, start + count * 4 * (len(header['fields']) - 1))
        values = {int(i): header['value']['values'][c] for i, c in zip(ids, codes)}
    assert len(body) == start + count * 4 * len(header['fields'])
    return header, places, values


def test_the_scatter_answer_gives_3d_places_when_asked(registry_database, monkeypatch):
    monkeypatch.setattr(embeddings, 'require_free_space', AsyncMock())
    expected = {i: (float(i), 2.0 * i, float(-i)) if i <= 5 else None for i in range(1, 9)}

    def told_places(answer):
        return {
            p['sample_id']: None if p['x3'] is None else (p['x3'], p['y3'], p['z3'])
            for p in answer['points']
            if {'x3', 'y3', 'z3'} <= set(p)
        }

    async def scenario(db):
        await seed(db)
        await upload(range(1, 9))
        # No 3D layout yet: both forms of the answer say so.
        plain = embeddings.EmbeddingsRequest(sample_pct=100)
        assert (json_answer(await embeddings.get_embeddings_post(1, plain)))['layout3_id'] is None
        assert unpacked(await embeddings.get_embeddings_post(1, plain, format='bin'))[0]['layout3_id'] is None

        await upload3({i: expected[i] for i in range(1, 6)})  # five of the eight points
        layout3 = str((await layout_ids(db))[1])
        asked = embeddings.EmbeddingsRequest(sample_pct=100, include_3d=True)
        # Unranked, the points are read from their coordinates; ranked, from their rank rows.
        for ranked in (False, True):
            if ranked:
                await db.execute("SELECT recompute_viz_rank(1,'clip',TRUE)")
            # Not asked: the answer is what it was, and names the map's 3D layout.
            told = json_answer(await embeddings.get_embeddings_post(1, plain))
            assert told['layout3_id'] == layout3 and told_places(told) == {}
            header, places, _ = unpacked(await embeddings.get_embeddings_post(1, plain, format='bin'))
            assert header['fields'] == ['sample_id', 'x', 'y'] and header['layout3_id'] == layout3 and places == {}

            # Asked: every point of the map, with its 3D place or none.
            told = json_answer(await embeddings.get_embeddings_post(1, asked))
            assert told_places(told) == expected and told['layout3_id'] == layout3, f'ranked={ranked}'
            header, places, _ = unpacked(await embeddings.get_embeddings_post(1, asked, format='bin'))
            assert header['fields'] == ['sample_id', 'x', 'y', 'x3', 'y3', 'z3'], f'ranked={ranked}'
            assert places == expected and header['layout3_id'] == layout3

            # With the map's colour field: its column follows the places.
            coloured = embeddings.EmbeddingsRequest(sample_pct=100, include_3d=True, include_fields=['filepath'])
            header, places, values = unpacked(await embeddings.get_embeddings_post(1, coloured, format='bin'))
            assert header['fields'] == ['sample_id', 'x', 'y', 'x3', 'y3', 'z3', 'value']
            assert places == expected and values == {i: f'image-{i}' for i in range(1, 9)}

            # Filtered: the other reading of the points.
            some = embeddings.EmbeddingsRequest(
                sample_pct=100,
                include_3d=True,
                filters={'field': 'id', 'operator': '>', 'value': 3},
            )
            wanted = {i: expected[i] for i in range(4, 9)}
            assert told_places(json_answer(await embeddings.get_embeddings_post(1, some))) == wanted, f'ranked={ranked}'
            assert unpacked(await embeddings.get_embeddings_post(1, some, format='bin'))[1] == wanted

        # A tile has no 3D layout of its own to give: its scale is asked.
        with pytest.raises(HTTPException) as refused:
            json_answer(
                await embeddings.get_embeddings_post(
                    1,
                    embeddings.EmbeddingsRequest(field='clip_patch_2x2_r0c0', include_3d=True),
                ),
            )
        assert refused.value.status_code == 400

    registry_database(scenario)


def test_a_broad_exclusion_reads_3d_places_as_the_general_path_does(registry_database, monkeypatch):
    async def scenario(db):
        await populate(db, 40)  # 39 ranked points, two of them tagged 'bad'
        await db.execute(
            'UPDATE embedding_coordinates SET x3 = sample_id, y3 = 1, z3 = -sample_id WHERE sample_id % 2 = 0',
        )
        request = embeddings.EmbeddingsRequest(filters=TAG, sample_pct=100, include_3d=True)
        original = embeddings._query_broad_exclusions
        calls = []

        async def optimized(*args):
            result = await original(*args)
            calls.append(result is not None)
            return result

        monkeypatch.setattr(embeddings, '_query_broad_exclusions', optimized)
        actual = json_answer(await embeddings.get_embeddings_post(1, request))
        assert calls == [True], 'a 3D answer to a broad exclusion must not materialize the accepted ids'
        monkeypatch.setattr(embeddings, '_query_broad_exclusions', AsyncMock(return_value=None))
        general = json_answer(await embeddings.get_embeddings_post(1, request))
        by_id = {p['sample_id']: p for p in actual['points']}
        assert by_id == {p['sample_id']: p for p in general['points']}
        assert by_id[6]['x3'] == 6 and by_id[6]['z3'] == -6 and by_id[7]['x3'] is None and 2 not in by_id

    registry_database(scenario)


def test_the_server_fits_a_small_maps_3d_layout(registry_database, monkeypatch):
    """POST /embeddings/reduce with dims=3: the panel's "Make 3D layout" for a map small enough to fit in the server."""
    monkeypatch.setattr(embeddings, 'require_free_space', AsyncMock())
    fitted = []  # (how many vectors, how many components) of each fit

    def umap(**settings):
        def fit_transform(vectors):
            fitted.append((len(vectors), settings['n_components']))
            return np.arange(len(vectors) * settings['n_components'], dtype=float).reshape(len(vectors), -1)

        return SimpleNamespace(fit_transform=fit_transform)

    monkeypatch.setitem(sys.modules, 'umap', SimpleNamespace(UMAP=umap))

    async def scenario(db):
        await db.execute("UPDATE datasets SET map_dims = 'both' WHERE id = 1")  # a 3D layout beside the 2D one
        await seed(db)  # eight samples with a vector
        # No map yet: a 3D layout is a second layout of a map's points, so there is nothing to lay out.
        with pytest.raises(HTTPException) as no_map:
            await embeddings.reduce_embeddings(1, embeddings.ReduceRequest(dims=3), USER)
        assert no_map.value.status_code == 400 and 'no map yet' in no_map.value.detail and fitted == []

        await upload(range(1, 7))  # six of the eight on the 2D map
        await db.execute("SELECT recompute_viz_rank(1,'clip',TRUE)")
        flat = [tuple(r) for r in await db.fetch('SELECT sample_id, x, y FROM embedding_coordinates ORDER BY 1')]
        layout, none_yet = await layout_ids(db)

        # The fit holds the server's placement of new samples on the map, and releases it when the layout is stored.
        held = []
        hold = map_placement.hold

        async def recorded(connection, dataset_id, field):
            held.append(await hold(connection, dataset_id, field))
            return held[-1]

        monkeypatch.setattr(map_placement, 'hold', recorded)
        result = await embeddings.reduce_embeddings(1, embeddings.ReduceRequest(dims=3), USER)
        assert len(held) == 1 and held[0] is not None
        # Released: what is left of the hold is the grace in which another fit of this map would renew its own.
        assert 0 < await hold_left(db) <= map_placement.RELEASE_GRACE_SECONDS
        # Only the points on the map are fitted, in three dimensions.
        assert fitted == [(6, 3)]
        assert result == {'dims': 3, 'total_embeddings': 8, 'reduced': 6, 'not_on_map': 2}
        places = await db.fetch('SELECT sample_id, x3, y3, z3 FROM embedding_coordinates ORDER BY sample_id')
        assert [r['sample_id'] for r in places] == [1, 2, 3, 4, 5, 6]
        assert sorted(tuple(r)[1:] for r in places) == [(3.0 * k, 3.0 * k + 1, 3.0 * k + 2) for k in range(6)]
        # The 2D map is where it was, with its layout and its ranks; the map has a 3D layout now.
        assert [
            tuple(r) for r in await db.fetch('SELECT sample_id, x, y FROM embedding_coordinates ORDER BY 1')
        ] == flat
        same_layout, first = await layout_ids(db)
        assert same_layout == layout and none_yet is None and first is not None
        assert await db.fetchval("SELECT rank_stale FROM embedding_viz_meta WHERE field_name = 'clip'") is False
        assert set((await rank_rows(db)).values()) == {
            tuple(r)[1:]
            for r in await db.fetch(
                'SELECT sample_id, x::real, y::real, x3::real, y3::real, z3::real FROM embedding_coordinates',
            )
        }

        # Fitted again, it is a new 3D layout (the places moved: the fit read the points in another order or not,
        # the made-up fit gives the same places, so move one first).
        await db.execute('UPDATE embedding_coordinates SET x3 = 100 WHERE sample_id = 1')
        await embeddings.reduce_embeddings(1, embeddings.ReduceRequest(dims=3), USER)
        assert (await layout_ids(db)) == (layout, (await layout_ids(db))[1]) and (await layout_ids(db))[1] != first

        # 2 is still the map itself; nothing else is a layout.
        assert embeddings.ReduceRequest().dims is None  # left out: what the dataset's layouts setting says
        with pytest.raises(ValidationError):
            embeddings.ReduceRequest(dims=4)
        # The server does not fit a patch scale's 3D layout.
        with pytest.raises(HTTPException) as patch:
            await embeddings.reduce_embeddings(1, embeddings.ReduceRequest(field_name='clip_patch_2x2', dims=3), USER)
        assert patch.value.status_code == 400
        # A map too large to fit in the server is refused before any vector is read, with the SDK call that does it.
        monkeypatch.setattr(embeddings, '_MAX_IN_PROCESS_REDUCE', 5)
        count = len(fitted)
        with pytest.raises(HTTPException) as large:
            await embeddings.reduce_embeddings(1, embeddings.ReduceRequest(dims=3), USER)
        assert large.value.status_code == 413 and 'dims=3' in large.value.detail and len(fitted) == count
        # A 3D layout is of every point on the map: fitted for some of them, the others would keep their places of
        # the layout before, two layouts under one id. So a limit on how many are fitted is refused for 3D, and the
        # refusal of a map too large does not suggest one.
        assert 'max_embeddings' not in large.value.detail
        monkeypatch.setattr(embeddings, '_MAX_IN_PROCESS_REDUCE', 200_000)
        with pytest.raises(HTTPException) as limited:
            await embeddings.reduce_embeddings(1, embeddings.ReduceRequest(dims=3, max_embeddings=5), USER)
        assert limited.value.status_code == 400 and 'max_embeddings' in limited.value.detail and len(fitted) == count
        # A map with scheduled re-fits is laid out by them.
        monkeypatch.setattr(embeddings, '_MAX_IN_PROCESS_REDUCE', 200_000)
        await db.execute(
            "INSERT INTO embedding_map_state (dataset_id, field_name, model_id) VALUES (1, 'clip', gen_random_uuid())",
        )
        with pytest.raises(HTTPException) as managed:
            await embeddings.reduce_embeddings(1, embeddings.ReduceRequest(dims=3), USER)
        assert managed.value.status_code == 409 and len(fitted) == count

    registry_database(scenario)


def test_a_server_fit_keeps_its_hold_and_leaves_no_point_in_the_layout_it_replaced(registry_database, monkeypatch):
    """A fit can outlast one hold on placement. It renews the hold as it goes; and should a sample still be placed
    meanwhile, from the layout being replaced, its 3D place goes when the new layout is stored: a layout is of every
    point it was fitted on and of no other."""
    monkeypatch.setattr(embeddings, 'require_free_space', AsyncMock())
    monkeypatch.setattr(map_placement, 'HOLD_RENEW_SECONDS', 0.05)

    async def scenario(db):
        await db.execute("UPDATE datasets SET map_dims = 'both' WHERE id = 1")  # a 3D layout beside the 2D one
        await seed(db)  # eight samples with a vector
        await upload(range(1, 7))
        await db.execute("SELECT recompute_viz_rank(1,'clip',TRUE)")
        await upload3({i: (float(i), 0.0, 50.0) for i in range(1, 7)})  # the layout to be replaced, at depth 50
        _, old_layout = await layout_ids(db)
        loop = asyncio.get_running_loop()
        holds = []
        hold = map_placement.hold

        async def recorded(connection, dataset_id, field):
            holds.append(time.monotonic())
            return await hold(connection, dataset_id, field)

        monkeypatch.setattr(map_placement, 'hold', recorded)

        async def placed_meanwhile():
            # What a placement during the fit does: sample 7 comes onto the map with a place in the old layout.
            await db.execute(
                "INSERT INTO embedding_coordinates(sample_id, field_name, x, y, dataset_id, x3, y3, z3) "
                "VALUES (7, 'clip', 7, 7, 1, 7, 0, 50)",
            )

        def during():
            asyncio.run_coroutine_threadsafe(placed_meanwhile(), loop).result(10)
            # The fit goes on for three renewals, however long each takes on a busy machine.
            limit = time.monotonic() + 20
            while len(holds) < 4 and time.monotonic() < limit:
                time.sleep(0.01)

        fit_stand_in(monkeypatch, during)
        result = await embeddings.reduce_embeddings(1, embeddings.ReduceRequest(dims=3), USER)
        assert result['reduced'] == 6
        assert len(holds) >= 4, holds  # taken once, then renewed while the fit ran
        places = {
            r['sample_id']: tuple(r)[1:]
            for r in await db.fetch(
                'SELECT sample_id, x3, y3, z3 FROM embedding_coordinates ORDER BY sample_id',
            )
        }
        assert {places[i][2] for i in range(1, 7)} == {7000.0}  # the new layout
        assert places[7] == (None, None, None)  # not the old layout's depth 50 under the new layout's id
        assert (await rank_rows(db))[7][2:] == (None, None, None)
        assert (await layout_ids(db))[1] != old_layout

    registry_database(scenario)


def test_the_end_of_one_fit_does_not_end_the_hold_of_another(registry_database, monkeypatch):
    """Two fits of one map at once (its 2D layout by the SDK, its 3D layout by the server): each holds placement, and
    the one that ends first must not let new samples be placed from the layout the other is still replacing."""
    monkeypatch.setattr(embeddings, 'require_free_space', AsyncMock())
    fit_stand_in(monkeypatch)

    async def scenario(db):
        await db.execute("UPDATE datasets SET map_dims = 'both' WHERE id = 1")  # a 3D layout beside the 2D one
        await seed(db)
        await upload(range(1, 7))
        await db.execute("SELECT recompute_viz_rank(1,'clip',TRUE)")
        assert await hold_left(db) is None
        # Released with nothing held: nothing is held afterwards either.
        await map_placement.release(db, 1, 'clip')
        assert await hold_left(db) is None

        await map_placement.hold(db, 1, 'clip')  # another fit's hold, as the SDK takes it
        assert await hold_left(db) > map_placement.RELEASE_GRACE_SECONDS
        await embeddings.reduce_embeddings(1, embeddings.ReduceRequest(dims=3), USER)  # a fit begins and ends
        # Still held, for long enough for the other fit to renew (it renews every HOLD_RENEW_SECONDS).
        assert map_placement.HOLD_RENEW_SECONDS < await hold_left(db) <= map_placement.RELEASE_GRACE_SECONDS
        assert await map_placement._held(db, 1, 'clip')
        await map_placement.hold(db, 1, 'clip')  # which it does
        assert await hold_left(db) > map_placement.RELEASE_GRACE_SECONDS
        # The last fit's release leaves the same grace, after which placement goes on; a release never lengthens it.
        await map_placement.release(db, 1, 'clip')
        left = await hold_left(db)
        assert map_placement.HOLD_RENEW_SECONDS < left <= map_placement.RELEASE_GRACE_SECONDS
        await map_placement.release(db, 1, 'clip')
        assert await hold_left(db) <= left

    registry_database(scenario)


def test_a_3d_fit_that_fails_lets_placement_go_and_a_map_too_small_never_holds_it(registry_database, monkeypatch):
    monkeypatch.setattr(embeddings, 'require_free_space', AsyncMock())

    async def scenario(db):
        await db.execute("UPDATE datasets SET map_dims = 'both' WHERE id = 1")  # a 3D layout beside the 2D one
        await seed(db)
        await upload(range(1, 5))  # four points: too few to fit
        await db.execute("SELECT recompute_viz_rank(1,'clip',TRUE)")
        fit_stand_in(monkeypatch)
        with pytest.raises(HTTPException) as too_few:
            await embeddings.reduce_embeddings(1, embeddings.ReduceRequest(dims=3), USER)
        assert too_few.value.status_code == 400 and 'at least 5' in too_few.value.detail
        assert await hold_left(db) is None  # refused before anything was held

        await upload(range(5, 7))

        def failing():
            raise RuntimeError('the fit ran out of memory')

        fit_stand_in(monkeypatch, failing)
        with pytest.raises(RuntimeError, match='out of memory'):
            await embeddings.reduce_embeddings(1, embeddings.ReduceRequest(dims=3), USER)
        # It wrote nothing: placement goes on after the grace, not after a whole hold.
        assert 0 < await hold_left(db) <= map_placement.RELEASE_GRACE_SECONDS
        assert await db.fetchval('SELECT count(x3) FROM embedding_coordinates') == 0

    registry_database(scenario)


def test_deleting_a_whole_field_leaves_its_map_no_3d_layout(registry_database, monkeypatch):
    monkeypatch.setattr(embeddings, 'require_free_space', AsyncMock())

    async def scenario(db):
        await seed(db)
        await upload(range(1, 9))
        await upload3({i: (i, i, i) for i in range(1, 9)})
        first = (await layout_ids(db))[1]
        # A delete by filter takes those points with their places, and the layout is the one it was.
        some = datasets.BulkTargetRequest(filters={'field': 'id', 'operator': '<', 'value': 3})
        await datasets.bulk_delete_embeddings(1, 'clip', some, USER)
        assert (await finish(db))['result'] == {'deleted': 2}
        assert (await layout_ids(db))[1] == first
        # The whole field: no point is left, so the map has no 3D layout, and is not said to have one.
        await datasets.bulk_delete_embeddings(1, 'clip', datasets.BulkTargetRequest(filters={}), USER)
        assert (await finish(db))['result'] == {'deleted': 6}
        assert (await layout_ids(db))[1] is None
        # Embedded and laid out again in 2D, it still has none.
        await seed(db)
        await upload(range(1, 5))
        answer = json_answer(
            await embeddings.get_embeddings_post(1, embeddings.EmbeddingsRequest(sample_pct=100, include_3d=True)),
        )
        assert answer['layout3_id'] is None and all(p['x3'] is None for p in answer['points'])

    registry_database(scenario)


def test_a_lookup_gives_the_samples_3d_places_when_asked(registry_database, monkeypatch):
    """The panel marks a ticked or selected sample that is not among the points it loaded by looking its place up."""
    monkeypatch.setattr(embeddings, 'require_free_space', AsyncMock())

    async def scenario(db):
        await seed(db)
        await upload(range(1, 7))
        await upload3({1: (1, 2, 3), 2: (4, 5, 6)})
        await db.execute("UPDATE samples SET metadata = jsonb_build_object('crop', 'corn') WHERE id = 2")
        asked = embeddings.CoordinateLookupRequest(sample_ids=[1, 2, 5, 8], include_3d=True)
        points = {p['sample_id']: p for p in (await embeddings.lookup_coordinates(1, asked))['points']}
        # 8 is not on the map; 5 is, with no 3D place.
        assert {i: (p['x3'], p['y3'], p['z3']) for i, p in points.items()} == {
            1: (1.0, 2.0, 3.0),
            2: (4.0, 5.0, 6.0),
            5: (None, None, None),
        }
        assert points[2]['x'] == 2.0
        # With a field's values too, and as it was when not asked.
        asked = embeddings.CoordinateLookupRequest(sample_ids=[2], include_3d=True, include_fields=['crop'])
        assert (await embeddings.lookup_coordinates(1, asked))['points'] == [
            {'sample_id': 2, 'x': 2.0, 'y': 2 / 3, 'x3': 4.0, 'y3': 5.0, 'z3': 6.0, 'crop': 'corn'},
        ]
        plain = await embeddings.lookup_coordinates(1, embeddings.CoordinateLookupRequest(sample_ids=[2]))
        assert plain['points'] == [{'sample_id': 2, 'x': 2.0, 'y': 2 / 3}]

    registry_database(scenario)


def test_a_3d_layout_made_after_every_place_was_lost_is_a_new_layout(registry_database, monkeypatch):
    """The 3D layout's id says which layout a selection was drawn on. When every point's 3D place is gone (the
    field's vectors were replaced: each point is deleted and placed again on the 2D map), the next 3D layout is a new
    one, though the map still has the old one's id."""
    monkeypatch.setattr(embeddings, 'require_free_space', AsyncMock())

    async def scenario(db):
        await seed(db)
        await upload(range(1, 9))
        await upload3({i: (i, i, i) for i in range(1, 9)})
        first = (await layout_ids(db))[1]
        # Every point leaves the map and comes back to it, as when the vectors are replaced: no 3D place is left.
        await db.execute("DELETE FROM embedding_coordinates WHERE field_name = 'clip'")
        await upload(range(1, 9))
        assert await db.fetchval('SELECT count(*) FROM embedding_coordinates WHERE x3 IS NOT NULL') == 0
        assert (await layout_ids(db))[1] == first  # still named, with no point in it

        result = await upload3({i: (-i, 0, i) for i in range(1, 5)})
        assert result['updated'] == 4
        second = (await layout_ids(db))[1]
        assert second not in (None, first)
        # The rest of that layout, sent in a second request: places for points that had none, on a map that has
        # some now, are the same layout.
        await upload3({i: (-i, 0, i) for i in range(5, 9)})
        assert (await layout_ids(db))[1] == second

    registry_database(scenario)
