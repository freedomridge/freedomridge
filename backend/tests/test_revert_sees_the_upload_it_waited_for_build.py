"""A revert waits for the uploads under way before it fixes what it sees, so what they add is in its automatic snapshot,
and undoing the revert never deletes it (routers/versions._restoring).

Every upload and edit here is the route's own (datasets.add_samples, update_sample), held inside its statement by a lock
of the test's and let go on the test's word. Nothing waits a fixed time: the limits only end a test that would hang."""

import asyncio
import os
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import asyncpg
import pytest
from fastapi import HTTPException

from backend import field_registry
from backend.routers import datasets, versions
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.statistics_helpers import run_refresh
from backend.tests.test_bulk_jobs import submitted
from backend.tests.test_map_refit_swap_ingest import hold, release

registry_database = registry_helpers.registry_database
USER = registry_helpers.USER
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='needs the test database')

GATE, INDEX_OPERATION, HELD_WRITE = 20261016, 20261017, 990051  # the last is this file's own
LIMIT = 20
HOLD_THE_WRITE = f"""
    CREATE OR REPLACE FUNCTION hold_the_write() RETURNS trigger AS $f$
    BEGIN PERFORM pg_advisory_xact_lock_shared({HELD_WRITE}, 1); RETURN NEW; END; $f$ LANGUAGE plpgsql;
    CREATE OR REPLACE TRIGGER a_hold_the_write BEFORE INSERT OR UPDATE ON samples FOR EACH ROW
    WHEN (NEW.filepath LIKE 's3://held/%') EXECUTE FUNCTION hold_the_write()"""


async def locks(database, *kinds, granted=None):
    """The sessions that hold (or wait for) these locks of dataset 1."""
    return await database.fetch(
        """SELECT pid, classid::int AS kind, granted FROM pg_locks
           WHERE locktype = 'advisory' AND classid = ANY($1::int[]) AND objid = 1 AND objsubid = 2
             AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
             AND ($2::boolean IS NULL OR granted = $2)""",
        list(kinds),
        granted,
    )


async def until(question):
    async with asyncio.timeout(LIMIT):
        while not (answer := await question()):
            await asyncio.sleep(0.01)
    return answer


async def waits_for(database, kind, task):
    """Until somebody waits for this lock, and the server's process of that session. `task` is who should: that it
    ended first is the test's failure."""

    async def waiting():
        if task.done():
            pytest.fail(f'it ended without waiting: {task.exception() or task.result()}')
        return await locks(database, kind, granted=False)

    return (await until(waiting))[0]['pid']


async def both_locks_free(database):
    """The gate and the index operations' lock: nobody holds them and nobody waits (a session the server ended lets go
    a moment after its client heard of it)."""

    async def free():
        return not await locks(database, GATE, INDEX_OPERATION)

    await until(free)


async def ended(*tasks):
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@asynccontextmanager
async def in_flight(database, write):
    """`write`, of a sample under s3://held/, inside its insert or update: it holds the gate shared and has not
    committed. Yields its task and what lets it go on; it goes on at the end in any case."""
    await database.execute(HOLD_THE_WRITE)
    async with database.pool.acquire() as holder:
        await holder.execute('SELECT pg_advisory_lock($1, 1)', HELD_WRITE)
        held = True

        async def let_go():
            nonlocal held
            if held:
                held = False
                await holder.execute('SELECT pg_advisory_unlock($1, 1)', HELD_WRITE)

        writing = asyncio.create_task(write)
        try:
            await waits_for(database, HELD_WRITE, writing)
            yield writing, let_go
        finally:
            await let_go()
            await asyncio.wait([writing], timeout=LIMIT)
            await ended(writing)


def upload_in_flight(database):
    return in_flight(database, add('s3://held/x.jpg'))


async def reverted_during(database, write, version_id, exact, **choices):
    """What `write` and a revert answer, the revert begun while `write` is in flight, which goes on once the revert
    waits for it."""
    async with in_flight(database, write) as (writing, let_go):
        reverting = asyncio.create_task(revert(version_id, exact, **choices))
        try:
            await waits_for(database, GATE, reverting)
            await let_go()
            return await asyncio.wait_for(writing, LIMIT), await asyncio.wait_for(reverting, LIMIT)
        finally:
            await ended(reverting)


