"""A lasso on a patch map is answered from the map's points. Written from the piece's contract and from what the
release before it does, not from its code.

On a patch map (`clip_patch_4x4`) an image has a point for each of its tiles. Where such a map stands alone in a small
installation the release before compares every image with every point inside the lasso: 202 million pairs to count the
10,000 images of a 4x4 map in a lasso around a quarter of it. The rules here, by their numbers in the contract:

2. The count compares no more than a small multiple of the points inside.
5. On a map the statistics have seen, whether its points lie anywhere or run with the ids, with narrow rows or wide,
   and whichever rows ANALYZE took: no request compares images with points in a square, by any lasso, in any form of
   the filter; what it reads in rows and in blocks is bounded by the map's points and its own dataset's images; and a
   lasso around a few points touches no more blocks than it did.
Beside a larger dataset whose images have the lower ids every request reads some of that one's too, as the release
before does: pins, by what that release reads there. What another piece is to mend is run and printed, and expected to
fail: the page of an exclude form there, which walks over the other dataset, and a dataset the statistics have not seen.

Nothing is timed. What is counted, for each statement a request sends with the lasso's outline in it, comes from
EXPLAIN (ANALYZE, BUFFERS) of that very statement, sent again with its parameters:
- pairs: the rows a join put side by side and tested, kept or not ("Rows Removed by Join Filter" and the join's own);
- rows: the rows the scans of tables and indexes went through, kept or not, in every one of their loops;
- blocks: the shared blocks it touched, hit or read. A scan of an index counts as rows only the entries it returns, so a
  look that goes through much of the index and returns little shows in its blocks alone.
A bulk job's reads are the server's own counters of the points' table (pg_stat_user_tables, pg_statio_user_tables).

How the state is placed, so that neither the machine nor autovacuum decides it:
- Autovacuum is off for both tables from their first row. Once a map is in, the test runs VACUUM (ANALYZE) on both, as
  autovacuum would have: a dataset is "seen" when that was after it came, "not seen" when it was before.
- A sample has a short path and one metadata key, some 150 bytes in all, or in a map with wide rows 820, about ten
  samples a page; a point has its two coordinates. Which way the planner goes hangs on the tables' sizes in pages too:
  that the release before is square on one of these maps is shown for this filling, not for any.
- The points lie where md5 puts them, the same in every run. They are written without their vectors, with the triggers
  and the keys off for that transaction, as nothing here reads a vector.
No outcome hangs on a clock: the limits of time only end what hangs, and a test they end says STOPPED and is no ceiling
missed. A statement the server ends with an error (a parallel hash join that finds too little shared memory, say: a test
database's container has 64 MB) fails its test with that error, also where a failure is expected: it is never taken for
a reading."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable, Iterator, NamedTuple

import asyncpg
import pytest

from backend import job_queue
from backend.database import PLANNING, init_connection
from backend.request_limits import RequestConnection, RequestPool
from backend.routers import datasets, embeddings
from backend.tests import test_bulk_jobs
from backend.tests import test_field_registry_postgres as registry_helpers

registry_database = registry_helpers.registry_database
USER = registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
SESSIONS = 2
# The clocks, which only end what hangs. On the release before the slowest statement here takes half a minute; where
# nothing is square the longest test takes as much, filling its tables included.
STATEMENT_MINUTES, TEST_MINUTES = 5, 10

Node = dict[str, Any]


# --- The maps ---


class Map(NamedTuple):
    """A patch map of dataset 1. `beside`: the images of another dataset, there before it, with a whole-image map or
    with a patch map of the same name (`same_name`); their ids are the lower ones. `seen`: the statistics were taken
    after dataset 1 came."""

    side: int  # tiles a side
    images: int
    beside: int = 0
    same_name: bool = False
    seen: bool = True
    # The other dataset's points lie in a corner of their own, apart from all of dataset 1's.
    apart: bool = False
    # The two were uploaded in turns, a hundred of dataset 1 and then a thousand of the other: these lie between dataset
    # 1's first image and its last.
    in_turns: bool = False
    # The points run with the ids, from the left of the map to its right, as images uploaded together lie together;
    # otherwise every tile lies anywhere.
    in_order: bool = False
    # Rows about as wide as real ones: some 700 bytes of metadata, ten samples a page. Otherwise one short key.
    wide: bool = False

    @property
    def field(self) -> str:
        return f'clip_patch_{self.side}x{self.side}'

    @property
    def tiles(self) -> list[str]:
        return [f'{self.field}_r{row}c{column}' for row in range(self.side) for column in range(self.side)]

    @property
    def points(self) -> int:
        return self.images * self.side**2

    @property
    def once(self) -> int:
        """The rows of one reading of the map's points and of its own dataset's images."""
        return self.points + self.images

    @property
    def before(self) -> int:
        """The images of the other dataset whose ids come before the first of dataset 1's."""
        return self.beside - 10 * self.images if self.in_turns else self.beside

    def __str__(self) -> str:
        words = [f'{self.images} images {self.side}x{self.side}']
        if self.in_order:
            words.append('in the order of their ids')
        if self.beside:
            words.append(f'beside {self.beside} {"on a map of the same name" if self.same_name else "on another map"}')
        if self.in_turns:
            words.append('in turns')
        if self.apart:
            words.append('whose points lie apart')
        return ', '.join([*words, *(['wide rows'] if self.wide else []), 'seen' if self.seen else 'not seen'])


