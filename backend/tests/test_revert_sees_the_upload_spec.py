"""A revert sees the upload it waited for (contract g50a, rules 1 to 6), tested where a caller meets it: the HTTP API
signed in with real API tokens (the region tests' world: a database of its own per test, made from this checkout's
schema), and the rows. Written from the contract, not from the code of the fix.

A revert waits at the dataset's gate for the uploads in flight. What it then reads must hold what they committed: else
the uploaded samples are missing from the automatic snapshot the revert takes, and undoing the revert deletes them, in
no version, without a word.

How a write is held in flight (in_flight): the app's own handler, add_samples (or a sample's edit), runs to its end on
a session of the test's own, inside a transaction the test has open. So it has taken the gate as any upload does,
shared and until its transaction ends, and has written its sample, the fields and the statistics; only its commit is
missing, and comes on the test's word (land). Each test first sees the revert waiting at the gate in pg_locks, then
says the word: nothing is slept for or timed.

How a revert is stopped or failed at a moment (placed): a trigger of the test's on a row every revert writes, its
automatic snapshot's or the image it brings back. It counts the revert's runs in a sequence, which a rollback doesn't
take back; stops run n while the test holds the lock (STOP, n); and fails the first runs with an error of the test's
choice.

The dataset: a, b and c in the version `saved`; since then a's note is edited, b deleted and d added. The upload is
upload.jpg, in the four states of the contract's section 1. A revert is asked for as the page asks: exact, or keeping
newer samples.

Where the contract leaves a point open, these tests read it this way:
- An internal error is any error the app raises: the test client hands it on where a server answers 500.
- "Nothing is changed": the samples, fields, statistics, tags, jobs, views, versions, their recorded samples and the
  dataset's own row read the same before and after.
- An edit of a sample takes the gate as an upload does, so rule 2 holds for it as well.
"""

import asyncio
import contextlib
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from typing import Any, NamedTuple, Optional

import asyncpg
import httpx
import pytest

from backend import database as database_module
from backend import job_queue
from backend.database import PLANNING, init_connection
from backend.field_registry import (
    MAP_RANK_APPLICATION,
    MAP_SWAP_APPLICATION,
    MAP_SWAP_HEADER,
    map_swap_refusal,
)
from backend.routers import datasets
from backend.tests import test_regions_spec, test_upgrade_paths
from backend.tests import test_write_keeps_type_spec as spec
from backend.tests.test_access_rule_spec import ADMIN
from backend.tests.test_regions_spec import ADMIN_USER, Regions, post
from backend.tests.test_write_keeps_type_spec import Metadata, add, make, patch, refresh

database = test_upgrade_paths.database
regions_world = test_regions_spec.regions_world
pytestmark = spec.pytestmark

GATE = 20261016  # the dataset's gate (field_registry.lock_field_lifecycle)
INDEX_OPERATION = 20261017  # the dataset's index-operation lock, which a revert holds too
STOP = 5050  # this module's own: (STOP, n) stops a revert's run n
CEILING = 25  # seconds until something waited for counts as never coming
TEST_CEILING = 120  # seconds for one test's scenario

A, B, C, D, UPLOAD = 'a.jpg', 'b.jpg', 'c.jpg', 'd.jpg', 'upload.jpg'

Rows = dict[int, tuple]


class State(NamedTuple):
    metadata: Metadata  # what the upload's sample carries
    statistics_run: bool


STATES = {
    'no-metadata-statistics-never-run': State({}, False),
    'only-a-field-new-to-the-dataset': State({'fresh': 7}, False),
    'a-field-the-dataset-has': State({'score': 5}, False),
    'no-metadata-statistics-run': State({}, True),
}

# The parameters of the request: the first two are the page's (its box "keep what was added since" unticked, ticked).
KINDS = {
    'exact': {'exact_membership': 'true', 'restore_settings': 'false'},
    'keeping-newer-samples': {'exact_membership': 'false', 'restore_settings': 'false'},
    'keeping-newer-and-bringing-back-deleted': {'exact_membership': 'false', 'restore_deleted': 'true'},
}


class Dataset(NamedTuple):
    id: int
    ids: dict[str, int]  # by filepath, b's too, though deleted
    saved: int  # the version


@pytest.fixture
def world(regions_world):
    """regions_world with a ceiling on each test's scenario."""

    def run(scenario: Callable[[Regions], Awaitable[None]]) -> None:
        async def bounded(r: Regions) -> None:
            async with asyncio.timeout(TEST_CEILING):
                await scenario(r)

        regions_world(bounded)

    return run


