"""Creating a dataset while something holds the locks it needs: what the server says, and when.

Written from the contract (item 5), not from the code. Real locks are held on disposable PostgreSQL:
- an index build (CREATE INDEX CONCURRENTLY) stays in progress while a third connection holds an open
  transaction that has a txid;
- a cleanup stays running as VACUUM (FREEZE) while another session's open cursor has a page pinned.
The sentences are also tested on stand-in rows, with no database.

Row shapes are the contract's (v3, exact): read_holders gives {"holders", "builds", "vacuums", "analyzes", "jobs"},
builds, vacuums and analyzes keyed by pid. A blocker's progress is read as a share (0.4) or a percentage (40).
"""

import asyncio
import contextlib
import inspect
import os
import uuid

import asyncpg
import httpx
import pytest

from backend import database as database_module
from backend.routers import datasets
from backend.routers.auth import get_current_user
from backend.tests import test_field_registry_postgres

registry_database = test_field_registry_postgres.registry_database
needs_database = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')

ADMIN = {'id': 1, 'role': 'admin'}
NOT_ADMIN = {'id': 2, 'role': 'power_user'}
ENDS = 'A dataset can be created when it ends.'
END = 'A dataset can be created when they end.'
WAITING = 'waiting for other database work to finish'
OVERALL_SECONDS = 90


def module():
    from backend import dataset_creation

    return dataset_creation


async def settled(value):
    return await value if inspect.isawaitable(value) else value


def share(progress):
    """A progress as a share between 0 and 1, whether it is given as a share or as a percentage."""
    return progress / 100 if progress > 1 else progress


# ---- stand-in rows --------------------------------------------------------------------------------------------


def holder(pid, relname='samples', backend_type='client backend', running_seconds=120, xact=None, query=None):
    """A holder row: both ages are `running_seconds` unless `xact` or `query` says otherwise."""
    return {
        'pid': pid,
        'relname': relname,
        'backend_type': backend_type,
        'xact_seconds': running_seconds if xact is None else xact,
        'query_seconds': running_seconds if query is None else query,
    }


def build_row(pid, index_name='idx_x', phase='building index: scanning table', relname='samples', **counters):
    row = {
        'pid': pid,
        'relname': relname,
        'phase': phase,
        'index_name': index_name,
        'blocks_total': None,
        'blocks_done': None,
        'tuples_total': None,
        'tuples_done': None,
    }
    row.update(counters)
    return row


def vacuum_row(pid, scanned=None, total=None, relname='samples'):
    return {'pid': pid, 'relname': relname, 'heap_blks_total': total, 'heap_blks_scanned': scanned}


def job_row(index_name, dataset_name='coco-val2017', field='license', dataset_id=7):
    return {'index_name': index_name, 'dataset_id': dataset_id, 'dataset_name': dataset_name, 'field': field}


async def classify(holders=(), builds=(), vacuums=(), analyzes=(), jobs=()):
    result = module().classify(
        holders=list(holders),
        builds={row['pid']: row for row in builds},
        vacuums={row['pid']: row for row in vacuums},
        analyzes={row['pid']: row for row in analyzes},
        jobs=list(jobs),
    )
    return await settled(result)


# ---- sentences on stand-in rows ---------------------------------------------------------------------------------


def test_durations_read_seconds_minutes_and_hours():
    duration = module().duration
    assert duration(45) == '45 s'
    assert duration(120) == '2 min'
    assert duration(3900) == '1 h 5 min'


def test_long_write_seconds_is_ten():
    assert module().LONG_WRITE_SECONDS == 10