ALONE = Map(4, 10_000)
ALONE_8X8 = Map(8, 5_000)
ALONE_LARGER = Map(4, 41_620)
ALONE_WIDE = Map(4, 10_000, wide=True)
IN_ORDER = Map(4, 10_000, in_order=True)
IN_ORDER_WIDE = Map(4, 10_000, in_order=True, wide=True)
IN_ORDER_LARGER = Map(4, 41_620, in_order=True)
IN_ORDER_LARGER_WIDE = Map(4, 41_620, in_order=True, wide=True)
IN_ORDER_8X8 = Map(8, 10_000, in_order=True)
IN_ORDER_8X8_WIDE = Map(8, 10_000, in_order=True, wide=True)
BESIDE_SEEN = Map(4, 10_000, beside=200_000)
BESIDE_NOT_SEEN = Map(4, 10_000, beside=200_000, seen=False)
NAME_SEEN = Map(4, 10_000, beside=40_000, same_name=True, seen=False)
NOWHERE_SEEN = Map(4, 10_000, beside=20_000, apart=True, seen=False)
IN_TURNS = Map(4, 10_000, beside=100_000, in_turns=True, wide=True)

# A number from 0 to 1 made of the point's name: the same in every run and on every machine.
CHANCE = "(('x' || substr(md5(id || field), {at}, 8))::bit(32)::bigint / 4294967296.0)::float8"
ANYWHERE = f'{CHANCE.format(at=1)} * 100, {CHANCE.format(at=9)} * 100'
APART = f'{CHANCE.format(at=1)} * 5 + 200, {CHANCE.format(at=9)} * 5 + 200'


@asynccontextmanager
async def filling(database) -> AsyncIterator[Any]:
    async with registry_helpers.bulk_setup(database) as connection:
        await connection.execute('SET LOCAL session_replication_role = replica')
        yield connection


async def add_images(database, there: Map, first: int, last: int, dataset: str) -> None:
    """Samples with these ids, in their order, each of the dataset this SQL says of the id `i`."""
    note = ", 'note', repeat(md5(i::text), 20)" if there.wide else ''
    async with filling(database) as connection:
        await connection.execute(
            f"""INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
                SELECT i, {dataset}, 's3://map/' || i, 'image', jsonb_build_object('n', i % 10{note})
                  FROM generate_series({first}, {last}) i""",
        )


async def add_points(database, dataset: int, fields: list[str], spot: str = ANYWHERE) -> None:
    async with filling(database) as connection:
        await connection.execute(
            f"""INSERT INTO embedding_coordinates (dataset_id, sample_id, field_name, x, y)
                SELECT dataset_id, id, field, {spot} FROM samples, unnest($2::text[]) field
                 WHERE dataset_id = $1 ORDER BY id, field""",
            dataset,
            fields,
        )


async def take_statistics(database) -> None:
    for table in ('samples', 'embedding_coordinates'):
        await database.execute(f'VACUUM (ANALYZE) {table}')