async def dataset(r: Regions, *, statistics_run: bool = False) -> Dataset:
    first: dict[str, Metadata] = {
        A: {'score': 1, 'note': 'a'},
        B: {'score': 2, 'note': 'b'},
        C: {'score': 3, 'note': 'c'},
    }
    dataset_id, ids = await make(r, 'reverted', first)
    version = await post(r, f'/api/datasets/{dataset_id}/versions', {'name': 'saved'})
    assert version.status_code == 200, version.text
    edited = await patch(r, dataset_id, ids[A], {'metadata': {'note': 'edited since'}})
    assert edited.status_code == 200, edited.text
    deleted = await r.call(ADMIN, 'DELETE', f'/api/datasets/{dataset_id}/samples/{ids[B]}')
    assert deleted.status_code == 200, deleted.text
    added = await add(r, dataset_id, {D: {'score': 4}})
    assert added.status_code == 200, added.text
    if statistics_run:
        await refresh(r, dataset_id)
    return Dataset(dataset_id, {**ids, D: added.json()['ids'][0]}, version.json()['id'])


# --- The rows ---

SAMPLE = 'filepath, media_type, tags, metadata::text, location::text, heading'


async def live(source: Any, d: Dataset) -> Rows:
    """The dataset's samples, by id, as the session or pool `source` sees them."""
    rows = await source.fetch(f'SELECT id, {SAMPLE} FROM samples WHERE dataset_id = $1', d.id)
    return {row['id']: tuple(row)[1:] for row in rows}


async def recorded(r: Regions, version_id: int) -> Rows:
    """The version's samples, by id, in the form of `live`."""
    sql = f'SELECT sample_id, {SAMPLE} FROM version_snapshots WHERE version_id = $1'
    rows = await r.database.fetch(sql, version_id)
    return {row['sample_id']: tuple(row)[1:] for row in rows}


def names(rows: Rows) -> list[str]:
    return sorted(row[0] for row in rows.values())


async def fields(source: Any, d: Dataset) -> list[tuple]:
    rows = await source.fetch(
        "SELECT field_name, field_type, origin FROM dataset_fields WHERE dataset_id = $1 AND origin <> 'system' "
        'ORDER BY field_name',
        d.id,
    )
    return [tuple(row) for row in rows]


async def image_of(r: Regions, sample_id: int) -> Optional[int]:
    """The image the object is linked to."""
    return await r.database.fetchval('SELECT parent_id FROM samples WHERE id = $1', sample_id)


# Everything of a dataset a revert could write.
WHOLE = {
    **spec.WRITTEN,
    'links': 'SELECT id, parent_id FROM samples WHERE dataset_id = $1 ORDER BY id',
    'views': 'SELECT to_jsonb(views)::text FROM views WHERE dataset_id = $1 ORDER BY id',
    'versions': 'SELECT to_jsonb(dataset_versions)::text FROM dataset_versions WHERE dataset_id = $1 ORDER BY id',
    'recorded samples': 'SELECT version_id, sample_id FROM version_snapshots JOIN dataset_versions '
    'ON dataset_versions.id = version_id WHERE dataset_id = $1 ORDER BY version_id, sample_id',
    'the dataset': 'SELECT to_jsonb(datasets)::text FROM datasets WHERE id = $1',
}


async def whole(source: Any, d: Dataset) -> dict[str, list[tuple]]:
    return {name: [tuple(row) for row in await source.fetch(sql, d.id)] for name, sql in WHOLE.items()}


# --- The locks ---


class Lock(NamedTuple):
    mode: str
    granted: bool
    pid: int


async def locks(r: Regions, key: int, number: int) -> list[Lock]:
    """Who holds, and who waits for, the advisory lock (key, number)."""
    rows = await r.database.fetch(
        """SELECT mode, granted, pid FROM pg_locks
           WHERE locktype = 'advisory' AND classid = $1 AND objid = $2 AND objsubid = 2
             AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
           ORDER BY granted DESC, pid""",
        key,
        number,
    )
    return [Lock(*row) for row in rows]


async def at_the_gate(r: Regions, d: Dataset, mode: str = 'ExclusiveLock') -> list[Lock]:
    """The locks at the gate, held or waited for: a revert's (exclusive) or the uploads' (ShareLock)."""
    return [lock for lock in await locks(r, GATE, d.id) if lock.mode == mode]


async def waits(r: Regions, d: Dataset, mode: str = 'ExclusiveLock') -> bool:
    return any(not lock.granted for lock in await at_the_gate(r, d, mode))


async def nothing_held(r: Regions, d: Dataset) -> bool:
    """Neither the gate nor the index operation's lock is held or waited for by anyone."""
    return not await locks(r, GATE, d.id) and not await locks(r, INDEX_OPERATION, d.id)