async def add(path, **sample):
    return (await datasets.add_samples(1, {'samples': [{'filepath': path, **sample}]}, user=USER))['ids'][0]


async def saved(name='before'):
    return (await versions.create_version(1, versions.CreateVersionRequest(name=name), 'user-1'))['id']


async def revert(version_id, exact=True, **choices):
    return await versions.revert_to_version(1, version_id, exact_membership=exact, user=USER, **choices)


async def in_dataset(database):
    return {row['id'] for row in await database.fetch('SELECT id FROM samples WHERE dataset_id = 1')}


async def in_version(database, version_id):
    rows = await database.fetch('SELECT sample_id FROM version_snapshots WHERE version_id = $1', version_id)
    return {row['sample_id'] for row in rows}


async def everything(database):
    """What a revert that doesn't go through must leave as it was: the samples, the versions, the field records."""
    return [
        [tuple(row) for row in await database.fetch(query)]
        for query in (
            'SELECT id, metadata::text, tags, modified_by_user_id FROM samples ORDER BY id',
            'SELECT id, name FROM dataset_versions ORDER BY id',
            'SELECT field_name, field_type FROM dataset_fields WHERE dataset_id = 1 ORDER BY field_name',
        )
    ]


def at_each_try(monkeypatch, then=None):
    """The server's process of each try, in a list that grows; `then(number, connection)` runs in it. The hook is the
    question a try asks once, inside its transaction and after its first (_refuse_unindexable)."""
    real = versions._refuse_unindexable
    tries: list = []

    async def asked(connection, *args):
        await real(connection, *args)
        tries.append(await connection.fetchval('SELECT pg_backend_pid()'))
        if then is not None:
            await then(len(tries), connection)

    monkeypatch.setattr(versions, '_refuse_unindexable', asked)
    return tries


async def seen_and_undone(database, monkeypatch, metadata, statistics_run, exact):
    """A revert that puts `edited` back on one sample, begun while an upload with this metadata is in flight, and then
    its undo: where the uploaded sample is after each, and in one try."""
    kept = await add('s3://was/a.jpg', metadata={'n': 1, 'edited': 1})
    edited = await add('s3://was/b.jpg', metadata={'n': 2, 'edited': 2})
    if statistics_run:
        await run_refresh(database)
    before = await saved()
    await datasets.update_sample(1, edited, datasets.SampleUpdate(metadata={'edited': 3}), USER)
    value = "SELECT metadata->'edited' FROM samples WHERE id = $1"
    tries = at_each_try(monkeypatch)
    upload = add('s3://held/x.jpg', metadata=metadata)
    uploaded, answer = await reverted_during(database, upload, before, exact)
    await both_locks_free(database)
    runs = len(tries)
    found: dict = {
        'after the revert': await in_dataset(database),
        'in the automatic snapshot': await in_version(database, answer['auto_snapshot_id']),
        'removed, it says': answer['samples_removed'],
    }
    assert await database.fetchval(value, edited) == 2
    undone = await revert(answer['auto_snapshot_id'])
    found |= {'after the undo': await in_dataset(database), 'removed by the undo': undone['samples_removed']}
    assert await database.fetchval(value, edited) == 3
    everyone = {kept, edited, uploaded}
    assert found == {
        'after the revert': {kept, edited} if exact else everyone,
        'in the automatic snapshot': everyone,
        'removed, it says': 1 if exact else 0,
        'after the undo': everyone,
        'removed by the undo': 0,
    }
    assert runs == 1


REVERTS = pytest.mark.parametrize('exact', [True, False], ids=['exact', 'keeps newer samples'])
# What the upload carries decides whether it writes a statistics row the revert writes too, at its end. An exact revert
# writes those of every field; one that keeps newer samples, media_type's and those of the fields it changes.
UPLOADS = {
    'no metadata, the statistics never run': ({}, False),
    'a field new to the dataset': ({'new': 'x'}, False),
    'a field the dataset has': ({'n': 5}, False),
    'no metadata, the statistics run': ({}, True),
}