async def place(database, there: Map) -> None:
    for table in ('samples', 'embedding_coordinates'):
        await database.execute(f'ALTER TABLE {table} SET (autovacuum_enabled = false)')
    if there.beside:
        await add_images(database, there, 1, there.before, '2')
        if not there.in_turns:
            theirs = there.tiles if there.same_name else ['clip']
            await add_points(database, 2, theirs, APART if there.apart else ANYWHERE)
        if not there.seen:
            await take_statistics(database)
    every = there.beside + there.images
    turn = f'CASE WHEN (i - {there.before + 1}) % 1100 < 100 THEN 1 ELSE 2 END' if there.in_turns else '1'
    await add_images(database, there, there.before + 1, every, turn)
    if there.in_turns:
        await add_points(database, 2, ['clip'])
    # In the order of the ids, an image's tiles lie within one hundredth of the map's width.
    along = f'(id + {CHANCE.format(at=1)} - 1) * 100 / {there.images}, {CHANCE.format(at=9)} * 100'
    await add_points(database, 1, there.tiles, along if there.in_order else ANYWHERE)
    if there.seen:
        await take_statistics(database)
    placed = await database.fetchrow(
        """SELECT count(*) FILTER (WHERE dataset_id = 1) AS images, count(*) AS every,
                  (SELECT count(*) FROM embedding_coordinates WHERE dataset_id = 1) AS points FROM samples""",
    )
    assert tuple(placed) == (there.images, every, there.points)
    # The size of the dataset as an upload leaves it, by which the grid's page may find its ids first.
    await database.execute(
        """INSERT INTO dataset_field_stats (dataset_id, field_name, field_type, sample_count)
           VALUES (1, 'n', 'number', $1)""",
        there.images,
    )


# --- The lassos, each with the same test of a point in plain SQL, so that what is inside is told without PostGIS ---

LASSOS: dict[str, tuple[list[list[float]], str]] = {
    'a few points': ([[20, 20], [21, 20], [21, 21], [20, 21]], 'x BETWEEN 20 AND 21 AND y BETWEEN 20 AND 21'),
    # Along the diagonal, one hundredth of the map in all: its box is the whole map.
    'thin': ([[0, 0], [0.5, 0], [100, 99.5], [100, 100], [99.5, 100], [0, 0.5]], 'abs(x - y) < 0.5'),
    'a quarter': ([[10, 10], [60, 10], [60, 60], [10, 60]], 'x BETWEEN 10 AND 60 AND y BETWEEN 10 AND 60'),
    'nearly all': ([[1, 1], [99, 1], [99, 99], [1, 99]], 'x BETWEEN 1 AND 99 AND y BETWEEN 1 AND 99'),
    # A strip at the right of the map: where the points run with the ids, the last tenth of the images.
    'the last uploaded': ([[90, -1], [101, -1], [101, 101], [90, 101]], 'x >= 90'),
}
ANYWHERE_ON_IT = [size for size in LASSOS if size != 'the last uploaded']


def lasso(there: Map, size: str) -> Node:
    return {'field': there.field, 'operator': 'embedding_polygon', 'value': LASSOS[size][0]}


def excluded(node: Node) -> Node:
    return {**node, 'operator': 'embedding_polygon_exclude'}


def grouped(logic: str, *filters: Node) -> Node:
    return {'logic': logic, 'filters': list(filters)}


THIRD = {'field': 'n', 'operator': '=', 'value': 3}  # a tenth of the images


async def inside(database, size: str) -> tuple[int, int]:
    """The points of dataset 1's map in the lasso, and the images they are of."""
    row = await database.fetchrow(
        f"""SELECT count(*) AS points, count(DISTINCT sample_id) AS images FROM embedding_coordinates
             WHERE dataset_id = 1 AND {LASSOS[size][1]}""",
    )
    return row['points'], row['images']


# --- What a request reads ---


class Read(NamedTuple):
    """What a statement read, or several together."""

    query: str
    pairs: int
    rows: int
    blocks: int
    joins: str

    def __str__(self) -> str:
        return f'{self.pairs:,} pairs, {self.rows:,} rows, {self.blocks:,} blocks ({self.joins}) <{self.query[:60]}>'


def nodes(plan: dict) -> Iterator[dict]:
    yield plan
    for child in plan.get('Plans', []):
        yield from nodes(child)


def counted(query: str, plan: dict) -> Read:
    pairs = rows = 0.0
    joins = []
    for node in nodes(plan):
        kept, loops = node['Actual Rows'], node['Actual Loops']
        if 'Join Type' in node:
            joins.append(f'{node["Node Type"]} {node["Join Type"]}')
        if 'Join Filter' in node:
            pairs += loops * (kept + node.get('Rows Removed by Join Filter', 0))
        # A bitmap's index scan is read again by the heap scan above it.
        if node['Node Type'].endswith('Scan') and node['Node Type'] != 'Bitmap Index Scan':
            passed_over = node.get('Rows Removed by Filter', 0) + node.get('Rows Removed by Index Recheck', 0)
            rows += loops * (kept + passed_over)
    blocks = plan['Shared Hit Blocks'] + plan['Shared Read Blocks']
    return Read(' '.join(query.split()), round(pairs), round(rows), blocks, ', '.join(joins) or 'no join')


