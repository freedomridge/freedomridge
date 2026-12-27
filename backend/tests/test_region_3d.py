"""A region of a map's 3D layout, cut out by lassos drawn on the 3D view (operator `embedding_region_3d`).

Each cut is a lasso with the view it was drawn through: a matrix that takes a point's stored 3D place to the clip
space of that view, and the lasso's outline there. A sample is in the region when its point is drawn in every cut's
view (in front of the camera, between the near and the far plane) and inside every cut's outline."""

import math
import os

import pytest
from fastapi import HTTPException

from backend import stale_lassos
from backend.assistant import finding
from backend.routers import datasets, embeddings
from backend.tests import test_field_registry_postgres
from backend.tests.test_layout_coordinates import USER, seed, upload

registry_database = test_field_registry_postgres.registry_database
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Disposable PostgreSQL required')

OPERATOR = 'embedding_region_3d'
# Matrices as WebGL takes them: sixteen numbers, column after column.
# Seen from the front: the screen's x and y are the place's, and its z is the depth.
FRONT = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]
# Seen from the side: the screen's x is the place's z, and its x is the depth.
SIDE = [0, 0, 1, 0, 0, 1, 0, 0, 1, 0, 0, 0, 0, 0, 0, 1]
# The outlines, on a screen that runs from -1 to 1 both ways.
RIGHT_THIRD = [[0.25, -1], [1, -1], [1, 1], [0.25, 1]]
WHOLE = [[-1, -1], [1, -1], [1, 1], [-1, 1]]
LEVELS = (-0.5, 0.0, 0.5)


def place(i):
    """Sample i (1 to 27) on a lattice of three by three by three."""
    n = i - 1
    return LEVELS[n % 3], LEVELS[n // 3 % 3], LEVELS[n // 9]


async def lattice(database):
    """Thirty samples with a vector: 1 to 27 on the map with the lattice's 3D places, 28 on the map with no 3D
    place, 29 and 30 not on the map."""
    await seed(database, 30)
    await upload(range(1, 29))
    places = [
        embeddings.Coordinate3Update(sample_id=i, x3=place(i)[0], y3=place(i)[1], z3=place(i)[2]) for i in range(1, 28)
    ]
    await embeddings.upload_coordinates3(1, 'clip', places, USER)


def region(*cuts, **more):
    return {'field': 'clip', 'operator': OPERATOR, 'value': [{'matrix': m, 'polygon': p} for m, p in cuts], **more}


async def found(database, node):
    args: list = [1]
    sql, _ = datasets.parse_filter_node(node, args, 2, None, None, 1)
    return {row['id'] for row in await database.fetch(f'SELECT id FROM samples WHERE dataset_id = $1 AND {sql}', *args)}


def where(test):
    return {i for i in range(1, 28) if test(*place(i))}


def test_one_lasso_takes_every_point_inside_its_outline_whatever_its_depth(registry_database, monkeypatch):
    monkeypatch.setattr(embeddings, 'require_free_space', lambda *_, **__: _nothing())

    async def scenario(database):
        await lattice(database)
        assert await found(database, region((FRONT, RIGHT_THIRD))) == where(lambda x, y, z: x == 0.5)
        assert len(await found(database, region((FRONT, RIGHT_THIRD)))) == 9
        # An outline over the whole screen: every point with a 3D place, and no sample without one (28 is on the map
        # with none, 29 and 30 are not on the map).
        assert await found(database, region((FRONT, WHOLE))) == set(range(1, 28))
        # The id of the 3D layout it was drawn on rides along and selects nothing by itself.
        assert await found(
            database,
            region((FRONT, RIGHT_THIRD), layout3_id='0b9c0a53-6c5e-4f8e-9d2a-0a1b2c3d4e5f'),
        ) == where(
            lambda x, y, z: x == 0.5,
        )

    registry_database(scenario)


def test_each_further_lasso_narrows_the_region(registry_database, monkeypatch):
    monkeypatch.setattr(embeddings, 'require_free_space', lambda *_, **__: _nothing())

    async def scenario(database):
        await lattice(database)
        # From the front the right third, then from the side the right third (the places with z = 0.5): a column of 3.
        both = await found(database, region((FRONT, RIGHT_THIRD), (SIDE, RIGHT_THIRD)))
        assert both == where(lambda x, y, z: x == 0.5 and z == 0.5) and len(both) == 3
        # A third from the front again, the top third: one point.
        top = [[-1, 0.25], [1, 0.25], [1, 1], [-1, 1]]
        assert await found(database, region((FRONT, RIGHT_THIRD), (SIDE, RIGHT_THIRD), (FRONT, top))) == where(
            lambda x, y, z: (x, y, z) == (0.5, 0.5, 0.5),
        )
        # Lassos that share no point: nothing.
        left = [[-1, -1], [-0.25, -1], [-0.25, 1], [-1, 1]]
        assert await found(database, region((FRONT, RIGHT_THIRD), (FRONT, left))) == set()

    registry_database(scenario)


def test_a_point_is_taken_only_where_the_view_draws_it(registry_database, monkeypatch):
    monkeypatch.setattr(embeddings, 'require_free_space', lambda *_, **__: _nothing())

    async def scenario(database):
        await lattice(database)
        # A view with perspective: the screen place is the place divided by its distance, z + 2. The outline holds
        # screen x above 0.22: of the places with x = 0.5, those at distance 1.5 (0.33) and 2 (0.25), not 2.5 (0.2).
        perspective = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 1, 0, 0, 0, 2]
        near_right = [[0.22, -1], [1, -1], [1, 1], [0.22, 1]]
        assert await found(database, region((perspective, near_right))) == where(lambda x, y, z: x == 0.5 and z <= 0)
        # Behind the camera (distance z - 0.25 is not above 0 for z = -0.5 and 0): not taken, though the division
        # would put some of them inside the outline.
        behind = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 1, 0, 0, 0, -0.25]
        assert await found(database, region((behind, WHOLE))) == where(
            lambda x, y, z: z == 0.5 and abs(x) <= 0.25 and abs(y) <= 0.25,
        )
        # Nearer than the near plane or farther than the far one (depth 3 z outside -1 to 1): not drawn, not taken.
        shallow = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 3, 0, 0, 0, 0, 1]
        assert await found(database, region((shallow, WHOLE))) == where(lambda x, y, z: z == 0)

    registry_database(scenario)


