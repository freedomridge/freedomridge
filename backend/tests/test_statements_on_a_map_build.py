"""A statement that asks about the points of an embedding map (a lasso, a 3D region) is planned without PostgreSQL's
Materialize step, wherever it comes from and wherever it runs: the condition carries a mark (request_limits.ON_A_MAP),
and the connection acts on it. The setting is the statement's own: the next one on the connection is planned as usual,
also after one that failed, was cancelled or ran out of time."""

import ast
import asyncio
import base64
import json
import os
import re
import time
from pathlib import Path

import asyncpg
import pytest

from backend import request_limits
from backend.database import PLANNING
from backend.main import app
from backend.request_limits import ON_A_MAP, RequestConnection, RequestContext, RequestPool
from backend.routers import datasets, search, versions
from backend.tests import test_access_rule_spec as access_helpers
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_bulk_jobs import finish

registry_database = registry_helpers.registry_database
world = access_helpers.world
ADMIN = access_helpers.ADMIN
needs_postgres = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
SETTING = "current_setting('enable_material')"

# --- The statement's own setting -----------------------------------------------------------------------------------


@needs_postgres
def test_every_way_a_statement_leaves_plans_a_marked_one_without_the_step(registry_database):
    async def scenario(database):
        async with database.pool.acquire() as connection:
            await connection.execute('CREATE TABLE planned (n int, setting text)')
            for marked, setting in ((f' {ON_A_MAP}', 'off'), ('', 'on')):
                asked = f'SELECT {SETTING} AS setting{marked}'
                noted = f'INSERT INTO planned SELECT $1::int, {SETTING}{marked}'
                for inside in (False, True):
                    transaction = connection.transaction()
                    if inside:
                        await transaction.start()
                    assert await connection.fetchval(asked) == setting
                    assert (await connection.fetchrow(asked))['setting'] == setting
                    assert [row['setting'] for row in await connection.fetch(asked)] == [setting]
                    await connection.execute(noted, 1)
                    await connection.executemany(noted, [(2,), (3,)])
                    rows = await connection.fetch('DELETE FROM planned RETURNING n, setting')
                    assert sorted(map(tuple, rows)) == [(1, setting), (2, setting), (3, setting)]
                    assert await connection.fetchval(f'SELECT {SETTING}') == 'on'
                    assert connection.is_in_transaction() is inside
                    if inside:
                        await transaction.commit()

    registry_database(scenario, pool_size=1)


@needs_postgres
@pytest.mark.parametrize('explain', ['EXPLAIN (ANALYZE, SETTINGS, FORMAT JSON)', '\n  explain (settings, format json)'])
def test_a_marked_statement_under_explain_is_planned_so_on_any_pool_of_the_class(explain):
    """The mark counts wherever it stands in the text, and the connection's class is all it takes: a pool made here, by
    no fixture and without the app's start."""
    pairs = 'SELECT count(*) FROM pg_class a, pg_class b WHERE a.relpages < b.relpages'

    async def scenario():
        async with asyncpg.create_pool(
            os.environ['FRIDGE_TEST_POSTGRES_DSN'],
            min_size=1,
            max_size=1,
            connection_class=RequestConnection,
            server_settings=PLANNING,
        ) as made:
            pool = RequestPool(made)

            async def planned(ask, sql):
                ((plan,),) = await ask(f'{explain} {sql}')
                (whole,) = json.loads(plan)
                return 'Materialize' in plan, whole.get('Settings', {}).get('enable_material')

            for marked in (f'{pairs} {ON_A_MAP}', pairs.replace(' WHERE', f' {ON_A_MAP} WHERE')):
                assert await planned(pool.fetch, pairs) == (True, None)
                assert await planned(pool.fetch, marked) == (False, 'off')
                async with pool.acquire() as connection, connection.transaction():
                    assert await planned(connection.fetch, marked) == (False, 'off')
                    assert await planned(connection.fetch, pairs) == (True, None)

    asyncio.run(scenario())


