"""A lasso on a patch map is answered from its points. A sample has a point a tile there, and the planner, which takes
any outline for one point in 10,000, read the points inside once, kept them, and compared every sample with every one.
Now a statement on a map's points is planned without that step (request_limits.planned_for_a_map).

Work is counted, never timed: the pairs a join's filter compared and the blocks touched (EXPLAIN (ANALYZE, BUFFERS)),
and the rows and index entries read (the statistics views). The state is placed by the test: autovacuum is off on both
tables, so the planner knows what an ANALYZE here told it. What a statement costs is compared with the same statement
without its mark, which is planned as it was."""

import asyncio
import json
import os
from typing import NamedTuple

import asyncpg
import pytest

from backend import bulk_jobs
from backend.job_runner import local_runner
from backend.request_limits import ON_A_MAP
from backend.routers import datasets
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_bulk_jobs import finish

registry_database = registry_helpers.registry_database
USER = registry_helpers.USER
needs_postgres = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)

MAP = 'clip_patch_4x4'
TILES = [f'{MAP}_r{row}c{column}' for row in range(4) for column in range(4)]
IMAGES = {'field': 'media_type', 'operator': '!=', 'value': 'object'}
EVEN = {'field': 'tags', 'operator': 'in', 'value': ['even']}


def box(left, low, right, high):
    return [[left, low], [right, low], [right, high], [left, high]]


# The points lie on a square of 100 by 100.
A_FEW = box(40, 40, 40.8, 40.8)
QUARTER = box(10, 10, 60, 60)
NEARLY_ALL = box(1, 1, 99, 99)
LAST_UPLOADED = box(90, 0, 102, 100)  # where the points run with the ids
THIN = [[0, 0], [0.5, 0], [100, 99.5], [100, 100], [99.5, 100], [0, 0.5]]  # along the diagonal: its box is the map


def lasso(outline, field=MAP, operator='embedding_polygon'):
    return {'field': field, 'operator': operator, 'value': outline}


def excluded(outline, field=MAP):
    return lasso(outline, field, 'embedding_polygon_exclude')


def every(*filters):
    return {'logic': 'AND', 'filters': list(filters)}


def either(*filters):
    return {'logic': 'OR', 'filters': list(filters)}


def no(*filters):
    return {'logic': 'NOT', 'filters': list(filters)}


# --- The text ------------------------------------------------------------------------------------------------------

OUTLINE = [[1, 2], [5.5, 2], [5.5, 7]]
BOX = 'ep.x BETWEEN 1.0 AND 5.5 AND ep.y BETWEEN 2.0 AND 7.0'
INSIDE = (
    "ST_Contains(ST_GeomFromText('POLYGON((1.0 2.0, 5.5 2.0, 5.5 7.0, 1.0 2.0))', 0), "
    'ST_SetSRID(ST_MakePoint(ep.x, ep.y), 0))'
)
MATRIX, CORNERS = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1], [(-0.5, -0.5), (0.5, -0.5), (0.5, 0.5)]
REGION = {
    'field': 'clip',
    'operator': 'embedding_region_3d',
    'value': [{'matrix': MATRIX, 'polygon': CORNERS}, {'matrix': MATRIX, 'polygon': CORNERS}],
}


def compiled(node, dataset_id=1):
    args: list = [dataset_id]
    sql, _ = datasets.parse_filter_node(node, args, 2, None, None, dataset_id, array_columns={'tags'})
    return sql, args[1:]


def as_before(sql):
    """The statement without its marks: the text, and so the plan, it had before."""
    assert ON_A_MAP in sql
    return sql.replace(f' {ON_A_MAP}', '')


def before(node):
    sql, args = compiled(node)
    return as_before(sql), args


def a_point(asked):
    return f'EXISTS (SELECT 1 FROM embedding_coordinates ep WHERE ep.sample_id = samples.id AND {asked})'