# --- Requests, and waiting for a state of the database ---

Ask = Callable[[Coroutine[Any, Any, Any]], 'asyncio.Task[Any]']


@contextlib.asynccontextmanager
async def asking() -> AsyncIterator[Ask]:
    """ask(request) starts the request beside the test; none outlives the block."""
    tasks: list[asyncio.Task[Any]] = []

    def ask(request: Coroutine[Any, Any, Any]) -> 'asyncio.Task[Any]':
        tasks.append(asyncio.create_task(request))
        return tasks[-1]

    try:
        yield ask
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def revert(r: Regions, d: Dataset, version_id: int, kind: str = 'exact') -> Coroutine[Any, Any, httpx.Response]:
    return r.call(ADMIN, 'POST', f'/api/datasets/{d.id}/versions/{version_id}/revert', params=KINDS[kind])


def outcome(task: 'asyncio.Task[Any]') -> tuple[Optional[int], str]:
    """An ended request's status and text; no status for one that was cancelled or that the app raised an error for."""
    if task.cancelled():
        return None, 'cancelled'
    error = task.exception()
    if error is not None:
        return None, f'{type(error).__name__}: {error}'
    return task.result().status_code, task.result().text


async def ended(task: 'asyncio.Task[Any]') -> tuple[Optional[int], str]:
    await asyncio.wait({task}, timeout=CEILING)
    assert task.done(), f'no answer within {CEILING} seconds'
    return outcome(task)


async def ok(task: 'asyncio.Task[Any]') -> dict[str, Any]:
    status, text = await ended(task)
    assert status == 200, (status, text)
    return task.result().json()


async def until(what: str, seen: Callable[[], Awaitable[bool]], *asked: 'asyncio.Task[Any]') -> None:
    """Wait for a state of the database that lasts until the test goes on, while the requests `asked` run."""
    deadline = time.monotonic() + CEILING
    while not await seen():
        for task in asked:
            assert not task.done(), f'{what}: not seen, the request ended first with {outcome(task)}'
        assert time.monotonic() < deadline, f'{what}: not seen within {CEILING} seconds'
        await asyncio.sleep(0.01)


async def waiting_at_the_gate(r: Regions, d: Dataset, reverting: 'asyncio.Task[Any]') -> Lock:
    """Wait until the revert waits in the gate's queue; its place there."""
    places: list[Lock] = []

    async def seen() -> bool:
        places.extend(lock for lock in await at_the_gate(r, d) if not lock.granted)
        return bool(places)

    await until('the revert waiting at the gate', seen, reverting)
    return places[0]


# --- A write in flight ---


@contextlib.asynccontextmanager
async def session(r: Regions) -> AsyncIterator[asyncpg.Connection]:
    """A database session of the test's own, beside the app's pool."""
    connection = await asyncpg.connect(r.url, server_settings=PLANNING)
    try:
        await init_connection(connection)
        yield connection
    finally:
        await connection.close()


class OneSession:
    """The app's pool as the held write sees it: the test's session, whose transaction the test has open."""

    def __init__(self, connection: asyncpg.Connection):
        self.connection = connection

    @contextlib.asynccontextmanager
    async def acquire(self, **_: Any) -> AsyncIterator[asyncpg.Connection]:
        yield self.connection


class Flight(NamedTuple):
    connection: asyncpg.Connection  # sees what is committed and what the write has written
    answer: Any  # the handler's
    land: Callable[[], Awaitable[None]]  # commits it, which lets go of the gate


@contextlib.asynccontextmanager
async def in_flight(r: Regions, d: Dataset, write: Callable[[], Awaitable[Any]]) -> AsyncIterator[Flight]:
    """`write` (a handler of the app's) done but for its commit; rolled back if the test never lets it land."""
    async with session(r) as connection:
        transaction = connection.transaction()
        await transaction.start()
        with r.monkeypatch.context() as patched:
            patched.setattr(database_module.db, 'pool', OneSession(connection))
            answer = await write()
        assert await locks(r, GATE, d.id) == [Lock('ShareLock', True, connection.get_server_pid())]
        yield Flight(connection, answer, transaction.commit)


def uploading(d: Dataset, metadata: Metadata, **own: Any) -> Callable[[], Awaitable[Any]]:
    sample = {'filepath': UPLOAD, **({'metadata': metadata} if metadata else {}), **own}
    return lambda: datasets.add_samples(d.id, {'samples': [sample]}, user=ADMIN_USER)


# --- A revert stopped, failed and counted ---

SNAPSHOT_TAKEN = ('dataset_versions', 'TRUE')  # the row of the revert's automatic snapshot, one a run
BROUGHT_BACK = ('samples', f"NEW.filepath = '{B}'")  # the deleted image's row, after the snapshot is taken


