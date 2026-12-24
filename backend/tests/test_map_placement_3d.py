"""A new sample is placed in its map's 3D layout as it is on the 2D map: from its nearest mapped neighbours, by the
same rule, in the same job and the same write. A map with no 3D layout gets none, and neither does a sample none of
whose neighbours has a 3D place."""

import os

import numpy as np
import pytest

from backend import map_placement
from backend.tests import test_field_registry_postgres
from backend.tests.test_map_placement import add_samples, free_space, group_of, placer, run_to_end  # noqa: F401
from backend.tests.test_map_refit import FIELD, assert_ranks_exact, map_points

registry_database = test_field_registry_postgres.registry_database
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Disposable PostgreSQL required')
# The 3D layout of the tests: a point's 2D place, and its group's own depth.
DEPTH = {'A': 50.0, 'B': -50.0}


async def a_map(database, n=200):
    """n samples in two groups on a 2D map made by a full layout (no re-fit state): each where the fake fit of the
    placement tests would put it."""
    ids = list(range(1, n + 1))
    await add_samples(database, ids, ['A' if i % 2 else 'B' for i in ids])
    await database.execute(
        """INSERT INTO embedding_coordinates(sample_id,field_name,x,y)
           SELECT e.sample_id, e.field_name, 1000 + (e.vector::real[])[1], (e.vector::real[])[2]
           FROM embeddings e WHERE e.field_name = $1""",
        FIELD,
    )
    await database.execute('SELECT recompute_viz_rank(1,$1,TRUE)', FIELD)
    return ids


async def a_3d_layout(database, where='TRUE'):
    """Give the map's points (those `where` holds for) their 3D places, and the map its 3D layout's id."""
    await database.execute(
        f"""UPDATE embedding_coordinates
            SET x3 = x, y3 = y, z3 = CASE WHEN sample_id % 2 = 1 THEN $2::float8 ELSE $3::float8 END
            WHERE field_name = $1 AND {where}""",
        FIELD,
        DEPTH['A'],
        DEPTH['B'],
    )
    return await database.fetchval('SELECT bump_map_layout3(1, $1)', FIELD)


async def places(database, ids):
    rows = await database.fetch(
        'SELECT sample_id, x, y, x3, y3, z3 FROM embedding_coordinates '
        'WHERE field_name = $1 AND sample_id = ANY($2::int[])',
        FIELD,
        ids,
    )
    return {row['sample_id']: tuple(row)[1:] for row in rows}


def test_place_takes_the_neighbours_places_in_as_many_dimensions_as_they_have():
    flat = np.array([[0.0, 0.0], [2.0, 0.0], [0.0, 2.0]])
    space = np.array([[0.0, 0.0, 10.0], [2.0, 0.0, 10.0], [0.0, 2.0, 13.0]])
    distances = np.array([0.1, 0.1, 0.1])
    assert map_placement.place(flat, distances).shape == (2,)
    spot = map_placement.place(space, distances)
    assert spot.shape == (3,)
    assert np.allclose(spot, [2 / 3, 2 / 3, 11.0])  # none is far from the others: the mean of all three


def test_a_new_sample_is_placed_in_the_maps_3d_layout_too(registry_database, free_space):  # noqa: F811
    async def scenario(database):
        await a_map(database)
        layout3 = await a_3d_layout(database)

        await add_samples(database, [1001, 1002], ['A', 'B'], seed=1)
        [job] = await map_placement.schedule_placements(database.pool)
        assert (await run_to_end(database, await placer(database), job))['result']['placed'] == 2

        placed = await places(database, [1001, 1002])
        # On the 2D map with its group, as before, and in the 3D layout where its neighbours are: their own depth.
        assert (group_of(*placed[1001][:2]), group_of(*placed[1002][:2])) == ('A', 'B')
        assert placed[1001][4] == pytest.approx(DEPTH['A']) and placed[1002][4] == pytest.approx(DEPTH['B'])
        # The layout here has each point's 3D x and y at its 2D ones, and the rule is the same in both: so are these.
        for sample_id in (1001, 1002):
            x, y, x3, y3, _ = placed[sample_id]
            assert (x3, y3) == pytest.approx((x, y))
        # The rank rows have them (the scatter reads the map from there), and placing is no new layout.
        ranked = await database.fetch(
            'SELECT sample_id, x3, y3, z3 FROM embedding_viz_rank WHERE field_name = $1 AND sample_id = ANY($2::int[])',
            FIELD,
            [1001, 1002],
        )
        assert {row['sample_id']: row['z3'] for row in ranked} == {1001: DEPTH['A'], 1002: DEPTH['B']}
        assert (
            await database.fetchval('SELECT layout3_id FROM embedding_layouts WHERE field_name = $1', FIELD) == layout3
        )
        await assert_ranks_exact(database)
        assert set(await map_points(database)) >= {1001, 1002}

    registry_database(scenario)


def test_a_map_with_no_3d_layout_gets_none_for_its_new_samples(registry_database, free_space):  # noqa: F811
    async def scenario(database):
        await a_map(database)
        await add_samples(database, [1001, 1002], ['A', 'B'], seed=1)
        [job] = await map_placement.schedule_placements(database.pool)
        assert (await run_to_end(database, await placer(database), job))['result']['placed'] == 2
        placed = await places(database, [1001, 1002])
        assert group_of(*placed[1001][:2]) == 'A' and group_of(*placed[1002][:2]) == 'B'
        assert placed[1001][2:] == (None, None, None) and placed[1002][2:] == (None, None, None)

    registry_database(scenario)


def test_only_neighbours_with_a_3d_place_place_a_sample_in_3d(registry_database, free_space):  # noqa: F811
    async def scenario(database):
        await a_map(database)
        # A 3D layout of group A alone (the odd ids): a new sample of group B has no neighbour in it.
        await a_3d_layout(database, where='sample_id % 2 = 1')

        await add_samples(database, [1001, 1002], ['A', 'B'], seed=1)
        [job] = await map_placement.schedule_placements(database.pool)
        assert (await run_to_end(database, await placer(database), job))['result']['placed'] == 2
        placed = await places(database, [1001, 1002])
        assert placed[1001][4] == pytest.approx(DEPTH['A'])
        # Placed on the 2D map all the same, with no 3D place: the panel counts it as not in the 3D layout.
        assert group_of(*placed[1002][:2]) == 'B' and placed[1002][2:] == (None, None, None)

    registry_database(scenario)