@asynccontextmanager
async def as_the_app(database, note: Callable[[Any], None] | None = None) -> AsyncIterator[None]:
    """The database behind a pool made as the app's is (backend/database.py), so that every statement, the test's
    EXPLAINs too, is planned as the app's are. Its statements may take minutes: what is wrong with one is told by what
    it reads, not by a timeout. `note` is told each statement sent."""
    schema = await database.fetchval('SELECT current_schema()::text')

    async def ready(connection) -> None:
        await init_connection(connection)
        if note is not None:
            connection.add_query_logger(note)

    own = database.pool
    pool = await asyncpg.create_pool(
        os.environ['FRIDGE_TEST_POSTGRES_DSN'],
        min_size=1,
        max_size=SESSIONS,
        init=ready,
        connection_class=RequestConnection,
        server_settings={
            'search_path': f'{schema},public',
            'statement_timeout': f'{STATEMENT_MINUTES}min',
            **PLANNING,
        },
    )
    database.pool = RequestPool(pool)
    try:
        yield
    finally:
        await pool.close()
        database.pool = own


async def explain(database, query: str, arguments: tuple) -> dict:
    """The statement's plan with what it did, in a transaction rolled back."""
    async with database.pool.acquire() as connection:
        transaction = connection.transaction()
        await transaction.start()
        try:
            document = await connection.fetchval(
                f'EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) {query}',
                *arguments,
            )
        finally:
            await transaction.rollback()
    return (json.loads(document) if isinstance(document, str) else document)[0]['Plan']


Request = Callable[[], Awaitable[Any]]


async def read_by(database, request: Request) -> tuple[Any, list[Read]]:
    """What a request answers, and what each of its statements that hold the lasso's outline read."""
    statements: list[tuple[str, tuple]] = []

    def note(sent) -> None:
        outlined = 'POLYGON' in sent.query or any('POLYGON' in argument for argument in map(str, sent.args))
        if outlined and not sent.query.startswith('EXPLAIN'):  # an estimate reads nothing
            statements.append((sent.query, tuple(sent.args)))

    async with as_the_app(database, note):
        answer = await request()
    assert statements, 'no statement of the request holds the outline'
    return answer, [counted(sent, await explain(database, sent, arguments)) for sent, arguments in statements]


def count_of(node: Node) -> Request:
    return lambda: datasets.list_samples_post(1, datasets.SamplesRequest(filters=node, limit=0))


def page_of(node: Node) -> Request:
    """The page as the app's grid sends it: 200 rows, without the count."""
    return lambda: datasets.list_samples_post(1, datasets.SamplesRequest(filters=node, limit=200, skip_count=True))


def counted_page_of(node: Node) -> Request:
    """The page with its count, as a script asks: known to be few, its samples may be found first."""
    return lambda: datasets.list_samples_post(1, datasets.SamplesRequest(filters=node, limit=200))


def map_of(there: Map, node: Node) -> Request:
    return lambda: embeddings.get_embeddings_post(
        1,
        embeddings.EmbeddingsRequest(field=there.field, filters=node, sample_pct=1),
    )


class Stopped(Exception):
    """A clock ended a statement or a test. That says nothing of what was read: it is no ceiling missed, and no
    failure that a record (below) expects."""


async def far_from_the_clocks(database, scenario) -> None:
    try:
        async with asyncio.timeout(TEST_MINUTES * 60), as_the_app(database):
            await scenario(database)
    except (asyncpg.QueryCanceledError, TimeoutError, job_queue.QueueBusy) as error:
        clocks = f"a statement after {STATEMENT_MINUTES} minutes, the test after {TEST_MINUTES}, or the job queue's own"
        raise Stopped(f'STOPPED by a clock ({clocks}), not over a ceiling') from error


def run(registry_database, there: Map, scenario) -> None:
    async def placed(database):
        await place(database, there)
        await scenario(database)

    registry_database(lambda database: far_from_the_clocks(database, placed), pool_size=SESSIONS)


# --- The ceilings ---

SMALL = 4  # times the points inside. A lasso around a quarter: as many pairs as the map has points


def broken(there: Map, reads: list[Read], most_pairs: int, most_rows: int) -> list[str]:
    """What of a request's statements is over a ceiling: the pairs it compares, the rows it reads, or the blocks it
    touches for them, which are at most two (one of an index, one of its table) for each row of two readings of the
    map's points and of its own dataset's images. The blocks tell what the rows do not: a look into an index that goes
    through much of it and returns little."""
    most = {'pairs': most_pairs, 'rows': most_rows, 'blocks': 2 * 2 * there.once}
    return [
        f'at most {most[what]:,} {what}: {read}'
        for read in reads
        for what, found in (('pairs', read.pairs), ('rows', read.rows), ('blocks', read.blocks))
        if found > most[what]
    ]


# --- Rule 2: a small multiple of the points inside ---