def test_a_build_is_named_by_its_dataset_and_field_only_when_a_running_job_has_its_index_name():
    async def run():
        rows = dict(
            holders=[holder(10, running_seconds=120)],
            builds=[build_row(10, 'idx_license', blocks_done=40, blocks_total=100)],
        )
        blockers, short = await classify(**rows, jobs=[job_row('idx_license')])
        assert short == 0
        (blocker,) = blockers
        assert blocker['kind'] == 'index_build'
        assert (
            "An index is being built on dataset 'coco-val2017', field 'license' (40%, 2 min)." in blocker['description']
        )
        assert share(blocker['progress']) == pytest.approx(0.4)
        assert blocker['dataset_id'] == 7
        assert blocker['field'] == 'license'
        # A job for another index doesn't name it: the table and the build's own index do.
        blockers, _ = await classify(**rows, jobs=[job_row('another_index')])
        assert 'An index is being built on the samples (idx_license)' in blockers[0]['description']
        assert 'coco-val2017' not in blockers[0]['description']
        assert 'license' not in blockers[0]['description'].replace('idx_license', '')
        assert blockers[0].get('dataset_id') is None
        assert blockers[0].get('field') is None

    asyncio.run(run())


def test_a_build_by_hand_is_named_by_its_table_and_index():
    async def run():
        blockers, _ = await classify([holder(10)], [build_row(10, 'idx_x', tuples_done=30, tuples_total=60)])
        description = blockers[0]['description']
        assert 'An index is being built on the samples (idx_x) (' in description
        assert '2 min)' in description
        # Without block counters, the tuple counters give the share.
        assert share(blockers[0]['progress']) == pytest.approx(0.5)

    asyncio.run(run())


def test_a_build_that_is_waiting_has_no_progress_and_says_what_it_waits_for():
    async def run():
        for phase in ('waiting for old snapshots', 'waiting for writers before validation'):
            row = build_row(10, 'idx_license', phase=phase, blocks_done=67, blocks_total=100)
            blockers, _ = await classify([holder(10)], [row], jobs=[job_row('idx_license')])
            assert blockers[0]['progress'] is None
            description = blockers[0]['description']
            assert f'{WAITING}, 2 min' in description
            assert '67%' not in description
            assert "dataset 'coco-val2017', field 'license'" in description

    asyncio.run(run())


def test_a_build_with_no_totals_or_no_index_has_no_progress_and_still_has_a_sentence():
    async def run():
        row = build_row(10, None)
        blockers, short = await classify([holder(10)], [row])
        assert short == 0
        assert blockers[0]['kind'] == 'index_build'
        assert blockers[0]['progress'] is None
        assert 'An index is being built' in blockers[0]['description']
        assert 'None' not in blockers[0]['description']
        # Counters that are zero are no share either.
        blockers, _ = await classify([holder(10)], [build_row(10, 'idx_x', blocks_done=0, blocks_total=0)])
        assert blockers[0]['progress'] is None

    asyncio.run(run())


def test_automatic_cleanup_is_named_as_such_and_manual_cleanup_is_not():
    async def run():
        auto = holder(10, relname='embedding_coordinates', backend_type='autovacuum worker', running_seconds=45)
        blockers, _ = await classify([auto])
        assert blockers[0]['kind'] == 'cleanup'
        assert "The database's automatic cleanup of the map coordinates is running" in blockers[0]['description']
        assert '45 s' in blockers[0]['description']

        manual = holder(11, relname='embedding_projection_pending')
        # A vacuum locks the table it vacuums: its progress row names the same table as its lock.
        vacuum = vacuum_row(11, 50, 200, relname='embedding_projection_pending')
        blockers, _ = await classify([manual], vacuums=[vacuum])
        assert blockers[0]['kind'] == 'cleanup'
        assert (
            'A database cleanup (VACUUM or ANALYZE) of the samples waiting for a map place is running'
            in blockers[0]['description']
        )
        assert share(blockers[0]['progress']) == pytest.approx(0.25)

        # No total: no progress. An analyze row alone makes it a cleanup too.
        blockers, _ = await classify([holder(12)], vacuums=[vacuum_row(12, 0, 0)])
        assert blockers[0]['progress'] is None
        blockers, _ = await classify([holder(13)], analyzes=[{'pid': 13, 'relname': 'samples'}])
        assert blockers[0]['kind'] == 'cleanup'

    asyncio.run(run())