class Placed:
    def __init__(self, r: Regions, connection: asyncpg.Connection):
        self.r, self.connection = r, connection

    async def stopped_at(self, run: int) -> list[int]:
        """The sessions stopped in the revert's run `run`."""
        return [lock.pid for lock in await locks(self.r, STOP, run) if not lock.granted]

    async def stopped(self, run: int, reverting: 'asyncio.Task[Any]') -> None:
        async def seen() -> bool:
            return bool(await self.stopped_at(run))

        await until(f"the revert's run {run}, stopped", seen, reverting)

    async def let_go(self, run: int) -> None:
        assert await self.connection.fetchval('SELECT pg_advisory_unlock($1, $2)', STOP, run)

    async def runs(self) -> int:
        return await self.r.database.fetchval('SELECT CASE WHEN is_called THEN last_value ELSE 0 END FROM spec_runs')


@contextlib.asynccontextmanager
async def placed(
    r: Regions,
    at: tuple[str, str] = SNAPSHOT_TAKEN,
    *,
    stops: tuple[int, ...] = (),
    fails: int = 0,
    code: str = '40001',
) -> AsyncIterator[Placed]:
    """Counts the runs of the reverts asked for from now on, as each writes the row `at`; stops the runs `stops` there
    until let go; fails the first `fails` runs there with the SQLSTATE `code` (40001: a serialization error). Made
    before a write is held in flight: a trigger can't be made while one writes the table."""
    table, condition = at
    await r.database.execute('CREATE SEQUENCE spec_runs')
    await r.database.execute(
        f"""CREATE FUNCTION spec_run() RETURNS trigger LANGUAGE plpgsql AS $$
            DECLARE run INTEGER := nextval('spec_runs');
            BEGIN
                PERFORM pg_advisory_xact_lock_shared({STOP}, run);
                IF run <= {fails} THEN
                    RAISE EXCEPTION 'placed by the test in run %', run USING ERRCODE = '{code}';
                END IF;
                RETURN NEW;
            END $$""",
    )
    await r.database.execute(
        f'CREATE TRIGGER spec_run BEFORE INSERT ON {table} FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION spec_run()',
    )
    async with session(r) as connection:
        for run in stops:
            await connection.execute('SELECT pg_advisory_lock($1, $2)', STOP, run)
        yield Placed(r, connection)


# --- Rules 1, 2 and 3: the four states, each kind of revert, and the undo ---


@pytest.mark.parametrize('kind', ['exact', 'keeping-newer-samples'])
@pytest.mark.parametrize('state', list(STATES))
def test_1_2_3_a_revert_and_its_undo_hold_the_upload_the_revert_waited_for(world, state, kind):
    """The upload is a part of the dataset as it was before the revert: the automatic snapshot holds it with
    everything else, as it was; an exact revert removes it with d, the other newer sample, and counts it, and leaves
    exactly the version's samples; one that keeps newer samples keeps it. The undo, an exact revert to the automatic
    snapshot, brings back exactly what was there, its fields too. No lock is left."""

    async def scenario(r: Regions) -> None:
        d = await dataset(r, statistics_run=STATES[state].statistics_run)
        async with asking() as ask, in_flight(r, d, uploading(d, STATES[state].metadata)) as upload:
            before, fields_before = await live(upload.connection, d), await fields(upload.connection, d)
            assert names(before) == [A, C, D, UPLOAD]
            reverting = ask(revert(r, d, d.saved, kind))
            await waiting_at_the_gate(r, d, reverting)
            await upload.land()
            answer = await ok(reverting)
            free = await nothing_held(r, d)
            after = await live(r.database, d)
            snapshot = await recorded(r, answer['auto_snapshot_id'])
            undone = await ok(ask(revert(r, d, answer['auto_snapshot_id'])))
            free = free and await nothing_held(r, d)
            at_last = await live(r.database, d)

        def counts(body: dict[str, Any]) -> tuple[int, int, int]:
            return body['samples_removed'], body['samples_restored'], body['samples_reverted']

        exact = kind == 'exact'
        assert {
            'in the automatic snapshot': names(snapshot),
            'in the dataset after the revert': names(after),
            'the revert says it removed, restored and reverted': counts(answer),
            'in the dataset after the undo': names(at_last),
            'the undo says it removed, restored and reverted': counts(undone),
            'no lock is left': free,
        } == {
            'in the automatic snapshot': [A, C, D, UPLOAD],
            'in the dataset after the revert': [A, B, C] if exact else [A, C, D, UPLOAD],
            'the revert says it removed, restored and reverted': (2, 1, 2) if exact else (0, 0, 2),
            'in the dataset after the undo': [A, C, D, UPLOAD],
            'the undo says it removed, restored and reverted': (1, 2, 2) if exact else (0, 0, 4),
            'no lock is left': True,
        }
        saved = await recorded(r, d.saved)
        # Only the version's samples that were still there are written by a revert that keeps the newer ones.
        assert after == (saved if exact else {**before, **{key: saved[key] for key in saved.keys() & before.keys()}})
        assert snapshot == before
        assert at_last == before
        assert await fields(r.database, d) == fields_before

    world(scenario)