@needs_postgres
def test_what_the_caller_set_itself_is_put_back(registry_database):
    async def scenario(database):
        async with database.pool.acquire() as connection, connection.transaction():
            await connection.execute('SET LOCAL enable_material = off')
            assert await connection.fetchval(f'SELECT {SETTING} {ON_A_MAP}') == 'off'
            assert await connection.fetchval(f'SELECT {SETTING}') == 'off'

    registry_database(scenario, pool_size=1)


async def fails(connection):
    with pytest.raises(asyncpg.DivisionByZeroError):
        await connection.fetch(f'SELECT 1 / 0 {ON_A_MAP}')


async def is_cancelled(connection):
    asked = asyncio.ensure_future(connection.fetch(f'SELECT pg_sleep(30) {ON_A_MAP}'))
    async with asyncio.timeout(20):
        while not await is_asleep():
            await asyncio.sleep(0)
    asked.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asked


async def is_asleep():
    """The statement is under way, seen from a connection of its own."""
    watcher = await asyncpg.connect(os.environ['FRIDGE_TEST_POSTGRES_DSN'])
    try:
        return await watcher.fetchval(
            "SELECT count(*) = 1 FROM pg_stat_activity WHERE query LIKE 'SELECT pg_sleep(30) %' AND state = 'active' "
            "AND wait_event = 'PgSleep'",
        )
    finally:
        await watcher.close()


async def runs_out_of_time(connection):
    alone = not connection.is_in_transaction()
    await connection.execute("SET statement_timeout = '1s'")
    with pytest.raises(asyncpg.QueryCanceledError):
        await connection.fetch(f'SELECT pg_sleep(30) {ON_A_MAP}')
    if alone:  # the caller's savepoint takes it back
        await connection.execute('RESET statement_timeout')


async def runs_out_of_the_callers_time(connection):
    with pytest.raises(asyncio.TimeoutError):
        await connection.fetch(f'SELECT pg_sleep(30) {ON_A_MAP}', timeout=0.05)


@needs_postgres
@pytest.mark.parametrize('ends_badly', [fails, is_cancelled, runs_out_of_time, runs_out_of_the_callers_time])
def test_after_a_marked_statement_that_ended_badly_the_next_is_planned_as_usual(registry_database, ends_badly):
    """Outside a transaction, and in a savepoint of the caller's transaction, which goes on after it."""

    async def scenario(database):
        async with database.pool.acquire() as connection:
            await ends_badly(connection)
            assert not connection.is_in_transaction()
            assert await connection.fetchval(f'SELECT {SETTING}') == 'on'
            async with connection.transaction():
                savepoint = connection.transaction()
                await savepoint.start()
                await ends_badly(connection)
                await savepoint.rollback()
                assert await connection.fetchval(f'SELECT {SETTING}') == 'on'
        assert await database.fetchval(f'SELECT {SETTING}') == 'on'  # the same connection, back from the pool

    registry_database(scenario, pool_size=1)


@needs_postgres
def test_a_marked_statement_refused_before_it_is_sent_leaves_the_setting_to_the_callers_transaction(registry_database):
    """asyncpg finds a wrong argument itself: the server has seen nothing fail, and the caller's transaction can go on.
    Its next statements are planned without the step too, until it ends, and no longer."""

    async def scenario(database):
        async with database.pool.acquire() as connection:
            with pytest.raises(asyncpg.DataError):
                await connection.fetch(f'SELECT $1::int {ON_A_MAP}', 'no number')
            assert await connection.fetchval(f'SELECT {SETTING}') == 'on'  # it had a transaction of its own
            async with connection.transaction():
                with pytest.raises(asyncpg.DataError):
                    await connection.fetch(f'SELECT $1::int {ON_A_MAP}', 'no number')
                assert await connection.fetchval(f'SELECT {SETTING}') == 'off'
            assert await connection.fetchval(f'SELECT {SETTING}') == 'on'

    registry_database(scenario, pool_size=1)