def test_not_a_region_shows_the_other_points_of_the_3d_layout(registry_database, monkeypatch):
    """The rule for a NOT (backend/negation.py): a row that has a value for what is compared, here a place in the
    field's 3D layout, and is not shown by the test."""
    monkeypatch.setattr(embeddings, 'require_free_space', lambda *_, **__: _nothing())

    async def scenario(database):
        await lattice(database)
        inside = region((FRONT, RIGHT_THIRD))
        others = await found(database, {'logic': 'NOT', 'filters': [inside]})
        assert others == where(lambda x, y, z: x != 0.5) and len(others) == 18  # not 28, 29 or 30
        # With another test beside it in the NOT: a row needs a 3D place and the other field's value.
        await database.execute(
            "UPDATE samples SET metadata = jsonb_build_object('kind', 'a') WHERE id IN (1, 2, 3, 28)",
        )
        both = {
            'logic': 'NOT',
            'filters': [{'logic': 'AND', 'filters': [inside, {'field': 'kind', 'operator': '=', 'value': 'a'}]}],
        }
        assert await found(database, both) == {1, 2}  # 3 is inside and 'a'; 28 has no 3D place

    registry_database(scenario)


def winding(outline, u, v):
    """How many times the outline goes around (u, v): the rule the server's test and the page's insideCuts follow."""
    turns = 0
    for (u1, v1), (u2, v2) in zip(outline, [*outline[1:], outline[0]]):
        side = (u2 - u1) * (v - v1) - (u - u1) * (v2 - v1)
        if v1 <= v < v2 and side > 0:
            turns += 1
        elif v2 <= v < v1 and side < 0:
            turns -= 1
    return turns


