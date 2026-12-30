"""A dataset's layouts setting (`map_dims`: '2d', '3d' or 'both') and flat maps, the server's rules: the contract's
spec tests. A FLAT map is one whose x and y are a view of its 3D places and nothing else, by the nine numbers of
embedding_layouts.flat_projection: the middle m and two directions u, v, x = (p - m) . u and y = (p - m) . v.

Every route is called over HTTP, so that only the contract's routes, parameters and keys are depended on."""

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import httpx
import numpy as np
import pytest
from fastapi import HTTPException

from backend import access, follower_sync, main, map_placement, map_refit, stale_lassos
from backend.coordinates import check_map_fence
from backend.routers import auth, datasets, embeddings, followers, schedules
from backend.tests import test_field_registry_postgres
from backend.tests.test_bulk_jobs import finish
from backend.tests.test_followers import setup as follower_setup
from backend.tests.test_layout_coordinates import USER, seed
from backend.tests.test_map_layout_3d import unpacked
from backend.tests.test_map_placement import placer, run_to_end
from backend.tests.test_region_3d import FRONT, WHOLE, found, region

registry_database = test_field_registry_postgres.registry_database
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Disposable PostgreSQL required')

MIGRATIONS = Path(__file__).resolve().parents[1] / 'db/migrations'
# Two views, each the middle and two directions of length one at right angles.
P = [1.0, 2.0, 3.0, 0.6, 0.8, 0.0, -0.8, 0.6, 0.0]
Q = [0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]
TILE, SCALE = 'clip_patch_2x2_r0c0', 'clip_patch_2x2'
CHANGED = 'the setting changed'
FLAT_REFUSAL = "a flat map's 2D places come from its 3D places"
VIEWER_OR_EDITOR = {'id': 2, 'role': 'user'}  # its level is what the global dataset gives everyone


def two_d(ids, shift=0.0):
    return {i: (i + shift, i / 3 + shift) for i in ids}


def three_d(ids, shift=0.0):
    return {i: (3.0 * i + shift, (i % 3) * 1.7 - shift, (i % 4) * 0.9 + shift / 2) for i in ids}


def view(place, projection):
    m, u, v = np.array(projection[:3]), np.array(projection[3:6]), np.array(projection[6:])
    away = np.array(place) - m
    return float(away @ u), float(away @ v)


def assert_view(rows, projection, ids=None):
    """The rows named (all of them when none are) have x, y equal to the view of their own 3D place."""
    assert projection is not None
    for i in rows if ids is None else ids:
        x, y, *place = rows[i]
        assert None not in place, f'sample {i} has no 3D place'
        assert (x, y) == pytest.approx(view(place, projection), abs=1e-9), f'sample {i}'


def assert_sound(projection, places=None):
    """Nine finite numbers, two directions of length one at right angles; with `places`, about their middle."""
    numbers = np.array(projection, dtype=float)
    assert numbers.shape == (9,) and np.isfinite(numbers).all()
    u, v = numbers[3:6], numbers[6:]
    assert np.linalg.norm(u) == pytest.approx(1, abs=1e-6) and np.linalg.norm(v) == pytest.approx(1, abs=1e-6)
    assert abs(u @ v) <= 1e-6
    if places is not None:
        assert numbers[:3] == pytest.approx(np.mean(list(places), axis=0), abs=1e-6)


@pytest.fixture
def server(monkeypatch):
    """Given the test database, the app's HTTP routes on it, called as `who['user']` (an administrator at first)."""
    who = {'user': USER}
    for module in (embeddings, map_placement):
        monkeypatch.setattr(module, 'require_free_space', AsyncMock())

    async def current(*_args, **_kwargs):
        return who['user']

    monkeypatch.setattr(auth, 'get_optional_user', current)
    monkeypatch.setattr(datasets, 'get_optional_user', current)
    monkeypatch.setitem(main.app.dependency_overrides, auth.get_current_user, lambda: who['user'])

    def on(db):
        monkeypatch.setattr(access, 'db', db)
        monkeypatch.setattr(schedules, 'db', db)
        return Server(db, who)

    return on


class Server:
    def __init__(self, db, who):
        self.db, self.who = db, who

    async def call(self, method, path, payload=None, **params):
        transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
            return await client.request(
                method,
                f'/api/{path}',
                # Written here, not by httpx: a NaN must be able to arrive.
                content=None if payload is None else json.dumps(payload),
                headers={'Content-Type': 'application/json'},
                params={key: value for key, value in params.items() if value is not None},
            )

    async def up2(self, places, map_dims=None, field='clip', versions=False):
        body = [{'sample_id': i, 'x': x, 'y': y} for i, (x, y) in places.items()]
        if versions:
            for item in body:
                item['vector_version'] = await self.db.fetchval(
                    'SELECT xmin::text FROM embeddings WHERE sample_id = $1 AND field_name = $2',
                    item['sample_id'],
                    field,
                )
        path = 'datasets/1/embeddings/coordinates'
        return await self.call('POST', path, body, field_name=field, map_dims=map_dims)

    async def up3(self, places, map_dims=None, projection=None, field='clip'):
        body: object = [{'sample_id': i, 'x3': x, 'y3': y, 'z3': z} for i, (x, y, z) in places.items()]
        if projection is not None:
            body = {'places': body, 'flat_projection': projection}
        path = 'datasets/1/embeddings/coordinates3'
        return await self.call('POST', path, body, field_name=field, map_dims=map_dims)

    async def complete(self, map_dims, layout_id=None, layout3_id=None):
        body = {'field_name': 'clip', 'map_dims': map_dims, 'layout_id': layout_id, 'layout3_id': layout3_id}
        return await self.call('POST', 'datasets/1/embeddings/layout-complete', body)

    async def reduce(self, **body):
        return await self.call('POST', 'datasets/1/embeddings/reduce', body)

    async def patch(self, value):
        return await self.call('PATCH', 'datasets/1', {'map_dims': value})


def ok(response, status=200):
    assert response.status_code == status, (response.status_code, response.text)
    return response.json()


def refused(response, status, *words):
    assert response.status_code == status, (response.status_code, response.text)
    said = str(response.json()['detail'])
    for word in words:
        assert word in said, said


async def set_dims(db, value):
    await db.execute('UPDATE datasets SET map_dims = $1 WHERE id = 1', value)


async def rows(db, field='clip'):
    """{sample id: (x, y, x3, y3, z3)}"""
    found_rows = await db.fetch(
        'SELECT sample_id, x, y, x3, y3, z3 FROM embedding_coordinates WHERE field_name = $1',
        field,
    )
    return {row['sample_id']: tuple(row)[1:] for row in found_rows}


async def map_row(db, field='clip'):
    """(layout_id, layout3_id, flat_projection) of a map."""
    row = await db.fetchrow(
        'SELECT layout_id::text, layout3_id::text, flat_projection FROM embedding_layouts '
        'WHERE dataset_id = 1 AND field_name = $1',
        field,
    )
    return (None, None, None) if row is None else (row[0], row[1], None if row[2] is None else list(row[2]))


async def pending(db):
    return {r[0] for r in await db.fetch("SELECT sample_id FROM embedding_projection_pending WHERE field_name='clip'")}


async def both_map(server, db, n=8, vectors=None):
    """An ordinary map of samples 1 to n with a 2D and a 3D layout of its own, on a 'both' dataset."""
    await seed(db, vectors or n)
    await set_dims(db, 'both')
    # As a fit's uploads, which name the setting: a fit's 2D layout always has an id (its last call names it).
    ok(await server.up2(two_d(range(1, n + 1)), map_dims='both'))
    ok(await server.up3(three_d(range(1, n + 1)), map_dims='both'))


async def ranked_2d_map(server, db, vectors=8):
    """A '2d' dataset's map of samples 1 to 8 with its ranks: a field a re-fit can be scheduled for."""
    await seed(db, vectors)
    await set_dims(db, '2d')
    ok(await server.up2(two_d(range(1, 9))))
    await db.fetchval("SELECT recompute_viz_rank(1, 'clip', TRUE)")


async def flat_map(server, db, n=8, vectors=None, projection=P):
    """A flat map of samples 1 to n, seen by `projection`, on a '3d' dataset; `vectors` samples have a vector."""
    await seed(db, vectors or n)
    await set_dims(db, '3d')
    ok(await server.up3(three_d(range(1, n + 1)), map_dims='3d', projection=projection))


def fit_stand_in(monkeypatch, during=None):
    """A made-up server fit; returns the number of components of each fit made. `during` runs inside the fit."""
    made: list = []

    def umap(**settings):
        def fit_transform(vectors):
            made.append(settings.get('n_components', 2))
            if during is not None:
                during()
            return np.array([[1000.0 + 3 * k, (k % 3) * 2.0, k % 4] for k in range(len(vectors))])[:, : made[-1]]

        return SimpleNamespace(fit_transform=fit_transform)

    monkeypatch.setitem(sys.modules, 'umap', SimpleNamespace(UMAP=umap))
    return made