@REVERTS
@pytest.mark.parametrize('carries', UPLOADS)
def test_an_upload_in_flight_is_a_part_of_what_the_revert_found(registry_database, monkeypatch, carries, exact):
    """The upload carries no field the revert changes. Before the gate came first, either revert lost the upload in the
    first two states, and one that keeps newer samples in the third as well: no row was written by both, so nothing
    noticed. In the others the two met at a statistics row, and the revert was right by running twice."""
    metadata, statistics_run = UPLOADS[carries]

    async def scenario(database):
        await seen_and_undone(database, monkeypatch, metadata, statistics_run, exact)

    registry_database(scenario, pool_size=8)


@REVERTS
def test_an_upload_in_flight_with_the_field_the_revert_changes_needs_one_try(registry_database, monkeypatch, exact):
    """The upload carries the very field the revert changes. Before the gate came first, either revert met it at that
    field's statistics row and was right by running twice."""

    async def scenario(database):
        await seen_and_undone(database, monkeypatch, {'edited': 5}, False, exact)

    registry_database(scenario, pool_size=8)


@REVERTS
def test_an_edit_in_flight_of_a_newer_sample_is_there_after_the_undo(registry_database, monkeypatch, exact):
    """The sample was added since the version, and the edit is of a field the revert doesn't change. Before the gate
    came first, the automatic snapshot of a revert that keeps newer samples had the value from before the edit, and the
    undo wrote it back. An exact revert met the edited row, which it deletes, and was right by running twice."""

    async def scenario(database):
        old = await add('s3://was/a.jpg', metadata={'n': 1, 'edited': 1})
        before = await saved()
        await datasets.update_sample(1, old, datasets.SampleUpdate(metadata={'edited': 2}), USER)
        newer = await add('s3://held/x.jpg', metadata={'n': 1})
        tries = at_each_try(monkeypatch)
        edit = datasets.update_sample(1, newer, datasets.SampleUpdate(metadata={'n': 2}), USER)
        _, answer = await reverted_during(database, edit, before, exact)
        runs, value = len(tries), "SELECT metadata->'n' FROM samples WHERE id = $1"
        found = {'after the revert': await database.fetchval(value, newer)}
        found['in the automatic snapshot'] = await database.fetchval(
            "SELECT metadata->'n' FROM version_snapshots WHERE version_id = $1 AND sample_id = $2",
            answer['auto_snapshot_id'],
            newer,
        )
        await revert(answer['auto_snapshot_id'])
        found['after the undo'] = await database.fetchval(value, newer)
        assert found == {
            'after the revert': None if exact else 2,
            'in the automatic snapshot': 2,
            'after the undo': 2,
        }
        assert runs == 1

    registry_database(scenario, pool_size=8)


@pytest.mark.parametrize('known', [False, True], ids=['a field new to the dataset', 'a field the dataset has'])
def test_an_object_in_flight_is_linked_to_the_image_the_revert_brings_back(registry_database, monkeypatch, known):
    async def scenario(database):
        image, other = await add('s3://was/a.jpg'), await add('s3://was/b.jpg')
        if known:
            await add('s3://was/o', media_type='object', metadata={'parent_id': other})
        before = await saved()
        await datasets.delete_sample(1, image, USER)
        tries = at_each_try(monkeypatch)
        upload = add('s3://held/x.jpg', media_type='object', metadata={'parent_id': image})
        uploaded, answer = await reverted_during(database, upload, before, exact=False, restore_deleted=True)
        assert answer['samples_restored'] == 1
        parent = 'SELECT parent_id FROM samples WHERE id = $1'
        assert (await database.fetchval(parent, uploaded), len(tries)) == (image, 1)

    registry_database(scenario, pool_size=8)