@pytest.mark.parametrize('there', [ALONE, ALONE_8X8, ALONE_LARGER], ids=str)
def test_2_the_count_compares_a_small_multiple_of_the_points_inside(registry_database, there):
    """A lasso around a quarter. The release before compares 202 million pairs on the 4x4 map of 10,000 images and 200
    million on the 8x8 map of 5,000; on the larger map it compares none, and must not begin to. Neither size is at an
    edge: it plans the same for 4x4 maps of 1,000 to 22,000 images and for 8x8 maps of 500 to 8,000 (its two plans cost
    nearly the same, as the test of the outline is nearly all of both, and it takes the one that starts sooner)."""

    async def scenario(database):
        points, images = await inside(database, 'a quarter')
        assert 0.24 < points / there.points < 0.26
        answer, reads = await read_by(database, count_of(lasso(there, 'a quarter')))
        print(f'{there}, the count: {points:,} points inside, {"; ".join(map(str, reads))}')
        assert answer['total'] == images
        assert broken(there, reads, SMALL * points, 2 * there.once) == []

    run(registry_database, there, scenario)


# --- Rule 5: no square, in any form, on a map the statistics have seen ---

FORMS: dict[str, Callable[[Map, str], Request]] = {
    'the count': lambda there, size: count_of(lasso(there, size)),
    'the page': lambda there, size: page_of(lasso(there, size)),
    'the page with its count': lambda there, size: counted_page_of(lasso(there, size)),
    'the count of the exclude form': lambda there, size: count_of(excluded(lasso(there, size))),
    'the page of the exclude form': lambda there, size: page_of(excluded(lasso(there, size))),
    'the count of a NOT around it': lambda there, size: count_of(grouped('NOT', lasso(there, size))),
    'the count of an OR group': lambda there, size: count_of(grouped('OR', lasso(there, size), THIRD)),
    'the page of an OR group': lambda there, size: page_of(grouped('OR', lasso(there, size), THIRD)),
    'the count with a further filter': lambda there, size: count_of(grouped('AND', lasso(there, size), THIRD)),
    'the map': lambda there, size: map_of(there, lasso(there, size)),
    'the map of the exclude form': lambda there, size: map_of(there, excluded(lasso(there, size))),
}
PAGES = {'the page': 0, 'the page of the exclude form': 1}  # and the points an image may be asked for besides


def most_rows(there: Map, form: str) -> int:
    """The rows a statement of a request may read. The plain page, which stops after its 200: the map's points and its
    dataset's images once (for the exclude form, and one point of each image, which tells that it is on the map).
    Whatever else: twice."""
    return there.once + PAGES[form] * there.images + 200 if form in PAGES else 2 * there.once


async def over_the_ceilings(database, there: Map, size: str, forms: Iterable[str]) -> dict[str, list[str]]:
    """By form, what of the requests with this lasso is over a ceiling: the pairs of a small multiple of the points
    inside for the lasso around a quarter, of twice the map's points and its dataset's images for any other."""
    points, _ = await inside(database, size)
    most_pairs = SMALL * points if size == 'a quarter' else 2 * there.once
    over = {}
    for form in forms:
        _, reads = await read_by(database, FORMS[form](there, size))
        print(f'{there}, {form}, {size}: {points:,} points inside, {"; ".join(map(str, reads))}')
        over[f'{form}, {size}'] = broken(there, reads, most_pairs, most_rows(there, form))
    return {name: found for name, found in over.items() if found}


@pytest.mark.parametrize('there', [ALONE, ALONE_WIDE, ALONE_LARGER], ids=str)
def test_5_no_request_compares_images_with_points_in_a_square(registry_database, there):
    """Every form of every lasso, on a map whose tiles lie anywhere."""

    async def scenario(database):
        over = {}
        for size in ANYWHERE_ON_IT:
            over.update(await over_the_ceilings(database, there, size, FORMS))
        assert over == {}

    run(registry_database, there, scenario)