# --- The setting (rules 1 to 6) ---


def test_the_column_takes_the_three_values_only(registry_database):
    """Rule 1."""

    async def scenario(db):
        for value in ('2d', '3d', 'both'):
            await set_dims(db, value)
        with pytest.raises(asyncpg.CheckViolationError):
            await set_dims(db, '2d+3d')
        with pytest.raises(asyncpg.NotNullViolationError):
            await set_dims(db, None)

    registry_database(scenario)


def test_the_migration_reads_each_datasets_setting_from_its_maps_and_runs_twice(registry_database):
    """Rule 2. 'both' where one of the dataset's maps has a 3D layout id, else '2d'."""
    migration = next(MIGRATIONS.glob('0051_*.sql'), None)

    async def scenario(db):
        assert migration is not None, 'there is no migration 0051'
        await db.execute('ALTER TABLE datasets DROP COLUMN map_dims CASCADE')
        await db.execute('ALTER TABLE embedding_layouts DROP COLUMN flat_projection CASCADE')
        await db.fetchval("SELECT bump_map_layout(1, 'other_map')")
        await db.fetchval("SELECT bump_map_layout3(1, 'clip')")
        await db.fetchval("SELECT bump_map_layout(2, 'clip')")
        for _ in range(2):
            async with db.pool.acquire() as connection, connection.transaction():
                await connection.execute(migration.read_text())
        assert [tuple(r) for r in await db.fetch('SELECT id, map_dims FROM datasets ORDER BY id')] == [
            (1, 'both'),
            (2, '2d'),
        ]
        assert await db.fetchval('SELECT count(flat_projection) FROM embedding_layouts') == 0

    registry_database(scenario)


def test_a_new_dataset_has_the_columns_default(registry_database, server):
    """Rule 3."""

    async def scenario(db):
        await db.execute("SELECT setval(pg_get_serial_sequence('datasets', 'id'), 10)")  # ids 1 and 2 were set by hand
        created = ok(await server(db).call('POST', 'datasets', {'name': 'fresh'}))
        default = await db.fetchval(
            "SELECT column_default FROM information_schema.columns WHERE table_schema = current_schema() "
            "AND table_name = 'datasets' AND column_name = 'map_dims'",
        )
        stored = await db.fetchval('SELECT map_dims FROM datasets WHERE id = $1', created['id'])
        assert default is not None and default.startswith(f"'{stored}'")
        assert created['map_dims'] == stored and stored in ('2d', '3d', 'both')

    registry_database(scenario)


def test_the_datasets_answers_have_the_setting(registry_database, server):
    """Rule 4. The dataset, the list and `brief`."""

    async def scenario(db):
        api = server(db)
        await set_dims(db, '3d')
        assert ok(await api.call('GET', 'datasets/1'))['map_dims'] == '3d'
        assert ok(await api.call('GET', 'datasets/1', brief='true'))['map_dims'] == '3d'
        assert {d['id']: d['map_dims'] for d in ok(await api.call('GET', 'datasets'))}[1] == '3d'

    registry_database(scenario)


def test_changing_the_setting_needs_manage_and_one_of_the_three_values(registry_database, server):
    """Rule 4. PATCH: 403 at the edit level, 422 for another value."""

    async def scenario(db):
        api = server(db)
        await set_dims(db, '2d')
        api.who['user'] = VIEWER_OR_EDITOR
        assert (await api.patch('both')).status_code == 403
        api.who['user'] = USER
        for wrong in ('2d+3d', '2D', ''):
            assert (await api.patch(wrong)).status_code == 422, wrong
        assert await db.fetchval('SELECT map_dims FROM datasets WHERE id = 1') == '2d'
        assert ok(await api.patch('both'))['map_dims'] == 'both'

    registry_database(scenario)


@pytest.mark.parametrize(
    'kind, value, removed',
    [
        ('both', '2d', {'2d': [], '3d': ['clip']}),
        ('both', '3d', {'2d': ['clip'], '3d': []}),
        ('both', 'both', {'2d': [], '3d': []}),
        ('flat', '2d', {'2d': [], '3d': ['clip']}),
        ('flat', 'both', {'2d': [], '3d': []}),
    ],
)
def test_a_change_writes_the_setting_alone_and_says_what_the_next_fit_removes(
    registry_database,
    server,
    kind,
    value,
    removed,
):
    """Rule 5. A map with both layouts, or a flat one (which has no 2D layout of its own), changed to each value."""

    async def scenario(db):
        api = server(db)
        await (both_map if kind == 'both' else flat_map)(api, db)
        await rank(db)  # a map is a field with ranked points
        before = (await rows(db), await map_row(db))
        answer = ok(await api.patch(value))
        assert answer['map_dims'] == value and answer['will_remove'] == removed
        assert (await rows(db), await map_row(db)) == before
        # It stays so until the map's next fit, and the dataset's own answer goes on saying it.
        assert ok(await api.call('GET', 'datasets/1'))['will_remove'] == removed

    registry_database(scenario)


def test_a_change_of_the_setting_is_logged_for_followers(registry_database, server):
    """Rule 6."""

    async def scenario(db):
        api = server(db)
        await set_dims(db, '2d')
        await db.execute('UPDATE datasets SET followed = TRUE WHERE id = 1')
        logged = "SELECT count(*) FROM dataset_changes WHERE dataset_id = 1 AND kind = 'settings'"
        ok(await api.patch('2d'))
        assert await db.fetchval(logged) == 0
        ok(await api.patch('both'))
        assert await db.fetchval(logged) == 1

    registry_database(scenario)


def test_the_followers_state_has_the_setting(registry_database, monkeypatch):
    """Rules 6 and 29. A mirror is told it with the other settings."""

    async def scenario(db):
        _, follower = await follower_setup(monkeypatch, db)
        await followers.follow_dataset(follower['id'], 1, followers.FollowOptions(tags='both'), user=USER)
        await set_dims(db, '3d')
        state = await followers.follower_state(1, follower=follower)
        assert state['dataset']['map_dims'] == '3d'

    registry_database(scenario)


async def version_of(api, db, value):
    """A version of dataset 1 made while its setting is `value` and its description 'then'."""
    await set_dims(db, value)
    await db.execute("UPDATE datasets SET description = 'then' WHERE id = 1")
    return ok(await api.call('POST', 'datasets/1/versions', {'name': 'v1'}))['id']


async def revert(api, version_id):
    return ok(await api.call('POST', f'datasets/1/versions/{version_id}/revert', restore_settings='true'))


def test_a_version_records_the_setting_and_a_revert_puts_it_back(registry_database, server):
    """Rule 6."""

    async def scenario(db):
        api = server(db)
        await seed(db)
        version_id = await version_of(api, db, 'both')
        recorded = await db.fetchval(
            "SELECT dataset_snapshot->>'map_dims' FROM dataset_versions WHERE id = $1",
            version_id,
        )
        assert recorded == 'both'
        await set_dims(db, '2d')
        assert ok(await api.call('GET', 'datasets/1/versions/status'))['has_changes'] is True
        await revert(api, version_id)
        assert await db.fetchval('SELECT map_dims FROM datasets WHERE id = 1') == 'both'

    registry_database(scenario)


def test_snapshots_of_which_one_never_recorded_the_setting_are_equal(registry_database):
    """Rule 6a."""

    async def scenario(db):
        base = {'field_registry_version': 1, 'name': 'training', 'fields': []}
        equal = 'SELECT dataset_snapshots_equal($1, $2)'
        for value in ('2d', '3d', 'both'):
            assert await db.fetchval(equal, base, {**base, 'map_dims': value}) is True
            assert await db.fetchval(equal, {**base, 'map_dims': value}, base) is True
        assert await db.fetchval(equal, {**base, 'map_dims': '2d'}, {**base, 'map_dims': '3d'}) is False

    registry_database(scenario)


def test_a_version_from_before_the_setting_reads_unchanged_and_restores_none(registry_database, server):
    """Rules 6a and 36."""

    async def scenario(db):
        api = server(db)
        await seed(db)
        version_id = await version_of(api, db, '3d')
        await db.execute(
            "UPDATE dataset_versions SET dataset_snapshot = dataset_snapshot - 'map_dims' WHERE id = $1",
            version_id,
        )
        assert ok(await api.call('GET', 'datasets/1/versions/status'))['has_changes'] is False
        await db.execute("UPDATE datasets SET description = 'now' WHERE id = 1")
        await revert(api, version_id)
        assert tuple(await db.fetchrow('SELECT map_dims, description FROM datasets WHERE id = 1')) == ('3d', 'then')

    registry_database(scenario)


async def keep_from_3d(api, db, kind):
    """Give the map 'clip' what keeps '3d' off its dataset."""
    if kind == 'managed':
        await db.execute(
            "INSERT INTO embedding_map_state (dataset_id, field_name, model_id) VALUES (1, 'clip', gen_random_uuid())",
        )
    elif kind == 'queued':
        async with db.pool.acquire() as connection, connection.transaction():
            await map_refit.submit(connection, 1, 'clip')
    else:
        body = {'target': 'clip', 'enabled': kind == 'scheduled'}
        ok(await api.call('POST', 'datasets/1/schedules', body), 201)