# --- Rule 2: an edit in flight ---


def test_2_the_undo_keeps_an_edit_the_revert_waited_for(world):
    """d, newer than the version, is being edited when a revert that keeps newer samples begins: the automatic snapshot
    holds the edited value, and the undo leaves it, not the value from before the edit."""

    async def scenario(r: Regions) -> None:
        d = await dataset(r)
        edit = datasets.SampleUpdate(metadata={'score': 40})
        async with (
            asking() as ask,
            in_flight(r, d, lambda: datasets.update_sample(d.id, d.ids[D], edit, ADMIN_USER)) as editing,
        ):
            before = await live(editing.connection, d)
            reverting = ask(revert(r, d, d.saved, 'keeping-newer-samples'))
            await waiting_at_the_gate(r, d, reverting)
            await editing.land()
            answer = await ok(reverting)
            snapshot = await recorded(r, answer['auto_snapshot_id'])
            await ok(ask(revert(r, d, answer['auto_snapshot_id'])))
            at_last = await live(r.database, d)
        edited = before[d.ids[D]]
        assert '40' in edited[3]
        assert {'in the automatic snapshot': snapshot[d.ids[D]], 'after the undo': at_last[d.ids[D]]} == {
            'in the automatic snapshot': edited,
            'after the undo': edited,
        }
        assert snapshot == at_last == before

    world(scenario)


# --- Rule 4: an object in flight ---


@pytest.mark.parametrize('kind', ['keeping-newer-and-bringing-back-deleted', 'exact'])
def test_4_an_object_in_flight_that_names_an_image_the_revert_brings_back(world, kind):
    """The object names b, which is deleted, so it has no image as it is written. A revert that keeps it and brings b
    back links the two; an exact one removes it, newer than the version, and counts it. Either way the automatic
    snapshot holds it, and after the undo it is there as before, without an image, b being gone again."""

    async def scenario(r: Regions) -> None:
        d = await dataset(r)
        write = uploading(d, {'parent_id': d.ids[B]}, media_type='object')
        async with asking() as ask, in_flight(r, d, write) as upload:
            [crop] = upload.answer['ids']
            before = await live(upload.connection, d)
            assert await upload.connection.fetchval('SELECT parent_id FROM samples WHERE id = $1', crop) is None
            reverting = ask(revert(r, d, d.saved, kind))
            await waiting_at_the_gate(r, d, reverting)
            await upload.land()
            answer = await ok(reverting)
            after, image = await live(r.database, d), await image_of(r, crop)
            snapshot = await recorded(r, answer['auto_snapshot_id'])
            await ok(ask(revert(r, d, answer['auto_snapshot_id'])))
            at_last = await live(r.database, d)
        exact = kind == 'exact'
        assert {
            'in the dataset after the revert': names(after),
            "the object's image after the revert": image,
            'removed': answer['samples_removed'],
            'brought back': answer['samples_restored'],
            'in the automatic snapshot': names(snapshot),
            'in the dataset after the undo': names(at_last),
        } == {
            'in the dataset after the revert': [A, B, C] if exact else [A, B, C, D, UPLOAD],
            "the object's image after the revert": None if exact else d.ids[B],
            'removed': 2 if exact else 0,
            'brought back': 1,
            'in the automatic snapshot': [A, C, D, UPLOAD],
            'in the dataset after the undo': [A, C, D, UPLOAD],
        }
        assert snapshot == at_last == before
        assert await image_of(r, crop) is None

    world(scenario)


# --- Rule 5: the gate's own wait, and what holds it ---