def test_a_transaction_blocks_only_from_long_write_seconds_and_younger_ones_are_counted():
    async def run():
        limit = module().LONG_WRITE_SECONDS
        blockers, short = await classify(
            [holder(10, running_seconds=120), holder(11, running_seconds=limit), holder(12, running_seconds=limit - 1)],
        )
        assert short == 1
        assert [b['kind'] for b in blockers] == ['transaction', 'transaction']
        assert 'A database transaction has been open for 2 min.' in blockers[0]['description']
        blockers, short = await classify([holder(10, running_seconds=1), holder(11, running_seconds=2)])
        assert (blockers, short) == ([], 2)

    asyncio.run(run())


def test_the_oldest_holder_comes_first():
    async def run():
        blockers, _ = await classify(
            [holder(1, running_seconds=30), holder(2, running_seconds=300), holder(3, running_seconds=100)],
            builds=[build_row(2, 'idx_x')],
            vacuums=[vacuum_row(3)],
        )
        assert [b['kind'] for b in blockers] == ['index_build', 'cleanup', 'transaction']
        assert [b['running_seconds'] for b in blockers] == sorted(
            (b['running_seconds'] for b in blockers),
            reverse=True,
        )

    asyncio.run(run())


def test_blockers_message_joins_the_descriptions_and_says_when_a_dataset_can_be_created():
    async def run():
        one, _ = await classify([holder(1)])
        two, _ = await classify([holder(1), holder(2, running_seconds=60)])
        assert module().blockers_message([]) is None
        message = module().blockers_message(one)
        assert one[0]['description'] in message
        assert message.endswith(ENDS)
        message = module().blockers_message(two)
        assert all(b['description'] in message for b in two)
        assert message.endswith(END)

    asyncio.run(run())


def test_ages_a_build_reads_its_query_and_a_transaction_reads_its_xact():
    async def run():
        blockers, _ = await classify([holder(10, xact=3, query=120)], [build_row(10, 'idx_x')])
        assert blockers[0]['running_seconds'] == 120
        assert '2 min' in blockers[0]['description']
        blockers, _ = await classify([holder(11, xact=120, query=3)])
        assert blockers[0]['running_seconds'] == 120
        assert 'A database transaction has been open for 2 min.' in blockers[0]['description']
        # A cleanup reads its query age too.
        blockers, _ = await classify([holder(12, xact=3, query=120)], vacuums=[vacuum_row(12)])
        assert blockers[0]['running_seconds'] == 120
        # A transaction whose xact age is short is only counted, whatever its query age.
        blockers, short = await classify([holder(13, xact=1, query=500)])
        assert (blockers, short) == ([], 1)

    asyncio.run(run())


def test_refusal_message_has_a_form_for_blockers_short_writers_nothing_and_a_failed_read():
    async def run():
        blockers, _ = await classify([holder(1)])
        prefix = "The dataset wasn't created. "
        with_blockers = module().refusal_message(blockers, 0, 10)
        assert with_blockers.startswith(prefix)
        assert module().blockers_message(blockers) in with_blockers

        short_only = module().refusal_message([], 2, 10)
        assert short_only.startswith(prefix)
        assert 'The database was busy for 10 s' in short_only
        assert '2 transactions are writing to the tables a new dataset needs right now. Try again.' in short_only
        assert '1 transaction is writing' in module().refusal_message([], 1, 10)

        nothing = module().refusal_message([], 0, 10)
        assert nothing.startswith(prefix)
        assert 'What held the database for 10 s ended before it could be named. Try again.' in nothing

        unread = module().refusal_message(None, 0, 10)
        assert unread.startswith(prefix)
        assert "The database was busy for 10 s, and what held it couldn't be named. Try again." in unread

    asyncio.run(run())


# ---- real locks -------------------------------------------------------------------------------------------------


class Hold:
    """One lock held on purpose, and the way to let go of it (idempotent)."""

    def __init__(self, pid, end):
        self.pid, self._end, self.ended = pid, end, False

    async def end(self):
        if not self.ended:
            self.ended = True
            await asyncio.wait_for(self._end(), 30)