KEPT_OFF = [('managed', 'managed'), ('scheduled', 'scheduled'), ('switched off', 'scheduled'), ('queued', 'queued')]


@pytest.mark.parametrize('kind, word', KEPT_OFF)
def test_a_revert_keeps_the_present_setting_where_3d_is_refused(registry_database, server, kind, word):
    """Rules 6b, 28c and 36. The revert itself succeeds and says so."""

    async def scenario(db):
        api = server(db)
        await seed(db)
        version_id = await version_of(api, db, '3d')
        await set_dims(db, '2d')
        await db.execute("UPDATE datasets SET description = 'now' WHERE id = 1")
        await keep_from_3d(api, db, kind)
        answer = await revert(api, version_id)
        assert answer['map_dims_kept'] == '2d' and 'map_dims' in json.dumps(answer['warnings']), answer
        assert tuple(await db.fetchrow('SELECT map_dims, description FROM datasets WHERE id = 1')) == ('2d', 'then')

    registry_database(scenario)


# --- The flat view (rules 7 to 11) ---


def test_a_flat_projection_is_nine_numbers_or_none(registry_database):
    """Rule 7."""

    async def scenario(db):
        await db.fetchval("SELECT bump_map_layout(1, 'clip')")
        write = 'UPDATE embedding_layouts SET flat_projection = $1::float8[]'
        await db.execute(write, P)
        await db.execute(write, None)
        for wrong in (P[:8], P + [1.0], []):
            with pytest.raises(asyncpg.CheckViolationError):
                await db.execute(write, wrong)

    registry_database(scenario)


@pytest.mark.parametrize('change', ['made flat', 'made not flat'])
def test_the_flag_and_the_places_are_written_in_one_transaction(registry_database, server, change):
    """Rule 8. Where the write of flat_projection fails, no place is written either."""

    async def scenario(db):
        api = server(db)
        if change == 'made flat':
            await seed(db)
            await set_dims(db, '3d')
            ok(await api.up2(two_d(range(1, 9))))
            test = 'NEW.flat_projection IS NOT NULL'
        else:
            await flat_map(api, db)
            test = 'NEW.flat_projection IS NULL'
        before = (await rows(db), await map_row(db))
        await db.execute(
            'CREATE FUNCTION spec_refuse() RETURNS trigger LANGUAGE plpgsql AS '
            f"$$BEGIN IF {test} THEN RAISE 'spec'; END IF; RETURN NEW; END$$",
        )
        await db.execute(
            'CREATE TRIGGER spec_refuse BEFORE UPDATE ON embedding_layouts FOR EACH ROW EXECUTE FUNCTION spec_refuse()',
        )
        if change == 'made flat':
            response = await api.up3(three_d(range(1, 9)), map_dims='3d', projection=P)
        else:
            response = await api.up2(two_d(range(1, 9)))
        assert response.status_code >= 400, response.text
        assert (await rows(db), await map_row(db)) == before

    registry_database(scenario)


BROKEN = {
    'a direction of length 0.9': P[:3] + [0.54, 0.72, 0.0] + P[6:],
    'not at right angles': P[:6] + [0.6, 0.8, 0.0],
    'a NaN': [float('nan')] + P[1:],
    'eight numbers': P[:8],
}


@pytest.mark.parametrize('projection', BROKEN.values(), ids=BROKEN.keys())
def test_a_projection_that_comes_in_broken_is_refused(registry_database, server, projection):
    """Rules 10 and 34."""

    async def scenario(db):
        api = server(db)
        await seed(db)
        await set_dims(db, '3d')
        response = await api.up3(three_d(range(1, 9)), map_dims='3d', projection=projection)
        assert 400 <= response.status_code < 500, (response.status_code, response.text)
        assert await rows(db) == {} and (await map_row(db))[2] is None

    registry_database(scenario)


def test_a_projection_within_the_tolerance_is_taken(registry_database, server):
    """Rule 10."""

    async def scenario(db):
        api = server(db)
        nearly = P[:3] + [0.6 * (1 + 5e-7), 0.8 * (1 + 5e-7), 0.0] + P[6:]
        await flat_map(api, db, projection=nearly)
        assert (await map_row(db))[2] == pytest.approx(nearly, abs=1e-12)

    registry_database(scenario)


def test_the_computed_projection_looks_along_the_widest_spread_the_same_way_each_time(registry_database, server):
    """Rules 10, 17 and 34. Widest in y, then x, then z; the sign makes each direction's largest component positive.
    The same layout stored again, its points in the other order, gives the same nine numbers."""
    places = {i: (10.0 * ((i * 7) % 11 - 5) / 5, 100.0 - 25.0 * i, ((i * 5) % 7 - 3) / 10) for i in range(1, 9)}

    async def scenario(db):
        api = server(db)
        await seed(db)
        await set_dims(db, '3d')
        ok(await api.up3(places, map_dims='3d'))
        first = (await map_row(db))[2]
        assert_sound(first, places.values())
        u, v = first[3:6], first[6:]
        assert u[1] > 0.99 and v[0] > 0.99
        assert max(u, key=abs) > 0 and max(v, key=abs) > 0
        assert_view(await rows(db), first)

        await db.execute('DELETE FROM embedding_coordinates')
        await db.execute('DELETE FROM embedding_layouts')
        ok(await api.up3(dict(reversed(list(places.items()))), map_dims='3d'))
        assert (await map_row(db))[2] == pytest.approx(first, abs=1e-9)

    registry_database(scenario)


@pytest.mark.parametrize('shape', ['one point', 'one line'])
def test_a_layout_with_no_width_still_gets_two_sound_directions(registry_database, server, shape):
    """Rule 10."""
    places = {i: (float(i if shape == 'one line' else 1), 2.0, 3.0) for i in range(1, 9)}

    async def scenario(db):
        api = server(db)
        await seed(db)
        await set_dims(db, '3d')
        ok(await api.up3(places, map_dims='3d'))
        projection = (await map_row(db))[2]
        assert_sound(projection, places.values())
        assert_view(await rows(db), projection)

    registry_database(scenario)


def test_the_answers_say_which_maps_are_flat(registry_database, server):
    """Rule 11. The map's answer in both forms, and the dataset's."""

    async def scenario(db):
        api = server(db)
        await flat_map(api, db)
        await seed(db, field='dino')
        ok(await api.up2(two_d(range(1, 9)), field='dino'))
        query = 'datasets/1/embeddings/query'
        for field, flat in (('clip', True), ('dino', False)):
            body = {'field': field, 'sample_pct': 100}
            assert ok(await api.call('POST', query, body))['flat'] is flat
            packed = await api.call('POST', query, body, format='bin')
            assert unpacked(SimpleNamespace(body=packed.content))[0]['flat'] is flat
        assert ok(await api.call('GET', 'datasets/1'))['flat_maps'] == ['clip']

    registry_database(scenario)


# --- A fit's request (the paragraph before rule 12) ---


@pytest.mark.parametrize('writer', ['coordinates', 'coordinates3', 'layout-complete', 'reduce'])
def test_a_request_of_a_fit_that_started_under_another_setting_is_refused(
    registry_database,
    server,
    monkeypatch,
    writer,
):
    """Rule 12 (the paragraph before it). 409, and nothing written."""
    fits = fit_stand_in(monkeypatch)

    async def scenario(db):
        api = server(db)
        await both_map(api, db)
        layout_id, layout3_id, _ = await map_row(db)
        before = (await rows(db), await map_row(db))
        if writer == 'coordinates':
            response = await api.up2(two_d(range(1, 9), shift=5), map_dims='2d')
        elif writer == 'coordinates3':
            response = await api.up3(three_d(range(1, 9), shift=5), map_dims='3d')
        elif writer == 'layout-complete':
            response = await api.complete('2d', layout_id, layout3_id)
        else:
            response = await api.reduce(map_dims='2d')
        refused(response, 409, CHANGED)
        assert (await rows(db), await map_row(db)) == before and fits == []

    registry_database(scenario)


def test_the_servers_own_store_is_refused_when_the_setting_changed_during_the_fit(
    registry_database,
    server,
    monkeypatch,
):
    """Rule 12 (the paragraph before it, the server's own store)."""

    async def scenario(db):
        api = server(db)
        await both_map(api, db)
        before = (await rows(db), await map_row(db))
        loop = asyncio.get_running_loop()
        fit_stand_in(monkeypatch, lambda: asyncio.run_coroutine_threadsafe(set_dims(db, '2d'), loop).result(120))
        refused(await api.reduce(), 409, CHANGED)
        assert (await rows(db), await map_row(db)) == before

    registry_database(scenario)


# --- What a fit writes, and the server's writers (rules 12 to 18) ---


