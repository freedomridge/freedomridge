"""A lasso's outline is read alike wherever it is tested: on the page, by the region endpoint and by the filter.

Inside is what the stroke goes around, however often: the winding rule, which is how the database's ST_Contains reads
a ring that crosses itself. Counting crossings instead (odd means inside) leaves out the middle of a star drawn in one
stroke, so the panel's count and the applied filter differed. An outline that goes around nothing (back at its start
after two points, as a Shift+Click that slips by a pixel makes) selects nothing; it was a server error."""

import math
import os

import pytest

from backend.routers import datasets, embeddings
from backend.tests import test_field_registry_postgres
from backend.tests.test_layout_coordinates import USER, seed

registry_database = test_field_registry_postgres.registry_database
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Disposable PostgreSQL required')

LEVELS = (-0.6, -0.3, 0.0, 0.3, 0.6)
# A five-pointed star drawn in one stroke: the stroke goes around its middle twice.
STAR = [[0.9 * math.cos(math.radians(90 + 144 * i)), 0.9 * math.sin(math.radians(90 + 144 * i))] for i in range(5)]


def place(i):
    """Sample i (1 to 25) on a lattice of five by five."""
    return LEVELS[(i - 1) % 5], LEVELS[(i - 1) // 5]


def winding(outline, x, y):
    """How many times the outline goes around (x, y)."""
    turns = 0
    for (x1, y1), (x2, y2) in zip(outline, [*outline[1:], outline[0]]):
        side = (x2 - x1) * (y - y1) - (x - x1) * (y2 - y1)
        if y1 <= y < y2 and side > 0:
            turns += 1
        elif y2 <= y < y1 and side < 0:
            turns -= 1
    return turns


async def lattice(database):
    """Twenty-seven samples with a vector: 1 to 25 on the map's lattice, 26 and 27 not on the map."""
    await seed(database, 27)
    await embeddings.upload_coordinates(
        1,
        'clip',
        [embeddings.CoordinateUpdate(sample_id=i, x=place(i)[0], y=place(i)[1]) for i in range(1, 26)],
        USER,
    )


async def found(database, operator, outline):
    args: list = [1]
    node = {'field': 'clip', 'operator': operator, 'value': outline}
    sql, _ = datasets.parse_filter_node(node, args, 2, None, None, 1)
    return {row['id'] for row in await database.fetch(f'SELECT id FROM samples WHERE dataset_id = $1 AND {sql}', *args)}


def test_a_lasso_that_crosses_itself_takes_everything_its_stroke_goes_around(registry_database, monkeypatch):
    assert winding(STAR, 0, 0) == 2
    around = {i for i in range(1, 26) if winding(STAR, *place(i)) != 0}
    middle = 13
    assert place(middle) == (0.0, 0.0) and middle in around and 0 < len(around) < 25

    async def scenario(database):
        monkeypatch.setattr(embeddings, 'db', database)
        await lattice(database)
        # The filter, the region endpoint (what a patch map's lasso asks), and the filter's NOT: one reading.
        assert await found(database, 'embedding_polygon', STAR) == around
        assert await found(database, 'embedding_polygon_exclude', STAR) == set(range(1, 26)) - around
        region = await embeddings.select_region(1, embeddings.RegionSelectRequest(field='clip', polygon=STAR))
        assert region['total'] == len(around)

    registry_database(scenario)


def test_an_outline_that_goes_around_nothing_selects_nothing(registry_database, monkeypatch):
    async def scenario(database):
        monkeypatch.setattr(embeddings, 'db', database)
        await lattice(database)
        p, q = [0.0, 0.0], [0.3, 0.3]
        # Back at its start after two points, one place only, or a line gone over twice: nothing is inside, and its
        # NOT is every sample with a point on the map (the one rule of backend/negation.py), as for any outline.
        for outline in ([p, q, p], [p, p, p], [p, q, p, q, p]):
            assert await found(database, 'embedding_polygon', outline) == set(), outline
            assert await found(database, 'embedding_polygon_exclude', outline) == set(range(1, 26)), outline
            region = await embeddings.select_region(1, embeddings.RegionSelectRequest(field='clip', polygon=outline))
            assert region['total'] == 0, outline

    registry_database(scenario)