@pytest.mark.parametrize('field', ['clip', 'clip_obj', f'{MAP}_r0c1'])
def test_the_text_where_a_sample_has_one_point_is_what_it_was_but_for_the_mark(field):
    outside = a_point(f'ep.field_name = $2 AND NOT ({BOX} AND {INSIDE})')
    assert before(lasso(OUTLINE, field)) == (
        a_point(f'ep.field_name = $2 AND ep.x IS NOT NULL AND {BOX} AND {INSIDE}'),
        [field],
    )
    assert before(excluded(OUTLINE, field)) == before(no(lasso(OUTLINE, field))) == (outside, [field])


def test_the_text_on_a_patch_map_is_what_it_was_but_for_the_mark():
    inside = a_point(f'ep.field_name LIKE $2 AND ep.x IS NOT NULL AND {BOX} AND {INSIDE}')
    outside = f"({a_point('ep.field_name LIKE $3')} AND NOT {inside})"
    assert before(lasso(OUTLINE)) == (inside, [f'{MAP}_%'])
    assert before(excluded(OUTLINE)) == before(no(lasso(OUTLINE))) == (outside, [f'{MAP}_%', f'{MAP}_%'])


@pytest.mark.parametrize(
    ('field', 'match', 'given'),
    [
        ('clip', 'ep.field_name = ${0}', ['clip']),
        (MAP, 'ep.field_name LIKE ${0} AND COALESCE(ep.field_name = ANY(${1}::text[]), FALSE)', [f'{MAP}_%', TILES]),
    ],
)
def test_the_text_of_a_3d_region_is_what_it_was_but_for_the_mark(field, match, given):
    """Its map's points are told by their names, a patch map's too: by all its tiles', with the lasso's pattern beside
    them for the planner (datasets._region_field_match, which says why). So a patch map's region has two parameters,
    and under a NOT, where the condition stands twice, the second copy's numbers go on from the first's."""
    asked = {**REGION, 'field': field}
    cut = datasets._cut_3d_sql([float(n) for n in MATRIX], CORNERS, 'ep')

    def region(first):
        told = match.format(*range(first, first + len(given)))
        return a_point(f'{told} AND ep.x3 IS NOT NULL AND {cut} AND {cut}')

    placed = a_point(f'{match.format(*range(2, 2 + len(given)))} AND ep.x3 IS NOT NULL')
    assert before(asked) == (region(2), given)
    outside = f"({placed} AND NOT (COALESCE({region(2 + len(given))}, FALSE)))"
    assert before(no(asked)) == (outside, [*given, *given])


def test_a_caller_says_its_own_way_which_points_are_the_map_s():
    args = ['the names']
    asked = {'match': 'ep.field_name = ANY($1::text[])', 'box': 'ep.x3 IS NOT NULL', 'test': 'the test'}
    assert datasets._point_on_map_sql(MAP, 'o.id', args, 2, **asked) == (
        'EXISTS (SELECT 1 FROM embedding_coordinates ep WHERE ep.sample_id = o.id AND '
        f'ep.field_name = ANY($1::text[]) AND ep.x3 IS NOT NULL AND the test {ON_A_MAP})',
        2,
    )
    assert args == ['the names']


def test_one_place_writes_every_condition_on_a_map_s_points(monkeypatch):
    monkeypatch.setattr(datasets, '_point_on_map_sql', lambda field, id_col, args, arg_idx, **_: ('HERE', arg_idx))
    nodes: list = []
    for field in (MAP, 'clip'):
        nodes += [lasso(OUTLINE, field), excluded(OUTLINE, field), no(every(lasso(OUTLINE, field), EVEN))]
        region = {**REGION, 'field': field}
        nodes += [region, no(region), no(every(region, EVEN))]
    for node in nodes:
        sql, _ = compiled(node)
        assert 'HERE' in sql and 'embedding_coordinates' not in sql, sql


# --- The data ------------------------------------------------------------------------------------------------------