def test_uploads_and_re_ranks_of_a_2d_fit_drop_no_3d_place(registry_database, server, monkeypatch):
    """Rules 12, 21 and 33. Only the fit's last call drops: not the upload, a re-rank by hand, the statement of
    scripts/backfill_viz_rank.py, or a mirror's rank step."""

    async def scenario(db):
        api = server(db)
        await both_map(api, db)
        await set_dims(db, '2d')
        places = {i: row[2:] for i, row in (await rows(db)).items()}
        layout3_id = (await map_row(db))[1]

        async def untouched():
            assert {i: row[2:] for i, row in (await rows(db)).items()} == places
            assert (await map_row(db))[1] == layout3_id

        ok(await api.up2(two_d(range(1, 9), shift=5), map_dims='2d'))
        await untouched()
        ok(await api.call('POST', 'datasets/1/embeddings/recompute-viz-rank', field_name='clip', full='true'))
        await untouched()
        await db.fetchval('SELECT recompute_viz_rank($1, $2, TRUE)', 1, 'clip')
        await untouched()
        await db.execute('UPDATE embedding_viz_meta SET rank_stale = TRUE')
        mirror_ranks = {'ranks': {'1': [{'field_name': 'clip', 'rank_stale': False}]}}
        step = await follower_sync.rank_step(db.pool, {'dataset_id': 1}, mirror_ranks)
        async with db.pool.acquire() as connection, connection.transaction():
            await step.publish(connection)
        await untouched()

    registry_database(scenario)


def test_a_3d_fit_by_the_server_makes_a_flat_map_with_two_new_ids_and_no_2d_fit(
    registry_database,
    server,
    monkeypatch,
):
    """Rules 13, 15 and 18. Three components over every vector of the field, also those not on the map yet."""
    fits = fit_stand_in(monkeypatch)

    async def scenario(db):
        api = server(db)
        await both_map(api, db, n=8, vectors=10)
        old = await map_row(db)
        await set_dims(db, '3d')
        ok(await api.reduce())
        stored = await rows(db)
        layout_id, layout3_id, projection = await map_row(db)
        assert fits == [3] and sorted(stored) == list(range(1, 11))
        assert layout_id not in (None, old[0]) and layout3_id not in (None, old[1])
        assert_sound(projection, (row[2:] for row in stored.values()))
        assert_view(stored, projection)

    registry_database(scenario)


def test_a_fit_of_both_by_the_server_makes_two_layouts_of_their_own_2d_first(
    registry_database,
    server,
    monkeypatch,
):
    """Rules 14, 15 and 18."""
    fits = fit_stand_in(monkeypatch)

    async def scenario(db):
        api = server(db)
        await flat_map(api, db)
        old = await map_row(db)
        await set_dims(db, 'both')
        ok(await api.reduce())
        layout_id, layout3_id, projection = await map_row(db)
        stored = await rows(db)
        assert fits == [2, 3] and projection is None
        assert layout_id not in (None, old[0], layout3_id) and layout3_id not in (None, old[1])
        assert all(row[0] >= 1000 and row[1] <= 4 and row[2] >= 1000 for row in stored.values()) and len(stored) == 8

    registry_database(scenario)


@pytest.mark.parametrize('dims', [2, 3])
def test_dims_on_a_both_dataset_fits_that_one_layout(registry_database, server, monkeypatch, dims):
    """Rules 18 and 24."""
    fits = fit_stand_in(monkeypatch)

    async def scenario(db):
        api = server(db)
        await both_map(api, db)
        ok(await api.reduce(dims=dims))
        assert fits == [dims] and (await map_row(db))[2] is None

    registry_database(scenario)


@pytest.mark.parametrize('setting, dims', [('2d', 3), ('3d', 2)])
def test_dims_naming_a_layout_the_setting_lacks_is_refused_with_what_to_do(
    registry_database,
    server,
    monkeypatch,
    setting,
    dims,
):
    """Rule 18. 422: the setting, who can change it and how."""
    fits = fit_stand_in(monkeypatch)

    async def scenario(db):
        api = server(db)
        await seed(db)
        await set_dims(db, setting)
        refused(await api.reduce(dims=dims), 422, setting, 'manage', 'map_dims')
        assert fits == [] and await rows(db) == {}

    registry_database(scenario)


def test_a_2d_fit_by_the_server_ends_by_dropping_the_3d_layout(registry_database, server, monkeypatch):
    """Rules 18 and 12."""
    fits = fit_stand_in(monkeypatch)

    async def scenario(db):
        api = server(db)
        await both_map(api, db)
        await set_dims(db, '2d')
        ok(await api.reduce())
        stored = await rows(db)
        assert fits == [2] and len(stored) == 8
        assert all(row[0] >= 1000 and row[2:] == (None, None, None) for row in stored.values())
        assert (await map_row(db))[1:] == (None, None)

    registry_database(scenario)


def test_a_point_the_servers_3d_fit_did_not_cover_is_deleted_and_queued(registry_database, server, monkeypatch):
    """Rule 18. A sample whose vector came during the fit, put onto the flat map meanwhile."""

    async def late(db):
        await db.execute("INSERT INTO samples(id,dataset_id,filepath,media_type) VALUES (9,1,'image-9','image')")
        await db.execute(
            "INSERT INTO embeddings(dataset_id,sample_id,field_name,vector) VALUES (1,9,'clip','[1,2,3]')",
        )
        await db.execute(
            'INSERT INTO embedding_coordinates(sample_id,field_name,x,y,dataset_id,x3,y3,z3) '
            "VALUES (9,'clip',1,1,1,1,1,1)",
        )

    async def scenario(db):
        api = server(db)
        await flat_map(api, db)
        loop = asyncio.get_running_loop()
        fit_stand_in(monkeypatch, lambda: asyncio.run_coroutine_threadsafe(late(db), loop).result(120))
        ok(await api.reduce())
        assert sorted(await rows(db)) == list(range(1, 9))
        assert 9 in await pending(db)

    registry_database(scenario)


def test_a_whole_2d_layout_onto_a_map_that_is_not_flat_is_stored_as_before(registry_database, server):
    """Rule 16a. With the keys the answer adds."""

    async def scenario(db):
        api = server(db)
        await both_map(api, db)
        old = await map_row(db)
        answer = ok(await api.up2(two_d(range(1, 9), shift=5)))
        new = await map_row(db)
        assert new[0] != old[0] and new[1] == old[1]
        assert (answer['layout_id'], answer['layout3_id'], answer['flat']) == (new[0], new[1], False)
        assert {i: row[:2] for i, row in (await rows(db)).items()} == two_d(range(1, 9), shift=5)

    registry_database(scenario)


@pytest.mark.parametrize('map_dims', ['2d', 'both', None])
def test_a_whole_2d_layout_onto_a_flat_map_makes_it_an_ordinary_map(registry_database, server, map_dims):
    """Rules 16b and 26. A fit of '2d' or 'both', or somebody's own upload (an older SDK) on the '3d' dataset."""

    async def scenario(db):
        api = server(db)
        await flat_map(api, db)
        old = await map_row(db)
        places = {i: row[2:] for i, row in (await rows(db)).items()}
        if map_dims:
            await set_dims(db, map_dims)
        answer = ok(await api.up2(two_d(range(1, 9)), map_dims=map_dims))
        layout_id, layout3_id, projection = await map_row(db)
        assert projection is None and layout_id != old[0] and layout3_id == old[1]
        assert (answer['layout_id'], answer['layout3_id'], answer['flat']) == (layout_id, layout3_id, False)
        stored = await rows(db)
        assert {i: row[:2] for i, row in stored.items()} == two_d(range(1, 9))
        assert {i: row[2:] for i, row in stored.items()} == places

    registry_database(scenario)


def test_projected_points_are_refused_on_a_flat_map(registry_database, server):
    """Rule 16c."""

    async def scenario(db):
        api = server(db)
        await flat_map(api, db)
        before = (await rows(db), await map_row(db))
        refused(await api.up2(two_d([1, 2]), versions=True), 409, FLAT_REFUSAL)
        assert (await rows(db), await map_row(db)) == before

    registry_database(scenario)


def test_somebodys_upload_that_only_adds_points_to_a_flat_map_is_refused(registry_database, server):
    """Rule 16d."""

    async def scenario(db):
        api = server(db)
        await flat_map(api, db, vectors=10)
        before = (await rows(db), await map_row(db))
        refused(await api.up2(two_d([9, 10])), 409, FLAT_REFUSAL)
        assert (await rows(db), await map_row(db)) == before

    registry_database(scenario)


def test_a_fits_first_batch_of_new_points_only_is_not_refused(registry_database, server):
    """Rules 16b and 16d. A fit's request is never judged by d: a real 2D layout is arriving."""

    async def scenario(db):
        api = server(db)
        await flat_map(api, db, vectors=10)
        old = await map_row(db)
        await set_dims(db, '2d')
        assert ok(await api.up2(two_d([9, 10]), map_dims='2d'))['flat'] is False
        layout_id, _, projection = await map_row(db)
        assert projection is None and layout_id != old[0] and sorted(await rows(db)) == list(range(1, 11))

    registry_database(scenario)