@pytest.mark.parametrize('phase', ['swap', 'rank'])
def test_5_a_revert_refused_at_the_gate_changes_nothing_and_leaves_no_automatic_snapshot(world, phase):
    """A map re-fit holds the gate, named as one names itself: exclusively while it swaps its map in, shared while it
    ranks it. The revert is refused as every write behind it is, in the gate's own words, with the time until the
    re-fit must end. Once the gate is let go the same revert goes through."""

    async def scenario(r: Regions) -> None:
        d = await dataset(r)
        before = await whole(r.database, d)
        application = {'swap': MAP_SWAP_APPLICATION, 'rank': MAP_RANK_APPLICATION}[phase]
        take = {'swap': 'pg_advisory_lock', 'rank': 'pg_advisory_lock_shared'}[phase]
        async with asking() as ask, session(r) as refit:
            now = await refit.fetchval('SELECT extract(epoch FROM clock_timestamp())::float8')
            await refit.execute(f"SET application_name = '{application} {math.ceil(now + 240)}'")
            await refit.execute(f'SELECT {take}($1, $2)', GATE, d.id)
            refused = ask(revert(r, d, d.saved))
            status, text = await ended(refused)
            assert status == 409, (status, text)
            seconds = int(refused.result().headers[MAP_SWAP_HEADER])
            assert 0 < seconds <= 241
            assert refused.result().json()['detail'] == map_swap_refusal(seconds, phase).detail
            assert await whole(r.database, d) == before
            await refit.execute('SELECT pg_advisory_unlock_all()')
            assert await nothing_held(r, d)
            await ok(ask(revert(r, d, d.saved)))
        assert names(await live(r.database, d)) == [A, B, C]

    world(scenario)


def test_5_a_revert_that_an_unfinished_bulk_job_refuses_is_refused_at_once_not_after_the_wait(world):
    """A bulk edit is queued and an upload in flight: the revert's 409, naming the job, comes while the upload is
    still held, without the revert ever waiting at the gate."""

    async def scenario(r: Regions) -> None:
        d = await dataset(r)
        body = {'sample_ids': [d.ids[C]], 'metadata': {'note': 'later'}, 'background': True}
        queued = await post(r, f'/api/datasets/{d.id}/samples/bulk-set', body)
        assert queued.status_code == 202, queued.text
        async with asking() as ask, in_flight(r, d, uploading(d, {})) as upload:
            before = await whole(upload.connection, d)
            reverting = ask(revert(r, d, d.saved))

            async def answered_or_waiting() -> bool:
                return reverting.done() or await waits(r, d)

            await until("the revert's answer", answered_or_waiting)
            assert reverting.done(), 'the revert waits at the gate behind the upload'
            status, text = outcome(reverting)
            assert status == 409 and queued.json()['job_id'] in text, (status, text)
            await upload.land()
        assert await nothing_held(r, d)
        assert await whole(r.database, d) == before

    world(scenario)


def test_5_a_revert_is_refused_by_a_bulk_job_that_came_while_it_waited(world):
    """The question is asked again once the gate is held: a bulk job that is there by then refuses the revert. The route
    that asks for one is itself refused while a revert waits, which holds the index operation's lock meanwhile, so the
    job is queued by the queue's own function."""

    async def scenario(r: Regions) -> None:
        d = await dataset(r)
        async with asking() as ask, in_flight(r, d, uploading(d, {})) as upload:
            reverting = ask(revert(r, d, d.saved))
            await waiting_at_the_gate(r, d, reverting)
            body = {'sample_ids': [d.ids[C]], 'metadata': {'note': 'later'}, 'background': True}
            asked = await post(r, f'/api/datasets/{d.id}/samples/bulk-set', body)
            assert asked.status_code == 409, asked.text
            job = await job_queue.enqueue_job(
                r.database.pool,
                'bulk_mutation',
                dataset_id=d.id,
                args={'operation': 'set'},
                created_by=ADMIN,
            )
            before = await whole(upload.connection, d)
            await upload.land()
            status, text = await ended(reverting)
        assert status == 409 and str(job['id']) in text, (status, text)
        assert await nothing_held(r, d)
        assert await whole(r.database, d) == before

    world(scenario)


async def saved_with_a_view_whose_name_a_private_one_has_now(r: Regions, d: Dataset) -> int:
    """A version a revert to which is refused once it has begun: it recorded a public view, deleted since, whose name a
    private one has now."""
    made = await post(r, f'/api/datasets/{d.id}/views', {'name': 'evaluation', 'content': {}, 'is_public': True})
    assert made.status_code == 200, made.text
    version = await post(r, f'/api/datasets/{d.id}/versions', {'name': 'with the view'})
    assert version.status_code == 200, version.text
    deleted = await r.call(ADMIN, 'DELETE', f"/api/views/{made.json()['id']}")
    assert deleted.status_code == 200, deleted.text
    private = await post(r, f'/api/datasets/{d.id}/views', {'name': 'evaluation', 'content': {}, 'is_public': False})
    assert private.status_code == 200, private.text
    return version.json()['id']


