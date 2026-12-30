"""The store of 3D places reads the rows of the samples it is given, whatever PostgreSQL knows of the map.

The statement used to join the samples given to the map's rows. With no statistics of the map's field (a table never
analysed: a first map; or a field added since the last ANALYZE, which autovacuum leaves so until a tenth of the table
has changed) the planner expected one row for the field and began at the map, reading all of it, or all of it once
for each sample given: seconds to minutes for a request that takes a tenth of a second. Asked of the rows the
statement reads, not of the time it takes."""

import json
import os

import pytest

from backend.coordinates import SAVE_COORDINATES_3D
from backend.tests import test_field_registry_postgres
from backend.tests.test_layout_coordinates import seed

registry_database = test_field_registry_postgres.registry_database
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Disposable PostgreSQL required')
# The map has a 3D layout already: for a map's first one a request still reads the map once, to know that it has
# none (the statement's `had_layout`), as it did before.
ON_MAP, GIVEN = 20_000, 200
TILES = [f'clip_patch_2x2_r{row}c{column}' for row in range(2) for column in range(2)]
PLACE = (
    'INSERT INTO embedding_coordinates(sample_id, field_name, x, y, dataset_id, x3, y3, z3) '
    'SELECT i, $1, i, i / 3.0, 1, 0, 0, 0 FROM generate_series(1, $2::int) i'
)


def rows_read_of_the_map(node) -> int:
    """The rows of embedding_coordinates that the plan's scans read or threw away, in all their loops. Its scans only:
    the node that writes names the table too, and its rows are the ones written."""
    own = 0
    if node.get('Relation Name') == 'embedding_coordinates' and node['Node Type'].endswith('Scan'):
        own = (node['Actual Rows'] + node.get('Rows Removed by Filter', 0)) * node['Actual Loops']
    return own + sum(rows_read_of_the_map(child) for child in node.get('Plans', []))


@pytest.mark.parametrize(
    'known',
    ['a table never analysed', 'a field added since the last ANALYZE', 'a tile of a patch scale, never analysed'],
)
def test_the_store_reads_the_given_samples_rows_and_not_the_map(registry_database, known):
    async def scenario(db):
        await db.execute('ALTER TABLE embedding_coordinates SET (autovacuum_enabled = false)')
        field = TILES[0] if 'tile' in known else 'clip'
        fields = TILES if 'tile' in known else [field]  # the map's fields: a tile's map is its scale's
        await seed(db, ON_MAP, field=field)
        async with db.pool.acquire() as connection:
            await connection.execute('SET statement_timeout = 0')
            await connection.execute(PLACE, field, ON_MAP)
            if known == 'a field added since the last ANALYZE':
                await connection.execute('ANALYZE embedding_coordinates')
                field = 'dino'
                fields = [field]
                await seed(db, ON_MAP, field=field)
                await connection.execute(PLACE, field, ON_MAP)
            ids = list(range(1, GIVEN + 1))
            places = [[float(i) for i in ids], [float(i % 7 + 1) for i in ids], [float(i % 5 + 1) for i in ids]]
            store = connection.transaction()
            await store.start()
            explained = await connection.fetchval(
                'EXPLAIN (ANALYZE, FORMAT JSON) ' + SAVE_COORDINATES_3D,
                ids,
                *places,
                1,
                field,
                fields,
            )
            stored = await connection.fetchval(
                'SELECT count(*) FROM embedding_coordinates WHERE field_name = $1 AND x3 = sample_id',
                field,
            )
            await store.rollback()
        plan = (json.loads(explained) if isinstance(explained, str) else explained)[0]['Plan']
        assert stored == GIVEN
        # One look-up a sample given, and room for as many again: far from the map's 20,000.
        assert rows_read_of_the_map(plan) <= 2 * GIVEN

    registry_database(scenario)