async def place(database, first, images, fields=(), dataset_id=1, *, wide=True, in_order=False, turns=1):
    """So many images from the id `first` on, each with a point on each of these fields' maps: anywhere on it, or with
    `in_order` from left to right as the ids go, as where what was uploaded together lies together. `wide`: rows of
    about the size of real ones. `turns`: a hundred ids of every so many hundreds. No trigger and no foreign key runs:
    what they write or check, no statement here reads."""
    async with registry_helpers.bulk_setup(database) as connection:
        await connection.execute("SET LOCAL session_replication_role = 'replica'")
        await connection.execute('SELECT setseed(0.54)')
        ids = f'SELECT {first} + n + n / 100 * 100 * {turns - 1} AS id, n FROM generate_series(0, {images - 1}) n'
        await connection.execute(
            f"""INSERT INTO samples (id, dataset_id, filepath, media_type, tags, metadata, location, lon, lat)
                SELECT id, $1, 's3://patch/' || id, 'image', ARRAY[CASE WHEN n % 2 = 0 THEN 'even' ELSE 'odd' END],
                       CASE WHEN $2 THEN jsonb_build_object('note', repeat(md5(id::text), 22)) ELSE '{{}}'::jsonb END,
                       ST_SetSRID(ST_MakePoint(n % 100, n % 50), 4326), n % 100, n % 50
                  FROM ({ids}) placed ORDER BY id""",
            dataset_id,
            wide,
        )
        across = f'n * 100.0 / {images} + random() * 2 - 1' if in_order else 'random() * 100'
        await connection.execute(
            f"""INSERT INTO embedding_coordinates (sample_id, field_name, x, y, dataset_id)
                SELECT id, field, {across}, random() * 100, $1 FROM ({ids}) placed, unnest($2::text[]) field
                 ORDER BY id""",
            dataset_id,
            list(fields),
        )
        await connection.execute(
            """INSERT INTO dataset_field_stats (dataset_id, field_name, field_type, sample_count)
               VALUES ($1, 'note', 'string', $2)
               ON CONFLICT (dataset_id, field_name) DO UPDATE SET sample_count = $2""",
            dataset_id,
            images,
        )


async def upkeep(database, command):
    """VACUUM (ANALYZE), as the database's own upkeep leaves the tables after an upload, or ANALYZE alone."""
    async with database.pool.acquire() as connection:
        await connection.execute("SET statement_timeout = '5min'")
        for table in ('samples', 'embedding_coordinates'):
            await connection.execute(f'{command} {table}')


async def without_autovacuum(database):
    for table in ('samples', 'embedding_coordinates'):
        await database.execute(f'ALTER TABLE {table} SET (autovacuum_enabled = false)')


# --- What it selects -----------------------------------------------------------------------------------------------

WHERE = {
    'alone': lambda node: node,
    'the exclude form': lambda node: excluded(node['value']),
    'in an AND': lambda node: every(IMAGES, node, EVEN),
    'in an OR': lambda node: either(node, EVEN),
    'its exclude form in an OR': lambda node: either(excluded(node['value']), EVEN),
    'under a NOT': lambda node: no(every(node, EVEN)),
    'beside a lasso on the whole-image map': lambda node: every(node, lasso(box(0, 0, 70, 70), 'clip')),
}


@needs_postgres
def test_a_lasso_selects_what_it_did(registry_database):
    """A third of the points lie on whole numbers, where the outlines' edges and corners run."""
    ring = [[30, 30], [70, 30], [70, 70], [30, 70], [30, 31], [40, 40], [40, 60], [60, 60], [60, 40], [30, 40]]
    outlines = [QUARTER, A_FEW, NEARLY_ALL, THIN, ring, [[5, 50], [50, 5], [95, 50], [50, 95]]]
    outlines += [[[20, 20], [21, 20], [20, 20]], box(200, 200, 205, 205), box(-5, -5, 105, 105)]

    async def scenario(database):
        await place(database, 1, 600, [*TILES, 'clip', 'clip_patch_8x8_r0c0'])
        await place(database, 601, 60, ['clip'])  # not on the patch map
        await place(database, 1001, 100, TILES, dataset_id=2)
        await database.execute('UPDATE embedding_coordinates SET x = round(x), y = round(y) WHERE sample_id % 3 = 0')
        sizes = set()
        for outline in outlines:
            for where, asked in WHERE.items():
                sql, args = compiled(asked(lasso(outline)))
                found, was = [
                    await database.fetch(
                        f'SELECT id FROM samples WHERE dataset_id = $1 AND {text} ORDER BY id',
                        1,
                        *args,
                    )
                    for text in (sql, as_before(sql))
                ]
                assert found == was, (outline, where)
                sizes.add(len(found))
        assert {0, 600} <= sizes and len(sizes) > 20, sizes

    registry_database(scenario)