@needs_postgres
def test_a_guests_time_limit_covers_a_marked_statement(registry_database, monkeypatch):
    """With the transaction it is given: the limit is the session's and each of its statements'."""
    monkeypatch.setattr(request_limits, 'statement_seconds', lambda context: None if context is None else 5.0)

    async def scenario(database):
        pool = RequestPool(database.pool)
        token = request_limits.request_context.set(RequestContext())
        try:
            async with pool.acquire() as connection:
                assert await connection.fetchval(f"SELECT current_setting('statement_timeout') {ON_A_MAP}") == '5s'
                began = time.monotonic()
                with pytest.raises((asyncpg.QueryCanceledError, asyncio.TimeoutError)):
                    await connection.fetch(f'SELECT pg_sleep(60) {ON_A_MAP}')
                assert time.monotonic() - began < 30
                assert await connection.fetchval(f'SELECT {SETTING}') == 'on'
        finally:
            request_limits.request_context.reset(token)

    registry_database(scenario, pool_size=1)


# --- Every statement goes that way ---------------------------------------------------------------------------------

BACKEND = Path(request_limits.__file__).parent
SOURCES = {
    path.relative_to(BACKEND).as_posix(): path.read_text()
    for path in BACKEND.rglob('*.py')
    if 'tests' not in path.relative_to(BACKEND).parts
}


def test_no_filter_leaves_by_another_way():
    """A cursor, a prepared statement, a page of rows or a copy goes past the connection's five methods, and so past
    the setting and a guest's time limit. One export copies a query out, with no filter in it."""
    other = re.compile(r'\.(cursor|prepare|fetchmany|copy_from_query)\(')
    found = {(path, way) for path, source in SOURCES.items() for way in other.findall(source)}
    assert found == {('map_refit.py', 'copy_from_query')}
    assert 'parse_filter_node' not in SOURCES['map_refit.py']


@pytest.mark.parametrize('way', ['fetch', 'fetchrow', 'fetchval', 'execute', 'executemany'])
def test_what_a_test_puts_on_asyncpgs_connection_is_called_by_the_apps(monkeypatch, way):
    """Many tests watch or break a statement by a function of their own on asyncpg.Connection, and the shared fixture's
    pool has the app's class. Were its methods wrapped around asyncpg's as they stood when the class was made
    (`guest_query(planned_for_a_map(asyncpg.Connection.fetch))`, which looks simpler), none of those functions would be
    called: a test that expects to see something would fail, and one that expects to see nothing would go on passing and
    check nothing."""
    connection = object()

    async def put_there(*args, **kwargs):
        return args, kwargs

    monkeypatch.setattr(asyncpg.Connection, way, put_there)
    answer = asyncio.run(getattr(RequestConnection, way)(connection, 'SELECT $1', [(1,)], timeout=3))
    assert answer == ((connection, 'SELECT $1', [(1,)]), {'timeout': 3})


def test_every_pool_has_the_apps_connection():
    pools = {path: len(re.findall(r'create_pool\(', source)) for path, source in SOURCES.items()}
    given = {path: len(re.findall(r'connection_class=RequestConnection\b', source)) for path, source in SOURCES.items()}
    assert {path for path, count in pools.items() if count} == {'database.py', 'job_runner.py'}
    assert pools == given
    for way in ('fetch', 'fetchrow', 'fetchval', 'execute', 'executemany'):
        assert getattr(RequestConnection, way) is not getattr(asyncpg.Connection, way)


# What the text of the statements sent inside database.planned_for_any_values is written with, besides what stands in
# the block itself: an insert's text, a mirror's list columns, a dataset's id. None is a filter.
WRITTEN_INTO = {
    ('follower_sync.py', 'array_columns'),
    ('follower_sync.py', 'array_fresh'),
    ('follower_sync.py', 'dataset_id'),
    ('follower_sync.py', 'source'),
    ('patch_import.py', '_UPSERT'),
    ('routers/embeddings.py', 'query'),
    ('sample_ingest.py', 'query'),
}