class Holds:
    def __init__(self, database):
        self.database, self.holds = database, []

    def add(self, hold):
        self.holds.append(hold)
        return hold

    async def close(self):
        errors = []
        for hold in reversed(self.holds):
            try:
                await hold.end()
            except BaseException as error:  # let go of every lock before reporting
                errors.append(error)
        if errors:
            raise errors[0]

    async def transaction(self, *statements, isolation='read_committed'):
        """An open transaction that has run `statements`."""
        connection = await self.database.pool.acquire()
        transaction = connection.transaction(isolation=isolation)
        await transaction.start()
        pid = await connection.fetchval('SELECT pg_backend_pid()')

        async def end():
            try:
                await transaction.rollback()
            finally:
                await self.database.pool.release(connection)

        hold = self.add(Hold(pid, end))
        for statement in statements:
            await connection.execute(statement)
        return hold

    async def txid(self):
        # REPEATABLE READ keeps the transaction's snapshot (its xmin) after the statement: a CREATE INDEX CONCURRENTLY
        # then waits for it ("waiting for old snapshots"). In READ COMMITTED a simple-protocol statement leaves no
        # snapshot behind, and the build doesn't wait (measured on PG 18.6).
        return await self.transaction('SELECT pg_current_xact_id()', isolation='repeatable_read')

    async def index_build(self, name, table='samples', column='filepath'):
        """CREATE INDEX CONCURRENTLY, kept in progress by an open transaction that has a txid."""
        blocker = await self.txid()
        connection = await self.database.pool.acquire()
        await connection.execute("SET statement_timeout = '60s'")
        pid = await connection.fetchval('SELECT pg_backend_pid()')
        task = asyncio.create_task(connection.execute(f'CREATE INDEX CONCURRENTLY {name} ON {table} ({column})'))

        async def end():
            await blocker.end()
            try:
                await task
            finally:
                await self.database.pool.release(connection)

        hold = self.add(Hold(pid, end))
        async with asyncio.timeout(15):
            while True:
                if task.done():
                    await task
                    raise AssertionError('the index build ended before it could be held')
                phase = await self.database.fetchval(
                    'SELECT phase FROM pg_stat_progress_create_index WHERE pid = $1',
                    pid,
                )
                if phase and phase.startswith('waiting for old snapshots'):
                    return hold
                await asyncio.sleep(0.02)

    async def cleanup(self):
        """VACUUM (FREEZE) of samples, kept running by another session's cursor with a page pinned."""
        await self.database.execute(
            "INSERT INTO samples (dataset_id, filepath, media_type) VALUES (1, 'vacuum-spec', 'image')",
        )
        cursor = await self.transaction(
            'DECLARE spec_cursor CURSOR FOR SELECT * FROM samples',
            'FETCH 1 FROM spec_cursor',
        )
        connection = await self.database.pool.acquire()
        await connection.execute("SET statement_timeout = '60s'")
        pid = await connection.fetchval('SELECT pg_backend_pid()')
        task = asyncio.create_task(connection.execute('VACUUM (FREEZE) samples'))

        async def end():
            await cursor.end()
            try:
                await task
            finally:
                await self.database.pool.release(connection)

        hold = self.add(Hold(pid, end))
        try:
            async with asyncio.timeout(10):
                while not await self.database.fetchval(
                    'SELECT EXISTS (SELECT 1 FROM pg_stat_progress_vacuum WHERE pid = $1)',
                    pid,
                ):
                    if task.done():
                        break
                    await asyncio.sleep(0.02)
        except TimeoutError:
            pytest.skip('VACUUM (FREEZE) never showed a progress row on this PostgreSQL')
        await asyncio.sleep(0.5)
        if task.done():
            pytest.skip('VACUUM (FREEZE) did not wait for the pinned page on this PostgreSQL')
        return hold