@needs_postgres
def test_a_bulk_tag_by_a_lasso_changes_what_the_count_counts(registry_database):
    async def scenario(database):
        await place(database, 1, 1500, [*TILES, 'clip'])
        for node in (lasso(box(40, 40, 48, 48)), excluded(box(40, 40, 70, 70)), lasso(QUARTER, 'clip')):
            counted = (await grid(node, limit=0))['total']
            sql, args = compiled(node)
            selected = await database.fetch(f'SELECT id FROM samples WHERE dataset_id = $1 AND {sql}', 1, *args)
            tag = f'{node["operator"]} {node["field"]}'
            await datasets.bulk_tag_samples(1, datasets.BulkTagRequest(filters=node, add_tags=[tag]), USER)
            done = (await finish(database))['result']
            tagged = await database.fetch('SELECT id FROM samples WHERE $1 = ANY(tags)', tag)
            assert 0 < counted < 1500
            assert done['updated_count'] == len(tagged) == counted
            assert {row['id'] for row in tagged} == {row['id'] for row in selected}

    registry_database(scenario)


# --- What it costs -------------------------------------------------------------------------------------------------

READ = """SELECT (SELECT sum(seq_tup_read + coalesce(idx_tup_fetch, 0)) FROM pg_stat_user_tables
                   WHERE relid IN ('samples'::regclass, 'embedding_coordinates'::regclass))
               + (SELECT sum(idx_tup_read) FROM pg_stat_user_indexes
                   WHERE relid IN ('samples'::regclass, 'embedding_coordinates'::regclass))"""


class Cost(NamedTuple):
    pairs: int  # compared by the joins' filters
    rows: int  # read, index entries included
    blocks: int  # touched: an index gone through for few entries shows here alone
    plan: str  # its steps, in order, with how often each ran


def steps(plan):
    yield plan
    for below in plan.get('Plans', []):
        yield from steps(below)


async def explained(connection, sql, args, options=''):
    plan = await connection.fetchval(f'EXPLAIN ({options}FORMAT JSON) {sql}', *args)
    return (json.loads(plan) if isinstance(plan, str) else plan)[0]['Plan']


async def rows_read(connection):
    await connection.execute('SELECT pg_stat_force_next_flush()')
    return int(await connection.fetchval(READ))


async def cost(database, sql, args):
    async with database.pool.acquire() as connection:
        await connection.execute("SET statement_timeout = '5min'")
        already = await rows_read(connection)
        plan = await explained(connection, sql, args, 'ANALYZE, BUFFERS, TIMING OFF, ')
        pairs = sum(
            round((step.get('Rows Removed by Join Filter', 0) + step['Actual Rows']) * step['Actual Loops'])
            for step in steps(plan)
            if step.get('Join Filter')
        )
        blocks = plan['Shared Hit Blocks'] + plan['Shared Read Blocks']
        done = ' > '.join(
            f'{step["Node Type"]} {step.get("Index Name", step.get("Relation Name", ""))} x{step["Actual Loops"]}'
            for step in steps(plan)
        )
        return Cost(pairs, await rows_read(connection) - already, blocks, done)


class App:
    """The app on the pool's one connection, whose statements about a map's points are caught as it sends them."""

    def __init__(self, database):
        self.database, self._sent = database, []

    async def listen(self):
        async with self.database.pool.acquire() as connection:
            connection.add_query_logger(self._sent.append)

    async def sends(self, request):
        self._sent.clear()
        await request
        await asyncio.sleep(0)  # the logger is called from the loop
        about_points = [(record.query, record.args) for record in self._sent if ON_A_MAP in record.query]
        assert about_points
        return about_points


def grid(node, limit=50, **more):
    """The first page of the grid, with its count, as the app asks for it."""
    return datasets.list_samples_post(1, datasets.SamplesRequest(filters=node, limit=limit, **more))


def map_of(node, zoom):
    return datasets.get_dataset_map_points_post(1, datasets.MapPointsRequest(filters=node, zoom=zoom))