@pytest.mark.parametrize('setting', ['2d', 'both'])
def test_3d_places_onto_a_map_that_is_not_flat_go_to_existing_rows(registry_database, server, setting):
    """Rule 17a."""

    async def scenario(db):
        api = server(db)
        await seed(db, 10)
        await set_dims(db, setting)
        ok(await api.up2(two_d(range(1, 9))))
        layout_id = (await map_row(db))[0]
        answer = ok(await api.up3(three_d(range(1, 11)), map_dims=setting))
        assert (answer['updated'], answer['not_on_map'], answer['flat']) == (8, 2, False)
        assert await rows(db) == {i: two_d([i])[i] + three_d([i])[i] for i in range(1, 9)}
        now = await map_row(db)
        assert now[0] == layout_id and now[1] is not None and now[2] is None
        assert (answer['layout_id'], answer['layout3_id']) == now[:2]

    registry_database(scenario)


@pytest.mark.parametrize('start', ['empty', 'flat'])
def test_3d_places_on_a_3d_dataset_insert_the_missing_rows_with_their_view(registry_database, server, start):
    """Rule 17b."""

    async def scenario(db):
        api = server(db)
        await seed(db, 10)
        await set_dims(db, '3d')
        if start == 'flat':
            ok(await api.up3(three_d(range(1, 7)), map_dims='3d', projection=P))
        answer = ok(await api.up3(three_d(range(1, 11)), map_dims='3d', projection=P))
        stored = await rows(db)
        layout_id, layout3_id, projection = await map_row(db)
        assert sorted(stored) == list(range(1, 11)) and projection == P and answer['not_on_map'] == 0
        assert (answer['layout_id'], answer['layout3_id'], answer['flat']) == (layout_id, layout3_id, True)
        assert layout_id is not None and layout3_id is not None
        assert_view(stored, P)
        assert {i: row[2:] for i, row in stored.items()} == three_d(range(1, 11))

    registry_database(scenario)


def test_3d_places_make_a_2d_map_of_a_3d_dataset_flat(registry_database, server):
    """Rules 17c and 17 (which projection: computed from the request's places). Rows not named keep their x, y."""

    async def scenario(db):
        api = server(db)
        await seed(db, 10)
        ok(await api.up2(two_d(range(1, 9))))
        old = await map_row(db)
        await set_dims(db, '3d')
        sent = three_d([1, 2, 3, 4, 5, 6, 9, 10])
        assert ok(await api.up3(sent, map_dims='3d'))['flat'] is True
        stored = await rows(db)
        layout_id, layout3_id, projection = await map_row(db)
        assert layout_id not in (None, old[0]) and layout3_id is not None
        assert sorted(stored) == list(range(1, 11))
        assert_sound(projection, sent.values())
        assert_view(stored, projection, sent)
        assert {i: stored[i] for i in (7, 8)} == {i: two_d([i])[i] + (None,) * 3 for i in (7, 8)}

    registry_database(scenario)


@pytest.mark.parametrize('setting', ['2d', 'both'])
def test_3d_places_onto_a_flat_map_after_the_setting_changed_keep_it_flat(registry_database, server, setting):
    """Rule 17d. No row is inserted."""

    async def scenario(db):
        api = server(db)
        await flat_map(api, db, vectors=10)
        await set_dims(db, setting)
        old = await map_row(db)
        ok(await api.up3(three_d(range(1, 9)), map_dims=setting))
        assert await map_row(db) == old  # nothing moved
        answer = ok(await api.up3(three_d(range(1, 11), shift=4), map_dims=setting))
        layout_id, layout3_id, projection = await map_row(db)
        stored = await rows(db)
        assert answer['not_on_map'] == 2 and answer['flat'] is True and sorted(stored) == list(range(1, 9))
        assert projection == P and layout_id != old[0] and layout3_id != old[1]
        assert_view(stored, P)
        assert stored[1][2:] == three_d([1], shift=4)[1]

    registry_database(scenario)


def test_without_the_nine_numbers_a_flat_map_keeps_its_view_and_with_others_starts_a_layout(
    registry_database,
    server,
):
    """Rule 17 (which projection)."""

    async def scenario(db):
        api = server(db)
        await flat_map(api, db)
        ok(await api.up3(three_d(range(1, 9), shift=4), map_dims='3d'))
        assert (await map_row(db))[2] == P
        assert_view(await rows(db), P)
        old = await map_row(db)
        # The same places seen another way: a new layout, both ids, though no 3D place moved.
        ok(await api.up3(three_d(range(1, 9), shift=4), map_dims='3d', projection=Q))
        layout_id, layout3_id, projection = await map_row(db)
        assert projection == Q and layout_id != old[0] and layout3_id != old[1]
        assert_view(await rows(db), Q)

    registry_database(scenario)


def test_an_empty_map_does_not_take_up_an_old_projection(registry_database, server):
    """Rule 17 (which projection)."""

    async def scenario(db):
        api = server(db)
        await flat_map(api, db)
        await db.execute('DELETE FROM embedding_coordinates')
        sent = three_d(range(1, 9), shift=4)
        ok(await api.up3(sent, map_dims='3d'))
        projection = (await map_row(db))[2]
        assert_sound(projection, sent.values())
        assert_view(await rows(db), projection)

    registry_database(scenario)


# --- Placement, deletes and vector changes (rules 19, 20, 32) ---


async def add_vectors(db, vectors):
    """Samples with these vectors on 'clip': {sample id: vector}."""
    ids = list(vectors)
    await db.execute(
        "INSERT INTO samples(id,dataset_id,filepath,media_type) "
        "SELECT i,1,'image-' || i,'image' FROM unnest($1::int[]) i",
        ids,
    )
    await db.execute(
        "INSERT INTO embeddings(dataset_id,sample_id,field_name,vector) "
        "SELECT 1,i,'clip',v::vector FROM unnest($1::int[],$2::text[]) u(i,v)",
        ids,
        [str([float(n) for n in vectors[i]]) for i in ids],
    )


async def clustered_flat_map(db, projection=P):
    """A flat map written as stored: 60 clusters of 5 points, the clusters' 3D places scattered, so that the
    neighbours of a sample between clusters are picked over differently in 3D and in the view. Returns the cluster
    centres of the vectors."""
    rng = np.random.default_rng(3)
    centres = rng.normal(size=(60, 8)) * 3
    spots = rng.uniform(-10, 10, size=(60, 3))
    ids = list(range(1, 301))
    await add_vectors(db, {i: centres[(i - 1) % 60] + rng.normal(scale=0.2, size=8) for i in ids})
    for i in ids:
        place = [float(n) for n in spots[(i - 1) % 60] + rng.normal(scale=0.2, size=3)]
        await db.execute(
            'INSERT INTO embedding_coordinates(sample_id,field_name,x,y,dataset_id,x3,y3,z3) '
            "VALUES ($1,'clip',$2,$3,1,$4,$5,$6)",
            i,
            *view(place, projection),
            *place,
        )
    await db.execute(
        'INSERT INTO embedding_layouts(dataset_id,field_name,layout_id,layout3_id,flat_projection) '
        "VALUES (1,'clip',gen_random_uuid(),gen_random_uuid(),$1)",
        projection,
    )
    await db.execute("SELECT recompute_viz_rank(1,'clip',TRUE)")
    return centres


async def place_waiting(db):
    [job] = await map_placement.schedule_placements(db.pool)
    finished = await run_to_end(db, await placer(db), job)
    assert finished['state'] == 'succeeded', finished['error']
    return finished['result']


def between(centres, ids):
    rng = np.random.default_rng(4)
    return {i: centres[rng.choice(len(centres), size=3, replace=False)].mean(axis=0) for i in ids}


def test_a_new_sample_on_a_flat_map_of_sixty_clusters_is_at_the_view_of_its_3d_place(registry_database, server):
    """Rules 19b, 9 and 32."""

    async def scenario(db):
        server(db)
        centres = await clustered_flat_map(db)
        new = list(range(1001, 1061))
        await add_vectors(db, between(centres, new))
        assert await place_waiting(db) == {'placed': 60, 'without_neighbours': 0}
        assert_view(await rows(db), P, new)

    registry_database(scenario)


def test_a_placement_reads_the_projection_where_it_stores_the_row(registry_database, server, monkeypatch):
    """Rules 9 and 19b. The projection changes between the neighbours' look-up and the write."""
    fence = check_map_fence

    async def scenario(db):
        server(db)
        centres = await clustered_flat_map(db)
        await add_vectors(db, between(centres, [1001]))

        async def change_first(connection, *args):
            await connection.execute('UPDATE embedding_layouts SET flat_projection = $1::float8[]', Q)
            return await fence(connection, *args)

        monkeypatch.setattr(map_placement, 'check_map_fence', change_first)
        await place_waiting(db)
        assert_view(await rows(db), Q, [1001])

    registry_database(scenario)