@pytest.mark.parametrize('failure', ['refused', 'every-try-fails', 'an-internal-error'])
def test_5_a_revert_that_fails_after_it_has_the_gate_leaves_it_free_and_nothing_changed(world, failure):
    """After its wait the revert has the gate, and then: it is refused (a private view has a recorded view's name);
    each of its three tries fails with a serialization error, placed where it writes the image it brings back; or
    another error there ends it. Each time the upload it waited for is there and nothing else has changed, no
    automatic snapshot is left, and the next upload goes straight through."""
    fails, code = {'refused': (0, '40001'), 'every-try-fails': (3, '40001'), 'an-internal-error': (1, 'P0001')}[failure]

    async def scenario(r: Regions) -> None:
        d = await dataset(r)
        version = await saved_with_a_view_whose_name_a_private_one_has_now(r, d) if failure == 'refused' else d.saved
        async with (
            asking() as ask,
            placed(r, BROUGHT_BACK, fails=fails, code=code) as run,
            in_flight(r, d, uploading(d, {})) as upload,
        ):
            before = await whole(upload.connection, d)
            reverting = ask(revert(r, d, version))
            await waiting_at_the_gate(r, d, reverting)
            await upload.land()
            status, text = await ended(reverting)
            if failure == 'refused':
                assert status == 409 and 'evaluation' in text, (status, text)
            elif failure == 'every-try-fails':
                assert status == 409 and 'Dataset changed during restore; retry the operation' in text, (status, text)
            else:
                assert status in (None, 500) and 'placed by the test in run 1' in text, (status, text)
            assert await run.runs() == fails
            assert await nothing_held(r, d)
            assert await whole(r.database, d) == before
            await ok(ask(add(r, d.id, {'next.jpg': {}})))

    world(scenario)


def test_5_no_upload_gets_in_between_two_tries_of_a_revert(world):
    """The first two runs of the revert fail with a serialization error while an upload waits at the gate. In each
    run after it the revert holds the gate and the upload has written nothing; it lands after the last one, and is
    then a sample added since: in the dataset, not in the automatic snapshot, not counted."""

    async def scenario(r: Regions) -> None:
        d = await dataset(r)
        before = await live(r.database, d)
        async with asking() as ask, placed(r, stops=(1, 2, 3), fails=2) as run:
            reverting = ask(revert(r, d, d.saved))
            await run.stopped(1, reverting)
            sending = ask(add(r, d.id, {UPLOAD: {}}))
            await until('the upload waiting at the gate', lambda: waits(r, d, 'ShareLock'), sending)
            for number in (1, 2, 3):
                await run.stopped(number, reverting)
                assert names(await live(r.database, d)) == [A, C, D], f'the upload got in before run {number}'
                assert not sending.done(), outcome(sending)
                assert [lock.granted for lock in await at_the_gate(r, d)] == [True], f'the gate in run {number}'
                await run.let_go(number)
            answer = await ok(reverting)
            uploaded = await ok(sending)
            assert await run.runs() == 3
        assert await nothing_held(r, d)
        assert await recorded(r, answer['auto_snapshot_id']) == before
        assert answer['samples_removed'] == 1  # d
        after = await live(r.database, d)
        assert names(after) == [A, B, C, UPLOAD]
        assert {key: row for key, row in after.items() if key not in uploaded['ids']} == await recorded(r, d.saved)

    world(scenario)


def test_5_no_index_operation_gets_in_between_two_tries_of_a_revert(world):
    """The index operation's lock is taken once as well: one that queues for it while the revert's first run fails gets
    it when the revert has ended, and never makes a further run of the revert refused."""

    async def scenario(r: Regions) -> None:
        d = await dataset(r)
        async with session(r) as other, asking() as ask, placed(r, stops=(1, 2), fails=1) as run:
            reverting = ask(revert(r, d, d.saved))
            await run.stopped(1, reverting)
            operation = ask(other.execute('SELECT pg_advisory_lock($1, $2)', INDEX_OPERATION, d.id))

            async def queued() -> bool:
                return any(not lock.granted for lock in await locks(r, INDEX_OPERATION, d.id))

            await until('the index operation waiting', queued, operation)
            await run.let_go(1)
            await run.stopped(2, reverting)
            assert not operation.done()
            await run.let_go(2)
            await ok(reverting)
            await asyncio.wait({operation}, timeout=CEILING)
            assert operation.done() and operation.exception() is None
        assert names(await live(r.database, d)) == [A, B, C]

    world(scenario)