@needs_postgres
@pytest.mark.parametrize(('images', 'was_square'), [(10_000, True), (41_620, False)])
def test_the_count_of_a_lasso_compares_no_image_with_every_point_inside(registry_database, images, was_square):
    """One dataset in the installation, vacuumed and analysed, and a lasso around a quarter of its 4x4 map. Of 10,000
    images each was compared with all 40,000 points inside; of 41,620 the planner did well already, and still does."""

    async def scenario(database):
        await without_autovacuum(database)
        await place(database, 1, images, TILES)
        await upkeep(database, 'VACUUM (ANALYZE)')
        app = App(database)
        await app.listen()
        sent = await app.sends(grid(lasso(QUARTER)))
        ((sql, args),) = [one for one in sent if one[0].startswith('SELECT count(*) FROM samples')]
        inside = await database.fetchval(
            'SELECT count(*) FROM embedding_coordinates WHERE x BETWEEN 10 AND 60 AND y BETWEEN 10 AND 60',
        )
        now, was = await cost(database, sql, args), await cost(database, as_before(sql), args)
        assert (was.pairs > 1000 * inside) is was_square, f'{was}, {inside} points inside'
        assert now.pairs == 0 and now.rows <= was.rows and now.blocks <= was.blocks + 10, f'{now}, before {was}'

    registry_database(scenario, pool_size=1)


@needs_postgres
def test_a_bulk_jobs_unit_sent_over_and_over_is_planned_without_the_step_each_time(registry_database):
    """On the job runner's own pool, as the runner makes it. A unit's text is the one sent most often, and asyncpg keeps
    a prepared statement for it. Here the first of them is sent past the app's connection, with the step allowed, and is
    planned with it; each later one, of the same prepared statement, is planned when it is sent, and without. The server
    says which plan it ran (auto_explain)."""

    async def scenario(database):
        await without_autovacuum(database)
        await place(database, 1, 10_000, TILES, in_order=True)
        await upkeep(database, 'VACUUM (ANALYZE)')
        given: list = []
        predicate = bulk_jobs._compiled(lasso(box(-2, 20, 10, 99)), given, 1, {'tags'})
        job: dict = {'id': None, 'dataset_id': 1, 'checkpoint': {}, 'args': {'excluded_ids': []}}
        where, args, _ = bulk_jobs._targets(job, (predicate, given), list(range(3001, 4001)))
        unit = f'SELECT id FROM samples WHERE {where} ORDER BY id FOR NO KEY UPDATE'
        assert ON_A_MAP in unit
        said: list = []

        def listen(_, message):
            said.append(message.message)

        path = await database.fetchval("SELECT current_schema() || ',public'")
        dsn = os.environ['FRIDGE_TEST_POSTGRES_DSN']
        handlers = {bulk_jobs.KIND: None}  # the runner is made, and not run
        async with local_runner(dsn, handlers, slots=1, server_settings={'search_path': path}) as runner:
            async with runner.workers[0].pool.acquire() as connection:
                assert await connection.fetchval('SHOW plan_cache_mode') == 'force_custom_plan'
                connection.add_log_listener(listen)
                await connection.execute("LOAD 'auto_explain'")
                await connection.execute('SET auto_explain.log_min_duration = 0')
                await connection.execute('SET client_min_messages = log')
                await asyncpg.Connection.fetch(connection._con, unit, *args)
                for _ in range(8):
                    await connection.fetch(unit, *args)
                    async with connection.transaction():  # as a unit is sent
                        await connection.fetch(unit, *args)
                await asyncio.sleep(0)  # the listener is called from the loop
                connection.remove_log_listener(listen)
                planned = await connection.fetch(
                    'SELECT custom_plans, generic_plans FROM pg_prepared_statements WHERE statement = $1',
                    unit,
                )
        plans = [plan for plan in said if 'LockRows' in plan]
        assert ['Materialize' in plan for plan in plans] == [True] + [False] * 16, plans[:2]
        assert [tuple(row) for row in planned] == [(17, 0)]

    registry_database(scenario, pool_size=1)