@pytest.mark.parametrize('conflicts', [1, 2, 3])
def test_no_upload_gets_in_between_two_tries(registry_database, monkeypatch, conflicts):
    """The first tries meet a true serialization error: a row they are about to write is written, without the gate,
    after they fixed what they see. An upload begun during the first try waits at the gate until the last has ended,
    and is then a new sample like any other."""

    async def scenario(database):
        sample = await add('s3://was/a.jpg', metadata={'n': 1})
        before = await saved()
        await datasets.update_sample(1, sample, datasets.SampleUpdate(metadata={'n': 2}), USER)
        uploads: list = []

        async def meanwhile(number, connection):
            if number == 1:
                uploads.append(asyncio.create_task(add('s3://new/x.jpg', metadata={'n': 9})))
            await waits_for(database, GATE, uploads[0])  # still, at every try
            holders = await locks(database, GATE, granted=True)
            assert {row['pid'] for row in holders} == {tries[0]}
            if number <= conflicts:
                await database.execute('UPDATE samples SET tags = $2 WHERE id = $1', sample, [f'conflict {number}'])

        tries = at_each_try(monkeypatch, meanwhile)
        room = AsyncMock()
        monkeypatch.setattr(versions, 'require_free_space', room)
        reverting = asyncio.create_task(revert(before))
        try:
            if conflicts < 3:
                answer = await asyncio.wait_for(reverting, LIMIT)
                assert await in_version(database, answer['auto_snapshot_id']) == {sample}
                assert answer['samples_removed'] == 0
            else:
                with pytest.raises(HTTPException, match='Dataset changed during restore') as refused:
                    await asyncio.wait_for(reverting, LIMIT)
                assert refused.value.status_code == 409
                assert await database.fetchval('SELECT count(*) FROM dataset_versions') == 1
            uploaded = await asyncio.wait_for(uploads[0], LIMIT)
        finally:
            await ended(reverting, *uploads)
        assert await in_dataset(database) == {sample, uploaded}
        n = await database.fetchval("SELECT metadata->'n' FROM samples WHERE id = $1", sample)
        assert n == (1 if conflicts < 3 else 2)
        # One connection for all of them, and the room for the snapshot asked before each.
        assert len(tries) == min(conflicts + 1, 3) and len(set(tries)) == 1
        assert room.await_count == len(tries)
        await both_locks_free(database)

    registry_database(scenario, pool_size=8)


@pytest.mark.parametrize('why', ['a bulk job', 'no such version', 'a version without its samples'])
def test_what_refuses_a_revert_at_once_does_so_with_an_upload_in_flight(registry_database, why):
    async def scenario(database):
        await add('s3://was/a.jpg', metadata={'n': 1})
        before = await saved()
        if why == 'a bulk job':
            job = submitted(
                await datasets.bulk_tag_samples(1, datasets.BulkTagRequest(filters={}, add_tags=['x']), USER),
            )
            expected = (409, f'job {job} (queued')
        elif why == 'no such version':
            before += 1000
            expected = (404, 'Version not found')
        else:
            await database.execute('UPDATE dataset_versions SET include_metadata = FALSE WHERE id = $1', before)
            expected = (400, 'hash-only version')
        async with upload_in_flight(database) as (upload, _):
            as_it_was = await everything(database)
            with pytest.raises(HTTPException) as refused:
                await asyncio.wait_for(revert(before), LIMIT)
            assert not upload.done()  # it was let go by nobody, so a revert that waited for it would still wait
            assert refused.value.status_code == expected[0] and expected[1] in str(refused.value.detail)
            assert await everything(database) == as_it_was
            assert not await locks(database, INDEX_OPERATION)
        await both_locks_free(database)

    registry_database(scenario, pool_size=8)


def test_a_bulk_job_unfinished_by_the_end_of_the_wait_refuses_the_revert(registry_database):
    """The question is asked again with the gate held: as the transaction's first."""

    async def scenario(database):
        await add('s3://was/a.jpg', metadata={'n': 1})
        before = await saved()
        job = submitted(await datasets.bulk_tag_samples(1, datasets.BulkTagRequest(filters={}, add_tags=['x']), USER))
        await database.execute("UPDATE jobs SET state = 'succeeded' WHERE id = $1", job)
        async with upload_in_flight(database) as (upload, let_go):
            reverting = asyncio.create_task(revert(before))
            try:
                await waits_for(database, GATE, reverting)
                await database.execute("UPDATE jobs SET state = 'queued' WHERE id = $1", job)
                await let_go()
                uploaded = await asyncio.wait_for(upload, LIMIT)
                with pytest.raises(HTTPException, match=f'job {job}'):
                    await asyncio.wait_for(reverting, LIMIT)
            finally:
                await ended(reverting)
        assert uploaded in await in_dataset(database)
        assert await database.fetchval('SELECT count(*) FROM dataset_versions') == 1
        await both_locks_free(database)

    registry_database(scenario, pool_size=8)