@pytest.mark.parametrize('how', ['its-session-is-ended', 'its-statement-is-cancelled', 'its-request-is-cancelled'])
@pytest.mark.parametrize('moment', ['waiting-at-the-gate', 'holding-the-gate'])
def test_5_a_revert_that_dies_leaves_the_gate_free_and_nothing_changed(world, moment, how):
    """The revert waits at the gate behind an upload, or has it and is bringing its image back, when the server ends
    the session that has the gate, or the statement (what the pool's limit on a statement does to a wait too long), or
    the request is cancelled. It never answers success; the upload it waited for is there and nothing else has
    changed; no automatic snapshot is left; the locks are free, and the same revert asked for again goes through."""

    async def scenario(r: Regions) -> None:
        d = await dataset(r)
        holding = moment == 'holding-the-gate'
        async with (
            asking() as ask,
            placed(r, BROUGHT_BACK, stops=(1,) if holding else ()) as run,
            in_flight(r, d, uploading(d, {})) as upload,
        ):
            before = await whole(upload.connection, d)
            reverting = ask(revert(r, d, d.saved))
            gate = await waiting_at_the_gate(r, d, reverting)
            if holding:
                await upload.land()
                await run.stopped(1, reverting)
                [gate] = await at_the_gate(r, d)
                assert gate.granted
            if how == 'its-session-is-ended':
                assert await r.database.fetchval('SELECT pg_terminate_backend($1)', gate.pid)
            elif how == 'its-statement-is-cancelled':
                [pid] = await run.stopped_at(1) if holding else [gate.pid]
                assert await r.database.fetchval('SELECT pg_cancel_backend($1)', pid)
            else:
                reverting.cancel()

            async def gone() -> bool:
                return not await at_the_gate(r, d)

            await until('the gate without the revert', gone)
            if holding:
                await run.let_go(1)
            status, text = await ended(reverting)
            assert status is None or status >= 400, (status, text)
            if not holding:
                await upload.land()
            await until('no lock left', lambda: nothing_held(r, d))
            assert await whole(r.database, d) == before
            again = await ok(ask(revert(r, d, d.saved)))
        assert again['samples_removed'] == 2
        assert names(await live(r.database, d)) == [A, B, C]
        assert names(await recorded(r, again['auto_snapshot_id'])) == [A, C, D, UPLOAD]

    world(scenario)


def test_5_an_upload_that_begins_while_a_revert_has_the_gate_lands_after_it_as_a_new_sample(world):
    """It waits, having written nothing, until the revert has ended; it is then a sample like any other added since:
    not in that revert's automatic snapshot and not counted, removed and counted by the next exact revert, held by
    that one's automatic snapshot and brought back by its undo."""

    async def scenario(r: Regions) -> None:
        d = await dataset(r)
        before = await live(r.database, d)
        async with asking() as ask, placed(r, BROUGHT_BACK, stops=(1,)) as run:
            reverting = ask(revert(r, d, d.saved))
            await run.stopped(1, reverting)
            sending = ask(add(r, d.id, {UPLOAD: {'score': 5}}))
            await until('the upload waiting at the gate', lambda: waits(r, d, 'ShareLock'), sending)
            assert await live(r.database, d) == before
            await run.let_go(1)
            first = await ok(reverting)
            await ok(sending)
            assert await nothing_held(r, d)
            assert await recorded(r, first['auto_snapshot_id']) == before
            assert first['samples_removed'] == 1  # d
            with_the_upload = await live(r.database, d)
            assert names(with_the_upload) == [A, B, C, UPLOAD]
            second = await ok(ask(revert(r, d, d.saved)))
            assert second['samples_removed'] == 1
            assert await live(r.database, d) == await recorded(r, d.saved)
            assert await recorded(r, second['auto_snapshot_id']) == with_the_upload
            await ok(ask(revert(r, d, second['auto_snapshot_id'])))
        assert await live(r.database, d) == with_the_upload

    world(scenario)


# --- Rule 6: one run ---


@pytest.mark.parametrize('kind', ['exact', 'keeping-newer-samples'])
@pytest.mark.parametrize('state', list(STATES))
def test_6_a_revert_that_waited_for_an_upload_runs_once(world, state, kind):
    """What the upload wrote is no reason to run the revert again: it takes one automatic snapshot, kept or rolled
    back, whatever the upload wrote. (The runs are counted by the rows of the automatic snapshots, those of runs that
    were rolled back too.)"""

    async def scenario(r: Regions) -> None:
        d = await dataset(r, statistics_run=STATES[state].statistics_run)
        async with (
            asking() as ask,
            placed(r) as run,
            in_flight(r, d, uploading(d, STATES[state].metadata)) as upload,
        ):
            reverting = ask(revert(r, d, d.saved, kind))
            await waiting_at_the_gate(r, d, reverting)
            await upload.land()
            await ok(reverting)
            assert await run.runs() == 1, 'the runs of one revert behind one upload'

    world(scenario)