@needs_postgres
@pytest.mark.parametrize('images', [10_000, 41_620])
@pytest.mark.parametrize('where', ['in an OR', 'under a NOT'])
def test_a_lasso_in_an_or_group_or_under_a_not_costs_no_more(registry_database, record_property, where, images):
    """There the lasso is a test of each image, not a join, and the step has no part in it. Where the statement compared
    no pairs before, it is planned as it was and touches the same blocks (but for a few that a parallel plan's workers
    share out differently). The figures are the test's properties (pytest --junitxml)."""

    async def scenario(database):
        await without_autovacuum(database)
        await place(database, 1, images, TILES)
        await upkeep(database, 'VACUUM (ANALYZE)')
        app = App(database)
        await app.listen()
        once = 2 * (images * len(TILES) + images)  # a NOT may ask twice: a point on the map, and none inside
        for size, outline in (('a few', A_FEW), ('a quarter', QUARTER)):
            for request in (grid(WHERE[where](lasso(outline))), map_of(WHERE[where](lasso(outline)), 3)):
                for number, (sql, args) in enumerate(await app.sends(request)):
                    now, was = await cost(database, sql, args), await cost(database, as_before(sql), args)
                    record_property(f'{size}, {number}, {sql[:60]}', f'now {now}, before {was}')
                    assert now.pairs == 0 and now.rows <= 2 * once, f'{now}: {sql}'
                    if was.pairs == 0:
                        assert now.blocks <= was.blocks * 1.02 + 50, f'{now}, before {was}'

    registry_database(scenario, pool_size=1)


@needs_postgres
@pytest.mark.parametrize('command', ['VACUUM (ANALYZE)', 'ANALYZE'])
@pytest.mark.parametrize('wide', [True, False])
@pytest.mark.parametrize('in_order', [True, False])
def test_no_statement_of_the_app_compares_samples_with_points(registry_database, in_order, wide, command):
    """The count, the grid's page in both its forms (the plain one, and the ids first where few match), and the map's
    own request, clustered and as points. Each reads the rows of the map's points and of the dataset's samples once at
    the most (twice for a lasso left out, which asks for a point on the map and for none inside), and for a lasso around
    a few points no more blocks than it did. ANALYZE looks at other rows each time, and which plan the planner took hung
    on that: the plans are looked at again after more of them."""
    images = 10_000

    async def scenario(database):
        await without_autovacuum(database)
        await place(database, 1, images, TILES, wide=wide, in_order=in_order)
        await upkeep(database, command)
        app = App(database)
        await app.listen()
        once = 2 * (images * len(TILES) + images)  # a row is counted in its index and in its table
        statements, forms, wrong = [], set(), []
        for outline in (A_FEW, QUARTER, NEARLY_ALL, LAST_UPLOADED, THIN):
            for node in (lasso(outline), excluded(outline), either(lasso(outline), EVEN)):
                # Each row once, and what planning reads: the planner looks up both ends of both keys' indexes to price
                # a merge join (four entries, counted with EXPLAIN alone). A second read of anything is 10,000 or more.
                most = (2 * once if node == excluded(outline) else once) + 100
                for request in (grid(node), grid(node, after_id=0, skip_count=True), map_of(node, 3), map_of(node, 13)):
                    for sql, args in await app.sends(request):
                        statements.append((sql, args))
                        forms.add('ids' if 'id + 0' in sql else 'plain' if 'ORDER BY id LIMIT' in sql else 'whole')
                        now = await cost(database, sql, args)
                        if now.pairs or now.rows > most:
                            wrong.append(f'{now}: {sql}')
                        if node == lasso(A_FEW):
                            was = await cost(database, as_before(sql), args)
                            if now.blocks > was.blocks + 10 or now.rows > was.rows + 10:
                                wrong.append(f'{now}, before {was}: {sql}')
        assert not wrong, f'{len(wrong)} of {len(statements)}: ' + '\n'.join(wrong[:8])
        assert forms == {'ids', 'plain', 'whole'}
        for _ in range(4):
            await upkeep(database, 'ANALYZE')
            async with database.pool.acquire() as connection:
                for sql, args in statements:
                    plan = await explained(connection, sql, args)
                    assert not any(step.get('Join Filter') for step in steps(plan)), (sql, plan)

    registry_database(scenario, pool_size=1)