def test_a_new_sample_with_no_3d_neighbour_gets_no_row_and_stays_queued(registry_database, server):
    """Rule 19b."""

    async def scenario(db):
        server(db)
        centres = await clustered_flat_map(db)
        await db.execute('UPDATE embedding_coordinates SET x3 = NULL, y3 = NULL, z3 = NULL')
        await add_vectors(db, between(centres, [1001]))
        assert await place_waiting(db) == {'placed': 0, 'without_neighbours': 1}
        assert 1001 not in await rows(db) and 1001 in await pending(db)

    registry_database(scenario)


def test_a_sample_whose_vector_changed_is_placed_again_at_the_view_of_its_3d_place(registry_database, server):
    """Rules 20 and 19b."""

    async def scenario(db):
        server(db)
        centres = await clustered_flat_map(db)
        # Between clusters, as the new samples above: at a cluster's middle the 2D and the 3D placement take the same
        # neighbours, and a view of their mean is the mean of their views.
        await db.execute(
            'UPDATE embeddings SET vector = $1::vector WHERE sample_id = 1',
            str([float(n) for n in between(centres, [1])[1]]),
        )
        assert 1 not in await rows(db) and 1 in await pending(db)
        await place_waiting(db)
        assert_view(await rows(db), P, [1])

    registry_database(scenario)


def test_a_queued_sample_that_still_has_its_row_ends_at_the_view_of_its_stored_place(registry_database, server):
    """Rule 9, the conflict. Whichever of the two the placement writes there, the 3D place with its view or
    nothing: never a new x, y beside the 3D place that was stored."""

    async def scenario(db):
        server(db)
        centres = await clustered_flat_map(db)
        await db.execute(
            'UPDATE embeddings SET vector = $1::vector WHERE sample_id = 1',
            str([float(n) for n in between(centres, [1])[1]]),
        )
        # Its row is gone and it is queued (rule 20). The row comes back before the placement runs, as from a writer
        # that raced it, far from where its neighbours are.
        place = (50.0, -40.0, 30.0)
        await db.execute(
            'INSERT INTO embedding_coordinates(sample_id,field_name,x,y,dataset_id,x3,y3,z3) '
            "VALUES (1,'clip',$1,$2,1,$3,$4,$5)",
            *view(place, P),
            *place,
        )
        await db.execute(
            'INSERT INTO embedding_projection_pending (sample_id, field_name, dataset_id) '
            "VALUES (1, 'clip', 1) ON CONFLICT DO NOTHING",
        )
        await place_waiting(db)
        assert_view(await rows(db), P, [1])

    registry_database(scenario)


def test_a_whole_field_delete_clears_the_flat_projection(registry_database, server, monkeypatch):
    """Rule 20."""

    async def scenario(db):
        api = server(db)
        monkeypatch.setattr(datasets, 'db', db)
        await flat_map(api, db)
        await datasets.bulk_delete_embeddings(1, 'clip', datasets.BulkTargetRequest(filters={}), USER)
        await finish(db)
        assert (await map_row(db))[1:] == (None, None)

    registry_database(scenario)


# --- The fit's last call (rules 21, 22, 33) ---


RANKS = "SELECT count(*) FROM embedding_viz_rank WHERE field_name = 'clip'"
META = "SELECT occupied_cells, rank_stale, total_points FROM embedding_viz_meta WHERE field_name = 'clip'"


async def ready_for_2d_drop(api, db, ranked=False):
    """A 'both' map changed to '2d' whose new 2D layout is uploaded: what the last call answers to. `ranked`: with
    its eight rank rows, as a map that people have looked at has them."""
    await both_map(api, db)
    await set_dims(db, '2d')
    layout_id = ok(await api.up2(two_d(range(1, 9), shift=5), map_dims='2d'))['layout_id']
    if ranked:
        await rank(db)
    return layout_id


async def rank(db):
    await db.fetchval("SELECT recompute_viz_rank(1, 'clip', TRUE)")
    occupied, _, total = await db.fetchrow(META)
    assert occupied > 0 and total == 8 and await db.fetchval(RANKS) == 8


async def no_rank_can_be_made(db):
    """From here on the rank of a map fails."""
    await db.execute(
        "CREATE FUNCTION spec_no_rank() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN RAISE 'spec'; END$$",
    )
    await db.execute(
        'CREATE TRIGGER spec_no_rank BEFORE INSERT ON embedding_viz_rank FOR EACH ROW EXECUTE FUNCTION spec_no_rank()',
    )


async def shown(api):
    """How many points of the map the scatter is given."""
    answer = ok(await api.call('POST', 'datasets/1/embeddings/query', {'field': 'clip', 'sample_pct': 100}))
    return len(answer['points'])


@pytest.mark.parametrize('start', ['both', 'flat'])
def test_the_last_call_of_a_2d_fit_drops_the_3d_layout_and_ranks(registry_database, server, start):
    """Rules 21a (2d), 21b and 33. A region drawn on the 3D layout is stale afterwards."""

    async def scenario(db):
        api = server(db)
        await (both_map if start == 'both' else flat_map)(api, db)
        drawn = region((FRONT, WHOLE), layout3_id=(await map_row(db))[1])
        await set_dims(db, '2d')
        layout_id = ok(await api.up2(two_d(range(1, 9), shift=5), map_dims='2d'))['layout_id']
        answer = ok(await api.complete('2d', layout_id))
        assert answer == {'dropped': True, 'reason': None, 'removed': 8, 'ranked': True}
        assert await rows(db) == {i: two_d([i], shift=5)[i] + (None,) * 3 for i in range(1, 9)}
        assert await map_row(db) == (layout_id, None, None)
        assert await db.fetchval('SELECT count(*) FROM embedding_viz_rank') == 8
        assert await db.fetchval('SELECT count(x3) FROM embedding_viz_rank') == 0
        stale = await stale_lassos.stale_maps(db, 1, drawn)
        assert stale + await stale_lassos.maps_without_3d_layout(db, 1, drawn) == ['clip']
        assert await found(db, drawn) == set()

    registry_database(scenario)


@pytest.mark.parametrize('setting', ['2d', '3d'])
def test_a_last_call_whose_ids_are_no_longer_the_maps_drops_nothing(registry_database, server, setting):
    """Rule 21a. A warning, not an error."""

    async def scenario(db):
        api = server(db)
        if setting == '2d':
            layout_id, layout3_id = await ready_for_2d_drop(api, db), None
            ok(await api.up2(two_d(range(1, 9), shift=9)))  # another fit's layout
        else:
            await flat_map(api, db)
            layout_id, layout3_id, _ = await map_row(db)
            await db.execute('UPDATE embedding_coordinates SET x = x + 1 WHERE sample_id = 8')
            ok(await api.up3(three_d(range(1, 8), shift=4), map_dims='3d'))
        before = (await rows(db), await map_row(db))
        answer = ok(await api.complete(setting, layout_id, layout3_id))
        assert answer['dropped'] is False and answer['reason'] and answer['removed'] == 0
        assert (await rows(db), await map_row(db)) == before

    registry_database(scenario)


def test_the_last_call_of_a_3d_fit_deletes_what_is_not_the_view_of_its_own_place(registry_database, server):
    """Rules 21a (3d), 21b and 33. A row with no 3D place, one whose x is not its view, and two that the new fit,
    with a new projection, did not cover: all deleted and queued."""

    async def scenario(db):
        api = server(db)
        await flat_map(api, db, n=10)
        answer = ok(await api.up3(three_d(range(1, 9), shift=4), map_dims='3d', projection=Q))
        await db.execute('UPDATE embedding_coordinates SET x3 = NULL, y3 = NULL, z3 = NULL WHERE sample_id = 1')
        await db.execute('UPDATE embedding_coordinates SET x = x + 1e-6 WHERE sample_id = 2')
        answer = ok(await api.complete('3d', answer['layout_id'], answer['layout3_id']))
        assert answer['dropped'] is True and answer['removed'] == 4 and answer['ranked'] is True
        stored = await rows(db)
        assert sorted(stored) == [3, 4, 5, 6, 7, 8] and {1, 2, 9, 10} <= await pending(db)
        ranked = await db.fetch('SELECT sample_id, x, y FROM embedding_viz_rank')
        assert sorted(r[0] for r in ranked) == sorted(stored)
        for sample_id, x, y in ranked:
            assert (x, y) == pytest.approx(stored[sample_id][:2], rel=1e-6, abs=1e-5)

    registry_database(scenario)


def test_a_row_the_fit_did_not_cover_stays_where_the_projection_is_the_same(registry_database, server):
    """Rules 21a (3d, the blind spot) and 33."""

    async def scenario(db):
        api = server(db)
        await flat_map(api, db)
        answer = ok(await api.up3(three_d(range(1, 7), shift=4), map_dims='3d', projection=P))
        kept = {i: row for i, row in (await rows(db)).items() if i > 6}
        answer = ok(await api.complete('3d', answer['layout_id'], answer['layout3_id']))
        assert answer['removed'] == 0
        assert {i: row for i, row in (await rows(db)).items() if i > 6} == kept and len(kept) == 2

    registry_database(scenario)