def test_a_lasso_that_crosses_itself_takes_everything_its_stroke_goes_around(registry_database, monkeypatch):
    # A five-pointed star drawn in one stroke: the stroke goes around its middle twice. Counting crossings (odd
    # means inside) would leave the middle out; the server counts windings, and so does the page (insideCuts, with
    # this star in frontend/tests/scatter-camera.test.cjs).
    star = [[0.9 * math.cos(math.radians(90 + 144 * i)), 0.9 * math.sin(math.radians(90 + 144 * i))] for i in range(5)]
    assert winding(star, 0, 0) == 2

    async def scenario(database):
        monkeypatch.setattr(embeddings, 'db', database)
        await lattice(database)
        taken = await found(database, region((FRONT, star)))
        assert taken == where(lambda x, y, z: winding(star, x, y) != 0)
        middle = where(lambda x, y, z: (x, y) == (0.0, 0.0))
        assert len(middle) == 3 and middle <= taken  # the three samples behind one another at the star's middle
        assert 0 < len(taken) < 27  # and the star leaves some of the lattice out

    registry_database(scenario)


def test_a_region_that_is_not_one_is_refused_or_takes_nothing(registry_database):
    async def scenario(database):
        await seed(database, 3)
        # No cut: it compares nothing and takes nothing.
        assert await found(database, {'field': 'clip', 'operator': OPERATOR, 'value': []}) == set()
        assert await found(database, {'field': 'clip', 'operator': OPERATOR, 'value': None}) == set()
        refused = [
            region((FRONT[:15], WHOLE)),  # a matrix of fifteen numbers
            region((FRONT[:15] + ['1'], WHOLE)),  # a text in it
            region((FRONT[:15] + [float('inf')], WHOLE)),  # not a finite number
            region((FRONT, WHOLE[:2])),  # an outline of two points
            region((FRONT, [[0, 0], [1, 0], [1, 'a']])),  # a text in it
            region((FRONT, [[0, 0], [1, 0], [float('nan'), 1]])),
            # An outline that is back at its start after two points goes around nothing: a click that slipped.
            region((FRONT, [[0, 0], [0.5, 0.5], [0, 0]])),
            region((FRONT, [[0, 0], [0, 0], [0, 0]])),
            # A whole number too large to be a float, in the matrix and in the outline.
            region((FRONT[:15] + [10**400], WHOLE)),
            region((FRONT, [[0, 0], [1, 0], [10**400, 1]])),
            {'field': 'clip', 'operator': OPERATOR, 'value': [WHOLE]},  # a cut that is not one
            {'field': 'clip', 'operator': OPERATOR, 'value': 'everything'},
            region((FRONT, WHOLE), layout3_id=7),  # a layout id that is no text
            {**region((FRONT, WHOLE)), 'field': 'clip_patch_2x2_r0c0'},  # one tile of a patch scale
        ]
        for node in refused:
            with pytest.raises(HTTPException) as error:
                await found(database, node)
            assert error.value.status_code == 400, node

    registry_database(scenario)


async def _nothing():
    return None