@contextlib.asynccontextmanager
async def world(database, monkeypatch, user=ADMIN, retry_seconds=1.0):
    """The app on the test's schema, signed in as `user`, with a short retry for POST /datasets."""
    from backend import main  # imported here: the whole app loads only when a test needs it

    monkeypatch.setattr(database_module.db, 'pool', database.pool)
    monkeypatch.setattr(datasets, '_PARTITION_RETRY_SECONDS', retry_seconds)
    monkeypatch.setitem(main.app.dependency_overrides, get_current_user, lambda: user)
    await database.execute("SELECT setval(pg_get_serial_sequence('datasets', 'id'), 10)")
    holds = Holds(database)
    transport = httpx.ASGITransport(app=main.app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url='http://test', timeout=30) as client:
            yield client, holds
    finally:
        await holds.close()


def scenario_test(registry_database, body, monkeypatch, **options):
    async def scenario(database):
        async with asyncio.timeout(OVERALL_SECONDS), world(database, monkeypatch, **options) as (client, holds):
            await body(database, client, holds)

    registry_database(scenario, pool_size=10)


async def status(client):
    response = await client.get('/api/datasets/creation')
    assert response.status_code == 200, response.text
    return response.json()


async def create(client, name):
    return await client.post('/api/datasets', json={'name': name})


@needs_database
def test_with_nothing_held_creation_is_ready_and_reads_as_the_contract_says(registry_database, monkeypatch):
    async def body(database, client, holds):
        assert await status(client) == {'ready': True, 'blockers': [], 'message': None}
        async with database.pool.acquire() as connection:
            blockers, short = await settled(module().creation_blockers(connection))
        assert (blockers, short) == ([], 0)
        assert (await create(client, 'free')).status_code == 200

    scenario_test(registry_database, body, monkeypatch)


@needs_database
def test_only_an_admin_may_ask_whether_a_dataset_can_be_created(registry_database, monkeypatch):
    async def body(database, client, holds):
        response = await client.get('/api/datasets/creation')
        assert response.status_code == 403

    scenario_test(registry_database, body, monkeypatch, user=NOT_ADMIN)


@needs_database
def test_read_holders_sees_a_held_build_and_not_this_session(registry_database, monkeypatch):
    async def body(database, client, holds):
        async with database.pool.acquire() as connection:
            assert not (await settled(module().read_holders(connection)))['holders']
            build = await holds.index_build('idx_read')
            read = await settled(module().read_holders(connection))
        assert isinstance(read, dict)
        assert [row['pid'] for row in read['holders']] == [build.pid]
        assert read['holders'][0]['relname'] == 'samples'

    scenario_test(registry_database, body, monkeypatch)


@needs_database
def test_a_held_field_build_is_named_refuses_the_post_and_clears_when_it_ends(registry_database, monkeypatch):
    async def body(database, client, holds):
        await database.execute("UPDATE datasets SET name = 'coco-val2017' WHERE id = 1")
        build = await holds.index_build('idx_license_spec')
        await database.execute(
            """INSERT INTO jobs (id, kind, dataset_id, args, resources, state, lease_token, lease_expires_at,
                                 worker_id, started_at)
               VALUES (gen_random_uuid(), 'field_index_build', 1, $1::jsonb, '{"exclusive": "index_build"}'::jsonb,
                       'running', gen_random_uuid(), now() + interval '1 hour', 'spec-worker', now())""",
            {'index_name': 'idx_license_spec', 'field_name': 'license'},
        )
        body_ = await status(client)
        assert body_['ready'] is False
        (blocker,) = body_['blockers']
        assert blocker['kind'] == 'index_build'
        assert blocker['progress'] is None  # a held build only waits
        assert "dataset 'coco-val2017', field 'license'" in blocker['description']
        assert WAITING in blocker['description']
        assert blocker['dataset_id'] == 1
        assert blocker['field'] == 'license'
        assert body_['message'].endswith(ENDS)

        refused = await create(client, 'refused')
        assert refused.status_code == 503
        assert refused.headers['retry-after'] == '5'
        assert ENDS in refused.json()['detail']
        assert "dataset 'coco-val2017', field 'license'" in refused.json()['detail']
        assert await database.fetchval("SELECT count(*) FROM datasets WHERE name = 'refused'") == 0

        await build.end()
        assert (await status(client))['ready'] is True
        assert (await create(client, 'accepted')).status_code == 200

    scenario_test(registry_database, body, monkeypatch)