@pytest.mark.parametrize('stored, ranked', [(('layout_id', 'layout3_id'), True), (('layout3_id',), None)])
def test_the_last_call_on_both_removes_nothing_and_ranks_only_2d_places(registry_database, server, stored, ranked):
    """Rules 21a (both) and 21b. A fit of the 3D layout alone is not ranked."""

    async def scenario(db):
        api = server(db)
        await both_map(api, db)
        layout_id, layout3_id, _ = await map_row(db)
        ids = {'layout_id': layout_id, 'layout3_id': layout3_id}
        before = await rows(db)
        answer = ok(await api.complete('both', **{name: ids[name] for name in stored}))
        assert answer['removed'] == 0 and answer['ranked'] is ranked
        assert (answer['dropped'], answer['reason']) == (False, None)
        assert await rows(db) == before and await map_row(db) == (layout_id, layout3_id, None)
        assert await db.fetchval('SELECT count(*) FROM embedding_viz_rank') == (8 if ranked else 0)

    registry_database(scenario)


def test_a_rank_that_fails_leaves_the_drop_done_and_the_map_drawn_from_its_coordinates(registry_database, server):
    """Rules 21, 21a and 21b. Two transactions. The map is not empty meanwhile: its ranks are deleted with the mark
    that it has none (no occupied cell, stale, its count of points kept), so it is drawn from the coordinates."""

    async def scenario(db):
        api = server(db)
        layout_id = await ready_for_2d_drop(api, db, ranked=True)
        await no_rank_can_be_made(db)
        answer = ok(await api.complete('2d', layout_id))
        assert answer['ranked'] is False and answer['dropped'] is True
        assert 'rank it again without fitting' in json.dumps(answer)
        assert all(row[2:] == (None,) * 3 for row in (await rows(db)).values())
        assert (await map_row(db))[1] is None
        assert await db.fetchval(RANKS) == 0
        assert tuple(await db.fetchrow(META)) == (0, True, 8)
        assert await shown(api) == 8

    registry_database(scenario)


def test_a_3d_drop_whose_rank_fails_still_shows_the_rows_it_kept(registry_database, server):
    """Rules 21a (3d) and 21b. A ranked flat map, two rows off, the rank failing: the six others are shown."""

    async def scenario(db):
        api = server(db)
        await flat_map(api, db)
        layout_id, layout3_id, _ = await map_row(db)
        await rank(db)
        await db.execute('UPDATE embedding_coordinates SET x = x + 1 WHERE sample_id IN (7, 8)')
        await no_rank_can_be_made(db)
        answer = ok(await api.complete('3d', layout_id, layout3_id))
        assert (answer['dropped'], answer['removed'], answer['ranked']) == (True, 2, False)
        assert sorted(await rows(db)) == [1, 2, 3, 4, 5, 6]
        assert await shown(api) == 6

    registry_database(scenario)


def test_the_2d_drop_asks_for_free_space_before_it_deletes_anything(registry_database, server, monkeypatch):
    """Rule 21a. Its refusal leaves the places, the layout ids and the ranks as they were; the fit's places are
    stored, so the map is ranked all the same and the answer says what stayed."""

    async def scenario(db):
        api = server(db)
        layout_id = await ready_for_2d_drop(api, db, ranked=True)
        before = (await rows(db), await map_row(db), await db.fetchval(RANKS), tuple(await db.fetchrow(META)))
        # Refused for the removal, granted for the rank after it.
        asked = AsyncMock(side_effect=[HTTPException(status_code=507, detail='the disk is full'), None])
        monkeypatch.setattr(embeddings, 'require_free_space', asked)
        answer = ok(await api.complete('2d', layout_id))
        assert (answer['dropped'], answer['removed'], answer['ranked']) == (False, 0, True)
        assert 'the disk is full' in answer['reason'] and asked.await_count == 2
        assert (await rows(db), await map_row(db), await db.fetchval(RANKS), tuple(await db.fetchrow(META))) == before

    registry_database(scenario)


@pytest.mark.parametrize('setting', ['2d', '3d'])
def test_a_last_call_with_nothing_to_drop_touches_no_rank(registry_database, server, setting):
    """Rule 21a. A '2d' map with no 3D layout, a flat map none of whose rows is off: the ranks are not deleted before
    the rank itself, so a rank that fails leaves them as they were and the map as it was shown."""

    async def scenario(db):
        api = server(db)
        if setting == '2d':
            await seed(db)
            await set_dims(db, '2d')
            ids = {'layout_id': ok(await api.up2(two_d(range(1, 9)), map_dims='2d'))['layout_id']}
        else:
            await flat_map(api, db)
            layout_id, layout3_id, _ = await map_row(db)
            ids = {'layout_id': layout_id, 'layout3_id': layout3_id}
        await rank(db)
        ranks = 'SELECT sample_id, rank FROM embedding_viz_rank ORDER BY sample_id'
        before = (await rows(db), await map_row(db), [tuple(r) for r in await db.fetch(ranks)])
        await no_rank_can_be_made(db)
        answer = ok(await api.complete(setting, **ids))
        assert answer['dropped'] is False and answer['removed'] == 0 and answer['ranked'] is False
        assert (await rows(db), await map_row(db), [tuple(r) for r in await db.fetch(ranks)]) == before

    registry_database(scenario)


def test_the_last_call_needs_the_edit_level(registry_database, server):
    """Rule 21."""

    async def scenario(db):
        api = server(db)
        layout_id = await ready_for_2d_drop(api, db)
        api.who['user'] = VIEWER_OR_EDITOR
        await db.execute('UPDATE datasets SET everyone_level = 1 WHERE id = 1')
        assert (await api.complete('2d', layout_id)).status_code == 403
        assert (await map_row(db))[1] is not None
        await db.execute('UPDATE datasets SET everyone_level = 3 WHERE id = 1')
        ok(await api.complete('2d', layout_id))

    registry_database(scenario)


@pytest.mark.parametrize('setting', ['2d', '3d'])
def test_a_broken_upload_is_repaired_by_running_the_fit_again(registry_database, server, setting):
    """Rule 22. What half an upload leaves, and that the whole one then goes through."""

    async def scenario(db):
        api = server(db)
        await (both_map if setting == '2d' else flat_map)(api, db)
        await set_dims(db, setting)
        before, old = await rows(db), await map_row(db)

        async def send(ids):
            if setting == '2d':
                return ok(await api.up2(two_d(ids, shift=5), map_dims='2d'))
            return ok(await api.up3(three_d(ids, shift=4), map_dims='3d', projection=Q))

        await send(range(1, 5))
        half = await rows(db)
        assert all(half[i] == before[i] for i in range(5, 9))
        if setting == '2d':
            assert all(half[i][2:] == before[i][2:] for i in range(1, 9)) and (await map_row(db))[1] == old[1]
        else:
            assert (await map_row(db))[2] == Q
            assert_view(half, Q, range(1, 5))
        answer = await send(range(1, 9))
        done = ok(await api.complete(setting, answer['layout_id'], answer['layout3_id'] if setting == '3d' else None))
        # Under '3d' the second run covered every row: none is off its view, and nothing is dropped.
        assert done['dropped'] is (setting == '2d') and done['ranked'] is True and len(await rows(db)) == 8
        if setting == '3d':
            assert_view(await rows(db), Q)

    registry_database(scenario)


# --- Older SDKs, patch scales, scheduled re-fits, mirrors, lassos (rules 26 to 30) ---


def test_an_older_sdks_upload_on_a_2d_dataset_leaves_the_old_3d_layout(registry_database, server):
    """Rule 26. It makes no last call."""

    async def scenario(db):
        api = server(db)
        await both_map(api, db)
        await set_dims(db, '2d')
        before = {i: row[2:] for i, row in (await rows(db)).items()}
        ok(await api.up2(two_d(range(1, 9), shift=5)))
        assert {i: row[2:] for i, row in (await rows(db)).items()} == before and (await map_row(db))[1] is not None

    registry_database(scenario)


@pytest.mark.parametrize('setting', ['2d', '3d'])
def test_the_setting_does_not_apply_to_a_patch_scale(registry_database, server, monkeypatch, setting):
    """Rule 27. A tile's uploads are as 3.5.0 has them, and the scale is never flat."""
    fits = fit_stand_in(monkeypatch)

    async def scenario(db):
        api = server(db)
        await seed(db, field=TILE)
        await set_dims(db, setting)
        assert ok(await api.up3(three_d(range(1, 9)), field=TILE))['not_on_map'] == 8
        assert await rows(db, TILE) == {}
        ok(await api.up2(two_d(range(1, 9)), field=TILE))
        assert ok(await api.up3(three_d(range(1, 9)), field=TILE))['flat'] is False
        assert await rows(db, TILE) == {i: two_d([i])[i] + three_d([i])[i] for i in range(1, 9)}
        assert (await map_row(db, SCALE))[2] is None
        ok(await api.reduce(field_name=SCALE))
        assert fits == [2]

    registry_database(scenario)


