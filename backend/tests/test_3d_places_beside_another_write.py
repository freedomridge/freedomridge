"""3D places stored while another write of the same rows commits: none is lost.

The store finds each sample's row by its key and locks it. A row another transaction wrote meanwhile is, once that
commits, a new version of the row: a write that went by the address it had found would miss it without an error. A
patch tile's writers are not kept apart by a lock of their own, so two of them can meet like this (a scale fitted in
2D and in 3D side by side)."""

import asyncio
import os

import pytest

from backend.coordinates import SAVE_COORDINATES_3D
from backend.tests import test_field_registry_postgres
from backend.tests.test_layout_coordinates import seed

registry_database = test_field_registry_postgres.registry_database
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Disposable PostgreSQL required')
TILE = 'clip_patch_2x2_r0c0'
OTHER_WRITES = {
    'a 2D write': 'UPDATE embedding_coordinates SET x = x + 1 WHERE field_name = $1 AND sample_id <= 50',
    'a 3D write': 'UPDATE embedding_coordinates SET x3 = 7, y3 = 7, z3 = 7 WHERE field_name = $1 AND sample_id <= 50',
}


@pytest.mark.parametrize('other', OTHER_WRITES.values(), ids=OTHER_WRITES.keys())
def test_every_3d_place_is_stored_when_another_write_of_the_same_rows_commits_meanwhile(registry_database, other):
    async def scenario(db):
        await seed(db, 100, field=TILE)
        await db.execute(
            'INSERT INTO embedding_coordinates(sample_id, field_name, x, y, dataset_id, x3, y3, z3) '
            'SELECT i, $1, i, i / 3.0, 1, 0, 0, 0 FROM generate_series(1, 100) i',  # no place below is (0, 0, 0)
            TILE,
        )
        ids = list(range(1, 101))
        places = [[float(i) for i in ids], [float(i % 7) for i in ids], [float(i % 5) for i in ids]]
        async with db.pool.acquire() as first, db.pool.acquire() as second:
            held = first.transaction()
            await held.start()
            await first.execute(other, TILE)
            storing = asyncio.create_task(second.fetchrow(SAVE_COORDINATES_3D, ids, *places, 1, TILE, [TILE]))
            waiting = "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND pid <> pg_backend_pid()"
            async with asyncio.timeout(60):
                while not await db.fetchval(waiting):
                    await asyncio.sleep(0.05)
            await held.commit()
            saved = await storing
        assert (saved['given'], saved['on_map'], saved['written']) == (100, 100, 100)
        assert saved['moved'] is True and saved['added'] is False and saved['had_layout'] is True
        stored = await db.fetch('SELECT sample_id, x3, y3, z3 FROM embedding_coordinates WHERE field_name = $1', TILE)
        assert {r['sample_id']: (r['x3'], r['y3'], r['z3']) for r in stored} == {
            i: (float(i), float(i % 7), float(i % 5)) for i in ids
        }

    registry_database(scenario)