@needs_database
def test_a_build_no_running_job_names_is_named_by_its_table_and_index(registry_database, monkeypatch):
    async def body(database, client, holds):
        await holds.index_build('idx_x')
        await database.execute(
            """INSERT INTO jobs (id, kind, dataset_id, args, resources, state, lease_token, lease_expires_at,
                                 worker_id, started_at)
               VALUES (gen_random_uuid(), 'field_index_build', 1, $1::jsonb, '{"exclusive": "index_build"}'::jsonb,
                       'running', gen_random_uuid(), now() + interval '1 hour', 'spec-worker', now())""",
            {'index_name': 'some_other_index', 'field_name': 'license'},
        )
        (blocker,) = (await status(client))['blockers']
        assert blocker['kind'] == 'index_build'
        assert 'An index is being built on the samples (idx_x)' in blocker['description']
        assert 'training' not in blocker['description']
        assert 'license' not in blocker['description']
        assert blocker.get('dataset_id') is None
        assert blocker.get('field') is None

    scenario_test(registry_database, body, monkeypatch)


@needs_database
def test_a_vector_index_build_on_a_partition_does_not_stop_creation(registry_database, monkeypatch):
    async def body(database, client, holds):
        build = await holds.index_build('idx_partition_spec', table='embeddings_d1', column='field_name')
        response = await create(client, 'during-partition-build')
        # The build is still held after the POST has answered: without ONLY on the parent it would have been a 503.
        assert (
            await database.fetchval(
                'SELECT count(*) FROM pg_stat_progress_create_index WHERE pid = $1',
                build.pid,
            )
            == 1
        )
        assert response.status_code == 200, response.text
        assert await status(client) == {'ready': True, 'blockers': [], 'message': None}

    scenario_test(registry_database, body, monkeypatch, retry_seconds=10.0)


@needs_database
def test_when_naming_the_holder_fails_the_post_is_still_a_503_that_says_so(registry_database, monkeypatch):
    async def body(database, client, holds):
        async def broken(*args, **kwargs):
            raise asyncpg.PostgresError('spec: the naming read failed')

        monkeypatch.setattr(module(), 'read_holders', broken)
        monkeypatch.setattr(module(), 'creation_blockers', broken)
        await holds.transaction('LOCK TABLE samples IN ROW EXCLUSIVE MODE')
        refused = await create(client, 'refused')
        assert refused.status_code == 503, refused.text
        assert refused.headers['retry-after'] == '5'
        assert "couldn't be named" in refused.json()['detail']
        assert await database.fetchval("SELECT count(*) FROM datasets WHERE name = 'refused'") == 0

    scenario_test(registry_database, body, monkeypatch)


@needs_database
def test_a_held_cleanup_of_samples_is_a_blocker_of_kind_cleanup(registry_database, monkeypatch):
    async def body(database, client, holds):
        await holds.cleanup()
        body_ = await status(client)
        assert body_['ready'] is False
        assert [blocker['kind'] for blocker in body_['blockers']] == ['cleanup']
        assert 'cleanup' in body_['blockers'][0]['description']
        assert 'the samples' in body_['blockers'][0]['description']

    scenario_test(registry_database, body, monkeypatch)


@needs_database
def test_a_long_open_write_blocks_and_its_values_are_never_shown(registry_database, monkeypatch):
    marker = f'marker-{uuid.uuid4().hex}'

    async def body(database, client, holds):
        monkeypatch.setattr(module(), 'LONG_WRITE_SECONDS', 0)
        await holds.transaction(
            f"INSERT INTO samples (dataset_id, filepath, media_type) VALUES (1, '{marker}', 'image')",
        )
        response = await client.get('/api/datasets/creation')
        assert response.status_code == 200
        assert [blocker['kind'] for blocker in response.json()['blockers']] == ['transaction']
        assert response.json()['ready'] is False
        assert marker not in response.text
        refused = await create(client, 'refused')
        assert refused.status_code == 503
        assert 'A database transaction has been open for' in refused.json()['detail']
        assert marker not in refused.text

    scenario_test(registry_database, body, monkeypatch)