def test_a_region_drawn_on_an_earlier_3d_layout_is_stale_and_one_drawn_on_this_one_is_not(
    registry_database,
    monkeypatch,
):
    """As a lasso records the 2D layout it was drawn on, a region records the 3D layout's id (`layout3_id`). The app
    warns on its chip and the server refuses a bulk delete by it (backend/stale_lassos.py) once the 3D layout was made
    again; a new 2D layout does not make it stale, nor a new 3D layout a 2D lasso."""
    monkeypatch.setattr(embeddings, 'require_free_space', lambda *_, **__: _nothing())
    monkeypatch.setattr(datasets, 'get_optional_user', lambda *_: _nothing())
    monkeypatch.setattr(datasets, 'check_dataset_access', lambda *_: _nothing())

    async def scenario(database):
        await lattice(database)
        await upload(range(1, 29), shift=1)  # laid out again in 2D: the map has a 2D layout id from here on
        ids = "SELECT layout_id::text, layout3_id::text FROM embedding_layouts WHERE field_name = 'clip'"
        flat, space = await database.fetchrow(ids)
        assert flat is not None and space is not None
        drawn = region((FRONT, WHOLE), layout3_id=space)
        lasso = {'field': 'clip', 'operator': 'embedding_polygon', 'value': [[0, 0], [9, 0], [9, 9]], 'layout_id': flat}
        both = {'logic': 'AND', 'filters': [lasso, {'logic': 'NOT', 'filters': [drawn]}]}
        assert await stale_lassos.stale_maps(database, 1, both) == []
        # The dataset's answer names each map's 3D layout beside its 2D one, for the app's own comparison.
        answer = await datasets.get_dataset(1, request=None)  # type: ignore[arg-type]
        assert answer['map_layouts'] == {'clip': flat} and answer['map_layouts3'] == {'clip': space}

        # The 2D map laid out again: the lasso is stale, the region is not.
        await upload(range(1, 29), shift=5)
        assert await stale_lassos.stale_maps(database, 1, {'logic': 'AND', 'filters': [drawn]}) == []
        assert await stale_lassos.stale_maps(database, 1, lasso) == ['clip']
        # The 3D layout made again (a point's place moved): the region is stale, wherever it sits in the filter.
        moved = [embeddings.Coordinate3Update(sample_id=1, x3=9, y3=9, z3=9)]
        await embeddings.upload_coordinates3(1, 'clip', moved, USER)
        assert (await database.fetchrow(ids))[1] != space
        assert await stale_lassos.stale_maps(database, 1, {'logic': 'NOT', 'filters': [drawn]}) == ['clip']
        # One drawn without an id counts as drawn on an earlier layout, as a lasso does; one drawn on this layout not.
        assert await stale_lassos.stale_maps(database, 1, region((FRONT, WHOLE))) == ['clip']
        now = (await database.fetchrow(ids))[1]
        assert await stale_lassos.stale_maps(database, 1, region((FRONT, WHOLE), layout3_id=now)) == []

    registry_database(scenario)


def test_the_assistant_names_a_region_by_what_it_is():
    stage = {'type': 'filter', 'description': 'anything a saved view kept', 'filter': region((FRONT, WHOLE))}
    assert dict(finding._NO_TEXT_FORM)['embedding_region_3d'] == 'a region of the 3D embedding layout'
    assert stage['filter']['operator'] in dict(finding._NO_TEXT_FORM)


def test_a_scale_s_tiles_are_matched_by_their_names_with_a_pattern_beside_them_for_the_planner():
    """The names decide which points are the scale's: a pattern alone would give `clip_patch_1x1` the tiles of
    `clip_patch_1x16` (its `_` stands for any letter). The pattern beside them is for the planner. Statistics that have
    not seen the names take `= ANY(names)` for one row of the table: a region's count, its page and a bulk job's unit
    were then stopped at 20 seconds for 10,000 images of 4x4 beside a dataset of 200,000, and took 0.15 seconds at
    most with the pattern (the measurement is in the pull request). COALESCE keeps the names out of the guess."""
    args: list = ['the dataset']
    assert datasets._region_field_match('clip_patch_2x2', args, 2) == (
        'ep.field_name LIKE $2 AND COALESCE(ep.field_name = ANY($3::text[]), FALSE)',
        4,
    )
    tiles = ['clip_patch_2x2_r0c0', 'clip_patch_2x2_r0c1', 'clip_patch_2x2_r1c0', 'clip_patch_2x2_r1c1']
    assert args == ['the dataset', 'clip_patch_2x2_%', tiles]
    # /select-region reads the points themselves, under another name for the row.
    assert datasets._region_field_match('clip_patch_2x2', [], 1, 'e')[0] == (
        'e.field_name LIKE $1 AND COALESCE(e.field_name = ANY($2::text[]), FALSE)'
    )
    # A whole-image field has one name and no pattern.
    args = []
    assert datasets._region_field_match('clip', args, 5) == ('ep.field_name = $5', 6)
    assert args == ['clip']