def test_no_statement_on_a_map_is_planned_for_any_values():
    """The app's statements that run on one plan for any values, by their source. What the routes and the jobs send with
    a lasso is looked at as it runs, below."""
    why = (
        'inside planned_for_any_values the session makes one plan for a statement and keeps it, with the Materialize '
        'step if that was allowed when it was made: planned_for_a_map would then change nothing for a lasso or a 3D '
        "region there. See that this holds no filter, and add it to WRITTEN_INTO; one with a filter can't go there"
    )
    blocks = 0
    for path, source in SOURCES.items():
        for block in ast.walk(ast.parse(source)):
            if not isinstance(block, ast.AsyncWith) or not any(
                'planned_for_any_values' in ast.unparse(item.context_expr) for item in block.items
            ):
                continue
            blocks += 1
            for sent in (step.value for line in block.body for step in ast.walk(line) if isinstance(step, ast.Await)):
                said = ast.unparse(sent)
                assert isinstance(sent, ast.Call) and isinstance(sent.func, ast.Attribute), f'{path}: {said}: {why}'
                assert sent.func.attr in ('fetch', 'execute', 'executemany'), f'{path}: {said}: {why}'
                text = sent.args[0]
                assert 'embedding_coordinates' not in ast.unparse(text), f'{path}: {said}: {why}'
                names = {(path, name.id) for name in ast.walk(text) if isinstance(name, ast.Name)} - {(path, 'int')}
                assert names <= WRITTEN_INTO, f'{path}: {said}: {why}'
    assert blocks, 'none found: is planned_for_any_values called something else now?'


def every(*filters):
    return {'logic': 'AND', 'filters': list(filters)}


def lasso(field):
    return {'field': field, 'operator': 'embedding_polygon', 'value': [[-1, -1], [101, -1], [101, 101], [-1, 101]]}