def test_behind_a_map_refit_the_revert_is_refused_with_its_end(registry_database):
    async def scenario(database):
        await add('s3://was/a.jpg', metadata={'n': 1})
        before = await saved()
        as_it_was = await everything(database)
        refit = await hold(database, swap=True)
        try:
            with pytest.raises(HTTPException) as refused:
                await asyncio.wait_for(revert(before), LIMIT)
            assert refused.value.status_code == 409
            assert field_registry.MAP_SWAP_HEADER in (refused.value.headers or {})
            assert not await locks(database, INDEX_OPERATION)
        finally:
            await release(database, refit)
        assert await everything(database) == as_it_was
        await both_locks_free(database)

    registry_database(scenario)


ENDS: dict = {
    'it fails': RuntimeError,
    'the server ends its session': (asyncpg.PostgresError, asyncpg.InterfaceError),
    'the request is cancelled': asyncio.CancelledError,
}


@pytest.mark.parametrize('how', ENDS)
def test_a_revert_that_ends_while_it_holds_the_gate_lets_it_go(registry_database, monkeypatch, how):
    async def scenario(database):
        sample = await add('s3://was/a.jpg', metadata={'n': 1})
        before = await saved()
        await datasets.update_sample(1, sample, datasets.SampleUpdate(metadata={'n': 2}), USER)
        await add('s3://was/b.jpg')
        as_it_was = await everything(database)
        real, reached = versions._repair_restored, asyncio.Event()

        async def ends(connection, dataset_id):  # everything is written, nothing committed
            pid = await connection.fetchval('SELECT pg_backend_pid()')
            assert {(row['pid'], row['granted']) for row in await locks(database, GATE)} == {(pid, True)}
            if how == 'it fails':
                raise RuntimeError('the repair broke')
            if how == 'the server ends its session':
                assert await database.fetchval('SELECT pg_terminate_backend($1)', pid)
            reached.set()
            await connection.execute('SELECT pg_sleep(60)')  # the cancellation, or the end of the session, comes here

        monkeypatch.setattr(versions, '_repair_restored', ends)
        reverting = asyncio.create_task(revert(before))
        try:
            if how == 'the request is cancelled':
                await asyncio.wait_for(reached.wait(), LIMIT)
                reverting.cancel()
            with pytest.raises(ENDS[how]):
                await asyncio.wait_for(asyncio.shield(reverting), LIMIT)
        finally:
            await ended(reverting)
        await both_locks_free(database)
        assert await everything(database) == as_it_was
        # The next one goes through, on whatever connection the pool gives it.
        monkeypatch.setattr(versions, '_repair_restored', real)
        assert (await asyncio.wait_for(revert(before), LIMIT))['samples_removed'] == 1
        assert await in_dataset(database) == {sample}

    registry_database(scenario, pool_size=8)


@pytest.mark.parametrize('how', list(ENDS)[1:])
def test_a_revert_that_ends_while_it_waits_at_the_gate_leaves_nothing(registry_database, how):
    async def scenario(database):
        sample = await add('s3://was/a.jpg', metadata={'n': 1})
        before = await saved()
        as_it_was = await everything(database)
        async with upload_in_flight(database) as (upload, let_go):
            reverting = asyncio.create_task(revert(before))
            try:
                pid = await waits_for(database, GATE, reverting)
                if how == 'the request is cancelled':
                    reverting.cancel()
                else:
                    assert await database.fetchval('SELECT pg_terminate_backend($1)', pid)
                with pytest.raises(ENDS[how]):
                    await asyncio.wait_for(asyncio.shield(reverting), LIMIT)
            finally:
                await ended(reverting)

            async def out_of_the_way():  # of the gate's holders and waiters, only the upload is left
                left = await locks(database, GATE, INDEX_OPERATION)
                return len(left) == 1 and left[0]['kind'] == GATE and left[0]['granted'] and left[0]['pid'] != pid

            await until(out_of_the_way)
            assert await everything(database) == as_it_was and not upload.done()
            # A second upload shares the gate: no revert stands in its way any more.
            second = await asyncio.wait_for(add('s3://new/y.jpg'), LIMIT)
            await let_go()
            first = await asyncio.wait_for(upload, LIMIT)
        await both_locks_free(database)
        assert await in_dataset(database) == {sample, first, second}
        assert (await asyncio.wait_for(revert(before), LIMIT))['samples_removed'] == 2

    registry_database(scenario, pool_size=8)