@pytest.mark.parametrize('kind, word', KEPT_OFF)
def test_3d_is_refused_on_a_dataset_with_a_map_that_is_re_fitted(registry_database, server, kind, word):
    """Rules 28a and 36. 409 names the map and which of the three it is; the other values are free."""

    async def scenario(db):
        api = server(db)
        await ranked_2d_map(api, db)
        await keep_from_3d(api, db, kind)
        refused(await api.patch('3d'), 409, 'clip', word)
        assert await db.fetchval('SELECT map_dims FROM datasets WHERE id = 1') == '2d'
        ok(await api.patch('both'))

    registry_database(scenario)


@pytest.mark.parametrize('start', ['schedule it', 'run it now'])
def test_no_re_fit_is_started_or_scheduled_on_a_3d_dataset(registry_database, server, start):
    """Rules 28b and 36. 409 that names the map, the value '3d' and the setting."""

    async def scenario(db):
        api = server(db)
        await ranked_2d_map(api, db)
        if start == 'run it now':
            made = ok(await api.call('POST', 'datasets/1/schedules', {'target': 'clip'}), 201)
        await set_dims(db, '3d')
        if start == 'run it now':
            response = await api.call('POST', f'datasets/1/schedules/{made["id"]}/run')
        else:
            response = await api.call('POST', 'datasets/1/schedules', {'target': 'clip'})
        refused(response, 409, 'clip', '3d', 'map_dims')
        assert await db.fetchval("SELECT count(*) FROM jobs WHERE kind = 'map_refit'") == 0
        assert await db.fetchval('SELECT count(*) FROM embedding_map_state WHERE model_id IS NOT NULL') == 0

    registry_database(scenario)


def test_no_re_fit_is_scheduled_for_a_map_that_is_still_flat(registry_database, server):
    """Rule 28e. The setting left '3d' and the map has not been fitted since: a re-fit's 2D places would stand beside
    the mark of a flat map. 409 naming the map and that it is flat; once it has a 2D layout of its own, it is taken."""

    async def scenario(db):
        api = server(db)
        await flat_map(api, db)
        await rank(db)
        await set_dims(db, 'both')
        refused(await api.call('POST', 'datasets/1/schedules', {'target': 'clip'}), 409, 'clip', 'flat')
        assert await db.fetchval('SELECT count(*) FROM dataset_job_schedules') == 0
        ok(await api.up2(two_d(range(1, 9)), map_dims='both'))
        ok(await api.call('POST', 'datasets/1/schedules', {'target': 'clip'}), 201)

    registry_database(scenario)


def test_the_setting_is_waited_for_a_few_seconds_and_then_the_dataset_is_busy(registry_database, server, monkeypatch):
    """A change of the setting does not queue behind a long write of places (every later write would wait behind
    it), and a request that only reads the setting does not wait out a revert that holds it: 409 `dataset_busy`."""
    monkeypatch.setattr(map_refit, 'MAP_DIMS_WAIT', '300ms')

    async def scenario(db):
        api = server(db)
        await seed(db)
        await set_dims(db, '2d')
        async with db.pool.acquire() as holder:
            writing = holder.transaction()
            await writing.start()
            # A write of places under way holds the setting as it is.
            await holder.execute('SELECT pg_advisory_xact_lock_shared($1, 1)', map_refit.MAP_DIMS_LOCK)
            busy = await api.patch('both')
            assert busy.status_code == 409 and busy.json()['code'] == 'dataset_busy' and busy.headers['Retry-After']
            await writing.rollback()
            assert await db.fetchval('SELECT map_dims FROM datasets WHERE id = 1') == '2d'
            reverting = holder.transaction()
            await reverting.start()
            # A revert that may restore '3d' holds it alone.
            await holder.execute('SELECT pg_advisory_xact_lock($1, 1)', map_refit.MAP_DIMS_LOCK)
            for response in (await api.up2({}, map_dims='2d'), await api.up3({}, map_dims='2d'), await api.reduce()):
                assert response.status_code == 409 and response.json()['code'] == 'dataset_busy', response.text
            await reverting.rollback()
        ok(await api.patch('both'))

    registry_database(scenario)


def test_no_upload_makes_a_managed_map_flat(registry_database, server):
    """Rule 28d."""

    async def scenario(db):
        api = server(db)
        await ranked_2d_map(api, db)
        await keep_from_3d(api, db, 'managed')
        await set_dims(db, '3d')
        before = (await rows(db), await map_row(db))
        assert (await api.up3(three_d(range(1, 9)), map_dims='3d', projection=P)).status_code == 409
        assert (await rows(db), await map_row(db)) == before

    registry_database(scenario)


@pytest.mark.parametrize('primary, kept', [({'map_dims': '3d'}, '3d'), ({}, 'both')])
def test_a_mirror_stores_the_primarys_setting(registry_database, primary, kept):
    """Rule 29. A primary older than the setting sends none: the copy keeps its own."""

    async def scenario(db):
        await set_dims(db, 'both')
        # A managed map would refuse '3d' to anybody: the sync asks nobody.
        await db.execute(
            "INSERT INTO embedding_map_state (dataset_id, field_name, model_id) VALUES (1, 'clip', gen_random_uuid())",
        )
        settings = {'name': 'training', 'media_fields': ['filepath'], **primary}
        async with db.pool.acquire() as connection, connection.transaction():
            await follower_sync.write_settings(connection, 1, settings, 'primary', 7)
        assert await db.fetchval('SELECT map_dims FROM datasets WHERE id = 1') == kept

    registry_database(scenario)


async def mirror_with_local_map(api, db, setting, vectors=8):
    await ranked_2d_map(api, db, vectors)
    await set_dims(db, setting)  # before it is a mirror: on one the setting is read-only outside the sync
    await db.execute('INSERT INTO mirrors (dataset_id, origin_dataset_id, feed_cursor) VALUES (1, 7, 0)')


@pytest.mark.parametrize('setting, body, fitted', [('3d', {}, [2]), ('2d', {'dims': 3}, [3])])
def test_a_mirrors_own_fits_do_not_obey_the_copied_setting(
    registry_database,
    server,
    monkeypatch,
    setting,
    body,
    fitted,
):
    """Rule 29. As 'both', with dims=2 the default."""
    fits = fit_stand_in(monkeypatch)

    async def scenario(db):
        api = server(db)
        await mirror_with_local_map(api, db, setting)
        ok(await api.reduce(**body))
        assert fits == fitted and (await map_row(db))[2] is None

    registry_database(scenario)


def test_a_mirrors_local_map_is_not_kept_from_re_fits_and_takes_no_new_row(registry_database, server):
    """Rule 29. Rule 28b is not applied to a mirror's copy of the setting, and 3D places add no row."""

    async def scenario(db):
        api = server(db)
        await mirror_with_local_map(api, db, '3d', vectors=10)
        assert ok(await api.up3(three_d(range(1, 11))))['not_on_map'] == 2
        assert sorted(await rows(db)) == list(range(1, 9)) and (await map_row(db))[2] is None
        ok(await api.call('POST', 'datasets/1/schedules', {'target': 'clip'}), 201)

    registry_database(scenario)


def test_a_2d_lasso_on_a_flat_map_is_on_its_x_y_and_stale_after_the_next_3d_fit(registry_database, server):
    """Rule 30."""

    async def scenario(db):
        api = server(db)
        await flat_map(api, db)
        stored = await rows(db)
        x, y = stored[3][:2]
        lasso = {
            'field': 'clip',
            'operator': 'embedding_polygon',
            'value': [[x - 0.01, y - 0.01], [x + 0.01, y - 0.01], [x + 0.01, y + 0.01], [x - 0.01, y + 0.01]],
            'layout_id': (await map_row(db))[0],
        }
        assert await found(db, lasso) == {3}
        assert await stale_lassos.stale_maps(db, 1, lasso) == []
        ok(await api.up3(three_d(range(1, 9), shift=4), map_dims='3d', projection=P))
        assert await stale_lassos.stale_maps(db, 1, lasso) == ['clip']

    registry_database(scenario)


def test_the_setting_is_read_only_on_a_mirror_outside_the_sync(registry_database, server):
    """Rules 6 and 29. As the dataset's other settings: the database refuses the write, the route answers 409."""

    async def scenario(db):
        api = server(db)
        await mirror_with_local_map(api, db, 'both')
        with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError, match='read-only mirror'):
            await set_dims(db, '2d')
        assert (await api.patch('2d')).status_code == 409
        assert await db.fetchval('SELECT map_dims FROM datasets WHERE id = 1') == 'both'

    registry_database(scenario)