# A lasso deep in the filter, on each kind of map; it holds every image.
FILTER = every({'logic': 'OR', 'filters': [every(lasso('clip_patch_2x2')), lasso('clip')]})
IN_THE_URL = json.dumps(FILTER)
ONE_PIXEL = base64.b64encode(b'an image, as far as the search goes').decode()
D = '/api/datasets/{id}'
# Every route that takes a filter, and what is sent to it. The routes are read from the app's own description: a new one
# must be added here, or named among those that ask the database nothing by it.
ROUTES = {
    ('GET', f'{D}/samples'): {'params': {'filters': IN_THE_URL}},
    ('POST', f'{D}/samples/query'): {'json': {'filters': FILTER}},
    ('GET', f'{D}/schema'): {'params': {'filters': IN_THE_URL, 'lightning_mode': False}},
    ('GET', f'{D}/field-stats'): {'params': {'filters': IN_THE_URL}},
    ('POST', f'{D}/field-stats'): {'json': {'filters': FILTER}},
    ('GET', f'{D}/fields/{{field_name}}/autocomplete'): {'params': {'filters': IN_THE_URL, 'q': 'a'}},
    ('POST', f'{D}/fields/{{field_name}}/autocomplete'): {'json': {'filters': FILTER, 'q': 'a'}},
    ('GET', f'{D}/histogram'): {'params': {'filters': IN_THE_URL, 'field': 'score'}},
    ('POST', f'{D}/histogram'): {'json': {'filters': FILTER, 'field': 'score'}},
    ('GET', f'{D}/histogram/preview'): {'params': {'filters': IN_THE_URL, 'field': 'score'}},
    ('POST', f'{D}/histogram/preview'): {'json': {'filters': FILTER, 'field': 'score'}},
    ('POST', f'{D}/map_points'): {'json': {'filters': FILTER, 'zoom': 3}},
    ('POST', f'{D}/map_extent'): {'json': {'filters': FILTER}},
    ('POST', f'{D}/selection_token'): {'json': {'filters': FILTER}},
    ('POST', f'{D}/aggregate'): {'json': {'filters': FILTER, 'aggregations': [{'field': 'score', 'op': 'mean'}]}},
    ('POST', f'{D}/versions/{{version_id}}/aggregate'): {
        'json': {'filters': FILTER, 'aggregations': [{'field': 'score', 'op': 'mean'}]},
    },
    ('POST', f'{D}/versions/{{version_id}}/samples/query'): {'json': {'filters': FILTER}},
    ('GET', f'{D}/embeddings'): {'params': {'filters': IN_THE_URL, 'field': 'clip'}},
    ('POST', f'{D}/embeddings/query'): {'json': {'filters': FILTER, 'field': 'clip'}},
    ('POST', f'{D}/embeddings/select-region'): {
        'json': {'filters': FILTER, 'field': 'clip', 'polygon': [[-1, -1], [101, -1], [101, 101]]},
    },
    ('POST', f'{D}/hashes/stats'): {'json': {'filters': FILTER}},
    ('POST', f'{D}/hashes/duplicates'): {'json': {'filters': FILTER, 'field_name': 'dhash_8'}},
    ('POST', '/api/datasets/{dataset_id}/sparse-sample'): {
        'json': {'filters': FILTER, 'fields': ['score'], 'count': 3},
    },
    ('POST', '/api/search'): {'json': {'dataset_id': 1, 'sample_id': 1, 'field_name': 'clip', 'filters': FILTER}},
    ('POST', '/api/search/by-image'): {
        'json': {'dataset_id': 1, 'image_base64': ONE_PIXEL, 'field_name': 'clip', 'filters': FILTER},
    },
    ('POST', '/api/search/patches'): {
        'json': {'dataset_id': 1, 'sample_id': 1, 'field_name': 'clip', 'patch_scale': '2x2', 'filters': FILTER},
    },
    ('POST', '/api/search/object-to-patches'): {'json': {'dataset_id': 1, 'object_sample_id': 41, 'filters': FILTER}},
    # A job each, run here to its end.
    ('POST', f'{D}/samples/bulk-tag'): {'json': {'filters': FILTER, 'add_tags': ['seen'], 'background': True}},
    ('POST', f'{D}/samples/bulk-set'): {'json': {'filters': FILTER, 'metadata': {'seen': 1}, 'background': True}},
    ('POST', f'{D}/embeddings/{{field_name}}/delete'): {'json': {'filters': FILTER, 'background': True}},
    ('POST', f'{D}/samples/bulk-delete'): {'json': {'filters': FILTER, 'background': True}},
}
# Writes the filter as text: no statement asks by it.
ASKS_NOTHING = {('POST', f'{D}/filter_query/format')}


def takes_a_filter(description):
    """(method, path) of every route of the app's description with a `filters` parameter or a body that has one."""
    models = description['components']['schemas']

    def has_filters(schema):
        if '$ref' in schema:
            schema = models[schema['$ref'].rsplit('/', 1)[1]]
        parts = [part for key in ('anyOf', 'allOf', 'oneOf') for part in schema.get(key, ())]
        return 'filters' in schema.get('properties', {}) or any(map(has_filters, parts))

    for path, methods in description['paths'].items():
        for method, route in methods.items():
            sent = route.get('requestBody', {}).get('content', {}).values()
            if any(parameter['name'] == 'filters' for parameter in route.get('parameters', ())) or any(
                has_filters(content.get('schema', {})) for content in sent
            ):
                yield method.upper(), path