# Where the points run with the ids and the lasso holds the images uploaded last, a page that walks the ids passes over
# nine tenths of the dataset before it meets its first match, and a statement that takes it for near compares each of
# those images with every point inside.
@pytest.mark.parametrize(
    'there',
    [IN_ORDER, IN_ORDER_WIDE, IN_ORDER_LARGER, IN_ORDER_LARGER_WIDE, IN_ORDER_8X8, IN_ORDER_8X8_WIDE],
    ids=str,
)
def test_5_the_images_uploaded_last_are_found_without_a_square(registry_database, there):
    """The count, the plain page, and the page asked with its count, as a script asks: with a tenth of the dataset to
    show it looks at the first 4,096 samples, finds none, and takes the ids of all matches before a page of them."""

    async def scenario(database):
        points, images = await inside(database, 'the last uploaded')
        first = await database.fetchval(
            f'SELECT min(sample_id) FROM embedding_coordinates WHERE {LASSOS["the last uploaded"][1]}',
        )
        assert (points, images, first) == (there.points // 10, there.images // 10, there.images - images + 1)
        over = {}
        for form in ('the count', 'the page', 'the page with its count'):
            answer, reads = await read_by(database, FORMS[form](there, 'the last uploaded'))
            assert answer['total'] == (-1 if form == 'the page' else images)
            shown = [item['id'] for item in answer['items']]
            assert shown == ([] if form == 'the count' else list(range(first, first + 200)))
            if form == 'the page with its count':
                kinds = [any(part in read.query for read in reads) for part in ('LIMIT 4096', 'ORDER BY id + 0')]
                assert kinds == [True, True], 'the page did not look at the first samples and then find its ids first'
            for read in reads:
                print(f'{there}, {form}, the last uploaded: {points:,} points inside, {read}')
            over[form] = broken(there, reads, 2 * there.once, most_rows(there, form))
        assert {form: found for form, found in over.items() if found} == {}

    run(registry_database, there, scenario)


BY_THE_SAMPLE = [
    (ALONE, 'thin', ['the count of the exclude form', 'the page of the exclude form']),
    (ALONE_WIDE, 'thin', ['the count of the exclude form', 'the page of the exclude form']),
    (ALONE, 'a quarter', ['the count', 'the page', 'the count of the exclude form', 'the page of the exclude form']),
    (
        ALONE_WIDE,
        'a quarter',
        ['the count', 'the page', 'the count of the exclude form', 'the page of the exclude form'],
    ),
    (IN_ORDER, 'the last uploaded', ['the count', 'the page', 'the page with its count']),
    (IN_ORDER_WIDE, 'the last uploaded', ['the count', 'the page', 'the page with its count']),
]


@pytest.mark.parametrize(
    'there, size, forms',
    BY_THE_SAMPLE,
    ids=[f'{there}, {size}' for there, size, _ in BY_THE_SAMPLE],
)
def test_5_no_square_whichever_rows_the_statistics_are_taken_from(registry_database, there, size, forms):
    """ANALYZE reads a part of the rows, another each time, and a plan may tip with it: after every one of eight, on the
    same map, no request is over its ceiling."""

    async def scenario(database):
        for turn in range(1, 9):
            for table in ('samples', 'embedding_coordinates'):
                await database.execute(f'ANALYZE {table}')
            assert await over_the_ceilings(database, there, size, forms) == {}, f'ANALYZE {turn} of 8'

    run(registry_database, there, scenario)


# What a request by a lasso around a few points of a map the statistics have seen may read: ten rows for each point
# inside (the release before reads two or three), and no more blocks than that release, whose count and page touch
# these. A block or two more or less is where an index's pages happen to part.
ROWS_A_POINT = 10
BLOCKS_BEFORE = {
    ALONE: {'the count': 177, 'the page': 192},
    ALONE_WIDE: {'the count': 177, 'the page': 192},
    ALONE_LARGER: {'the count': 318, 'the page': 376},
    BESIDE_SEEN: {'the count': 202, 'the page': 212},
}
BLOCKS_OF_ROOM = 10


@pytest.mark.parametrize('there', [ALONE, ALONE_WIDE, ALONE_LARGER, BESIDE_SEEN], ids=str)
def test_5_a_lasso_around_a_few_points_reads_about_those_points(registry_database, there):
    async def scenario(database):
        points, images = await inside(database, 'a few points')
        assert 10 < points < 100
        blocks = {}
        for form in ('the count', 'the page'):
            answer, reads = await read_by(database, FORMS[form](there, 'a few points'))
            print(f'{there}, {form}: {points} points inside, {"; ".join(map(str, reads))}')
            assert images == (answer['total'] if form == 'the count' else len(answer['items']))
            assert sum(read.pairs + read.rows for read in reads) <= ROWS_A_POINT * points, form
            blocks[form] = sum(read.blocks for read in reads)
        before = BLOCKS_BEFORE[there]
        assert {form: read for form, read in blocks.items() if read > before[form] + BLOCKS_OF_ROOM} == {}

    run(registry_database, there, scenario)


def test_5_the_page_of_a_dataset_uploaded_in_turns_with_another_reads_no_more_than_its_span(registry_database):
    """Ten times as many images of another dataset lie between the map's first image and its last, and none before: the
    page, by a lasso around nearly all, reads no more rows than lie between those two."""

    async def scenario(database):
        first, last = await database.fetchrow('SELECT min(id), max(id) FROM samples WHERE dataset_id = 1')
        span = await database.fetchval('SELECT count(*) FROM samples WHERE id BETWEEN $1 AND $2', first, last)
        assert (first, span) == (1, 109_000)
        answer, reads = await read_by(database, FORMS['the page'](IN_TURNS, 'nearly all'))
        print(f'{IN_TURNS}, the page, nearly all: {"; ".join(map(str, reads))}')
        assert len(answer['items']) == 200
        assert broken(IN_TURNS, reads, span, span) == []

    run(registry_database, IN_TURNS, scenario)


# --- Beside a larger dataset: as before, and no worse ---

# Beside an older, larger dataset a request reads some of its samples too, as the release before does; the page of an
# exclude form walks over all of them. Pins, by lasso: the most pairs and rows together, and the most blocks, of a
# statement of that release there, and half as much again.
BESIDE_BEFORE: dict[str, dict[str, tuple[int, int]]] = {
    'the count': {
        'a few points': (39, 215),
        'thin': (161_500, 41_542),
        'a quarter': (49_900, 40_508),
        'nearly all': (20_000, 40_240),
    },
    'the page': {
        'a few points': (39, 215),
        'thin': (161_500, 41_542),
        'a quarter': (49_900, 40_508),
        'nearly all': (20_000, 40_240),
    },
    'the page with its count': {
        'a few points': (53_262, 246),
        'thin': (161_500, 41_542),
        'a quarter': (49_900, 40_508),
        'nearly all': (20_000, 40_240),
    },
    'the count of the exclude form': {
        'a few points': (139_951, 30_200),
        'thin': (171_500, 71_545),
        'a quarter': (59_900, 70_511),
        'nearly all': (30_000, 70_243),
    },
    'the page of the exclude form': {
        'a few points': (202_828, 4_958),
        'thin': (211_302, 9_411),
        'a quarter': (259_901, 74_920),
        'nearly all': (230_001, 74_592),
    },
    'the count of a NOT around it': {
        'a few points': (139_951, 30_200),
        'thin': (171_500, 71_545),
        'a quarter': (59_900, 70_511),
        'nearly all': (30_000, 70_243),
    },
    'the count of an OR group': {
        'a few points': (10_028, 360),
        'thin': (161_500, 41_498),
        'a quarter': (99_789, 5_173),
        'nearly all': (20_000, 40_196),
    },
    'the page of an OR group': {
        'a few points': (2_011, 213),
        'thin': (11_734, 3_213),
        'a quarter': (89_991, 4_988),
        'nearly all': (400, 808),
    },
    'the count with a further filter': {
        'a few points': (40, 212),
        'thin': (25_170, 4_377),
        'a quarter': (13_990, 4_260),
        'nearly all': (11_000, 4_235),
    },
    'the map': {
        'a few points': (39, 202),
        'thin': (161_500, 41_542),
        'a quarter': (49_900, 40_508),
        'nearly all': (20_000, 40_240),
    },
    'the map of the exclude form': {
        'a few points': (139_951, 30_200),
        'thin': (171_500, 71_545),
        'a quarter': (59_900, 70_511),
        'nearly all': (30_000, 70_243),
    },
}
ROOM = 1.5


def test_5_beside_a_larger_dataset_no_request_reads_more_than_it_did(registry_database):
    async def scenario(database):
        more = {}
        for form, by_size in BESIDE_BEFORE.items():
            for size, before in by_size.items():
                _, reads = await read_by(database, FORMS[form](BESIDE_SEEN, size))
                print(f'{BESIDE_SEEN}, {form}, {size}: {"; ".join(map(str, reads))}')
                found = (max(read.pairs + read.rows for read in reads), max(read.blocks for read in reads))
                if found[0] > ROOM * before[0] or found[1] > ROOM * before[1]:
                    more[f'{form}, {size}'] = (found, before)
        assert more == {}

    run(registry_database, BESIDE_SEEN, scenario)


# Records of the release before, not promises of this one: another piece's to mend. Where that release was over a
# ceiling in every run the mark is strict, so that the piece which mends it is told to take the mark off.


def recorded(why: str, *, strict: bool) -> pytest.MarkDecorator:
    return pytest.mark.xfail(strict=strict, raises=AssertionError, reason=why)


@recorded('the page of an exclude form walks over the samples of a dataset with lower ids, every time', strict=True)
@pytest.mark.parametrize('size', ['a few points', 'thin'])
def test_the_page_of_a_small_or_thin_lasso_excluded_reads_its_own_dataset_alone(registry_database, size):
    """The plain page, which the app sends. (The page whose ids are found first is not here: with these lassos excluded
    most images match, and the app sends that page only where fewer than half do.)"""

    async def scenario(database):
        assert await over_the_ceilings(database, BESIDE_SEEN, size, ['the page of the exclude form']) == {}

    run(registry_database, BESIDE_SEEN, scenario)


@recorded('the statistics know no point near the lasso: a slow look for each image, every time', strict=True)
def test_a_few_points_where_the_statistics_know_none_are_found_without_a_look_an_image(registry_database):
    """The release before answers the count of sixteen points by 10,000 looks into the index of the map, each of which
    goes through a part of every tile's points there. They return few rows: 1.6 million blocks tell. (ANALYZE takes
    30,000 rows, and only the other dataset's 20,000 were there: nothing here hangs on which it took.)"""

    async def scenario(database):
        forms = ['the count', 'the page', 'the page with its count']
        assert await over_the_ceilings(database, NOWHERE_SEEN, 'a few points', forms) == {}

    run(registry_database, NOWHERE_SEEN, scenario)


@recorded(
    'not counted: under the ceilings in every run so far, but the planner guesses at a dataset it has not seen from a '
    'part of the rows of the other one',
    strict=False,
)
@pytest.mark.parametrize('there', [BESIDE_NOT_SEEN, NAME_SEEN], ids=str)
def test_a_dataset_the_statistics_have_not_seen(registry_database, there):
    async def scenario(database):
        over = {}
        for size in ANYWHERE_ON_IT:
            over.update(await over_the_ceilings(database, there, size, FORMS))
        assert over == {}

    run(registry_database, there, scenario)


# --- A bulk job, whose units are given their ids ---

POINTS_READ = """SELECT t.seq_tup_read + t.idx_tup_fetch AS rows,
                        b.heap_blks_read + b.heap_blks_hit + b.idx_blks_read + b.idx_blks_hit AS blocks
                   FROM pg_stat_user_tables t JOIN pg_statio_user_tables b USING (relid)
                  WHERE relid = 'embedding_coordinates'::regclass"""


async def points_read(database) -> tuple[int, int]:
    """The rows of the points' table fetched so far, and the blocks of it and of its indexes touched for them, what the
    pool's sessions have not reported yet included."""
    held = [await database.pool.acquire() for _ in range(SESSIONS)]
    for connection in held:
        await connection.execute('SELECT pg_stat_force_next_flush()')
    for connection in held:
        await database.pool.release(connection)
    row = await database.fetchrow(POINTS_READ)
    return row['rows'], row['blocks']


async def job_to_its_end(database) -> tuple[dict, tuple[int, int]]:
    """The bulk job there is, run unit by unit, and the rows and blocks of the points' table its units read. The queue
    gives a statement of a unit five seconds. A unit that a busy machine makes late is rolled back and run again from
    where it began, as the runner does, and what it had read is not counted."""
    job, read, late = await test_bulk_jobs.claim(database), (0, 0), 0
    while True:
        rows, blocks = await points_read(database)
        try:
            job = await test_bulk_jobs.step(database, job)
        except job_queue.QueueBusy as error:
            late += 1
            if late == 20:
                raise Stopped("STOPPED by the job queue's clock twenty times, not over a ceiling") from error
            continue
        now = await points_read(database)
        read = (read[0] + now[0] - rows, read[1] + now[1] - blocks)
        if job['state'] == 'succeeded':
            return job, read


@pytest.mark.parametrize('there', [ALONE, IN_ORDER_WIDE, BESIDE_SEEN], ids=str)
def test_5_a_bulk_job_reads_each_point_of_the_map_twice_at_the_most(registry_database, there):
    """Tags by a lasso, each job run to its end: ten units of 1,000 images. A unit that read the map to find its own
    images' points would make ten readings of it."""

    async def scenario(database):
        read = {}
        for size in ANYWHERE_ON_IT:
            _, images = await inside(database, size)
            tag = datasets.BulkTagRequest(filters=lasso(there, size), add_tags=[size])
            test_bulk_jobs.submitted(await datasets.bulk_tag_samples(1, tag, USER))
            job, read[size] = await job_to_its_end(database)
            assert job['result']['updated_count'] == images
        print(f'{there}, a tag job, rows and blocks of the points read: {read}, of {there.points:,} points')
        # As for a request: at most two blocks for each of those rows.
        most = (2 * there.points, 2 * 2 * there.points)
        assert {size: found for size, found in read.items() if found[0] > most[0] or found[1] > most[1]} == {}

    run(registry_database, there, scenario)