@needs_database
def test_a_short_write_does_not_block_and_a_refusal_then_says_writers_are_busy(registry_database, monkeypatch):
    async def body(database, client, holds):
        await holds.transaction("INSERT INTO samples (dataset_id, filepath, media_type) VALUES (1, 'short', 'image')")
        assert await status(client) == {'ready': True, 'blockers': [], 'message': None}
        refused = await create(client, 'refused')
        assert refused.status_code == 503
        assert refused.headers['retry-after'] == '5'
        assert 'writing to the tables a new dataset needs right now. Try again.' in refused.json()['detail']

    scenario_test(registry_database, body, monkeypatch)


@needs_database
def test_a_lock_on_the_embeddings_parent_alone_is_a_blocker(registry_database, monkeypatch):
    async def body(database, client, holds):
        monkeypatch.setattr(module(), 'LONG_WRITE_SECONDS', 0)
        await holds.transaction('LOCK TABLE ONLY embeddings IN SHARE UPDATE EXCLUSIVE MODE')
        body_ = await status(client)
        assert body_['ready'] is False
        assert [blocker['kind'] for blocker in body_['blockers']] == ['transaction']

    scenario_test(registry_database, body, monkeypatch)


@needs_database
def test_a_holder_on_a_samples_table_in_another_schema_is_never_shown(registry_database, monkeypatch):
    async def body(database, client, holds):
        monkeypatch.setattr(module(), 'LONG_WRITE_SECONDS', 0)
        other = 'spec_other_' + uuid.uuid4().hex
        await database.execute(f'CREATE SCHEMA {other}; CREATE TABLE {other}.samples (id integer)')
        try:
            await holds.transaction(f'LOCK TABLE {other}.samples IN ACCESS EXCLUSIVE MODE')
            assert await status(client) == {'ready': True, 'blockers': [], 'message': None}
        finally:
            await holds.close()
            await database.execute(f'DROP SCHEMA {other} CASCADE')

    scenario_test(registry_database, body, monkeypatch)


@needs_database
def test_two_blockers_come_oldest_first_and_the_message_says_when_they_end(registry_database, monkeypatch):
    async def body(database, client, holds):
        monkeypatch.setattr(module(), 'LONG_WRITE_SECONDS', 0)
        await holds.transaction('LOCK TABLE embedding_coordinates IN ROW EXCLUSIVE MODE')
        await asyncio.sleep(1.2)
        await holds.index_build('idx_two_spec')
        body_ = await status(client)
        assert [blocker['kind'] for blocker in body_['blockers']] == ['transaction', 'index_build']
        assert body_['blockers'][0]['running_seconds'] >= body_['blockers'][1]['running_seconds']
        assert body_['message'].endswith(END)

    scenario_test(registry_database, body, monkeypatch)


@needs_database
def test_creation_blockers_is_classify_of_read_holders(registry_database, monkeypatch):
    async def body(database, client, holds):
        monkeypatch.setattr(module(), 'LONG_WRITE_SECONDS', 0)
        await holds.transaction('LOCK TABLE samples IN ROW EXCLUSIVE MODE')
        async with database.pool.acquire() as connection:
            blockers, short = await settled(module().creation_blockers(connection))
        assert short == 0
        assert [blocker['kind'] for blocker in blockers] == ['transaction']

    scenario_test(registry_database, body, monkeypatch)


@needs_database
def test_the_status_read_that_fails_is_a_500_and_never_a_silent_ready(registry_database, monkeypatch):
    async def body(database, client, holds):
        async def broken(connection):
            raise asyncpg.PostgresError('spec: the read failed')

        monkeypatch.setattr(module(), 'read_holders', broken, raising=True)
        from backend import main

        transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url='http://test') as quiet:
            response = await quiet.get('/api/datasets/creation')
        assert response.status_code == 500
        assert 'ready' not in response.text or '"ready":true' not in response.text.replace(' ', '')

    scenario_test(registry_database, body, monkeypatch)