async def a_small_dataset(database):
    """Forty images and an object, each with a vector and a point on its map, the images with one a tile too; and a
    version of it."""
    metadata = [{'score': n / 40, 'crop': 'an apple' if n % 2 else 'a pear'} for n in range(1, 41)]
    await registry_helpers.ingest(metadata)
    await registry_helpers.ingest([{'parent_id': 1, 'bbox': [0, 0, 0.1, 0.1], 'label': 'leaf'}], prefix='object')
    async with registry_helpers.bulk_setup(database) as connection:
        await connection.execute("UPDATE samples SET media_type = 'object' WHERE id = 41")
        await connection.execute(
            """UPDATE samples SET location = ST_SetSRID(ST_MakePoint(id % 9, id % 7), 4326) WHERE dataset_id = 1""",
        )
        for field, ids in (
            ('clip', '1, 40'),
            ('clip_obj', '41, 41'),
            *((f'clip_patch_2x2_r{row}c{column}', '1, 40') for row in range(2) for column in range(2)),
        ):
            await connection.execute(
                f"""INSERT INTO embeddings (dataset_id, sample_id, field_name, vector)
                    SELECT 1, i, $1, ('[1,' || i || ',2]')::vector FROM generate_series({ids}) i""",
                field,
            )
            await connection.execute(
                f"""INSERT INTO embedding_coordinates (sample_id, field_name, x, y, dataset_id)
                    SELECT i, $1, i, i, 1 FROM generate_series({ids}) i""",
                field,
            )
    return (await versions.create_version(1, versions.CreateVersionRequest(name='kept')))['id']


NOTED = """
CREATE SEQUENCE planned_without_the_step; CREATE SEQUENCE planned_with_the_step;
CREATE FUNCTION note_how_it_is_planned() RETURNS boolean LANGUAGE plpgsql AS $$ BEGIN
    PERFORM nextval(CASE WHEN current_setting('enable_material') = 'off'
                          AND current_setting('plan_cache_mode') = 'force_custom_plan'
                    THEN 'planned_without_the_step' ELSE 'planned_with_the_step' END);
    RETURN TRUE;
END $$"""


@needs_postgres
def test_every_route_that_takes_a_filter_plans_a_lasso_without_the_step(world, monkeypatch):
    """Each statement a request sends notes the settings it runs under, once, where the lasso's condition stands: in a
    sequence, which a rolled back transaction doesn't take back. It is planned without the step, and for its own values,
    so when it is sent: on a plan for any values (database.planned_for_any_values) it could be one kept from before."""
    assert set(takes_a_filter(app.openapi())) == ROUTES.keys() | ASKS_NOTHING
    written = datasets._point_on_map_sql

    def noted(*args, **asked):
        sql, arg_idx = written(*args, **asked)
        assert sql.endswith(f'{ON_A_MAP})')
        return f'((SELECT note_how_it_is_planned()) AND {sql})', arg_idx

    async def encoded(image, model):
        return [1.0, 2.0, 3.0]

    monkeypatch.setattr(datasets, '_point_on_map_sql', noted)
    monkeypatch.setattr(datasets, '_LIGHTNING_FACET_MAX_ROWS', 10)  # or a preview answers "not broad", and asks nothing
    monkeypatch.setattr(search, 'encode_image', encoded)
    monkeypatch.setattr(search, 'has_image_tower', lambda model: True)

    async def scenario(w):
        await w.database.execute('UPDATE datasets SET is_global = TRUE WHERE id = 1')
        version = await a_small_dataset(w.database)
        await w.database.execute(NOTED)
        for (method, path), sent in ROUTES.items():
            field = 'clip' if path.endswith('/delete') else 'crop'
            for name, value in (('id', 1), ('dataset_id', 1), ('version_id', version), ('field_name', field)):
                path = path.replace(f'{{{name}}}', str(value))
            counts = 'SELECT CASE WHEN is_called THEN last_value ELSE 0 END FROM planned_{}_the_step'
            before = await w.database.fetchval(counts.format('without'))
            answer = await w.call(ADMIN, method, path, **sent)
            assert answer.is_success, (method, path, answer.status_code, answer.text)
            if '/bulk-' in path or path.endswith('/delete'):
                assert answer.status_code == 202, answer.text
                await finish(w.database)
            assert await w.database.fetchval(counts.format('with')) == 0, (method, path)
            assert await w.database.fetchval(counts.format('without')) > before, (method, path, answer.text)

    world(scenario)
