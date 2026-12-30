"""What the spec tests of "a field's list of values is never said to be complete while it is not" share (piece g60: the
mirror's sync is its part g60a, the race beside a statistics run its part g60b).

Words, as in the contract. A field's KEPT ROW is its row of dataset_field_stats, its KEPT LIST that row's unique_values
with values_complete. EMPTY and SHORT: the list is said to be complete and lacks a value that a committed sample holds.
TOO LONG: said to be complete and holds a value no sample has. THE GATE: the dataset's advisory lock (GATE). THE PAGE:
the sidebar's fields request, POST /field-stats; a field's OWN request is the same one, for that field alone.

How the tests place one thing beside another, never by a time:
- A writer (`holding`) runs the app's own route or job, and is held at its COMMIT, after its last statement, by a lock
  of the test's own that a deferred trigger of the test's schema asks for. It is SEEN waiting for it (pg_blocking_pids)
  before anything goes on, and let go in a finally. Only the first writer to come is held: one that comes while it is
  held passes by.
- A statistics run (`go`) is the real handler, driven by a runner's slot. `Beside` puts something inside it: after it
  has measured a field and before it publishes it, or after its statements on the field's row and before their commit.
- Something placed between the page's count of a field and its keeping it (`while_the_page_counts`).
Every wait has a ceiling (CEILING), which only fails the test clearly. The app's own time limits are lifted for a held
writer (`unhurried`), so that a slow machine cannot end what the test holds; no limit lifted changes an order.
"""

import asyncio
import contextlib
import json
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable, Optional

import asyncpg
import pytest

from backend import field_kinds, job_queue, statistics
from backend.routers import datasets, followers, versions
from backend.tests import test_field_registry_postgres, test_follower_sync
from backend.tests.test_field_registry_postgres import USER
from backend.tests.test_job_runner import make_worker

registry_database = test_field_registry_postgres.registry_database

CEILING = 120  # seconds: for failing clearly, never what decides
GATE = 20261016  # the dataset's advisory lock (field_registry.lock_field_lifecycle), with the dataset's id
HOLD = (20260060, 1)  # what a held writer waits for: the test has it alone
TURN = (20260060, 2)  # the writer that is held has it, so that another one passes by
Do = Callable[[], Awaitable[Any]]

# --- Internals these tests lean on that the contract does not name. A build that moves one fails with its name. ---
# A run's step says in its checkpoint which field it measures: checkpoint['fields'][checkpoint['field_index']]; what it
# publishes is its StepResult's `publish` (job_runner.StepResult), in the queue's transaction.
CHECKPOINT = ('fields', 'field_index')
# The page's count of a field's values, by the text of its measurement (routers/datasets.py, the queries handed to
# field_registry.cached_distinct_values), spaces as one.
PAGE_COUNTS = {
    'media_type': 'SELECT DISTINCT media_type AS val FROM samples',
    'tags': 'SELECT DISTINCT unnest(tags) AS val FROM samples',
    'reviewed': 'SELECT DISTINCT unnest(reviewed) AS val FROM samples',
    'boxes.label': "jsonb_array_elements(metadata->'boxes')->>'label' AS val",
}

_unhurried: ContextVar[bool] = ContextVar('unhurried', default=False)
_LIMIT = re.compile(r"(SET LOCAL (?:lock|statement|idle_in_transaction_session)_timeout\s*=\s*)'[^']*'")
HOLD_AT_COMMIT = f"""
    CREATE FUNCTION spec_hold_at_commit() RETURNS trigger LANGUAGE plpgsql SET lock_timeout = 0 AS $$ BEGIN
        IF pg_try_advisory_xact_lock({TURN[0]}::int, {TURN[1]}::int) THEN
            PERFORM pg_advisory_xact_lock_shared({HOLD[0]}::int, {HOLD[1]}::int);
        END IF;
        RETURN NULL;
    END $$;
    CREATE CONSTRAINT TRIGGER spec_hold_at_commit AFTER INSERT OR UPDATE OR DELETE ON samples
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION spec_hold_at_commit()"""


async def unhurried(work: Do) -> Any:
    """`work()` with the limits its transactions set for themselves lifted to a ceiling."""
    token = _unhurried.set(True)
    try:
        return await work()
    finally:
        _unhurried.reset(token)


@pytest.fixture
def lists_database(registry_database, monkeypatch):
    """lists_database(scenario) runs `scenario(database)` on a database of its own schema (dataset 1 is empty), where a
    writer can be held at its commit and a run inside a step."""
    create_pool = asyncpg.create_pool
    execute = asyncpg.connection.Connection.execute

    def lifted(*args, server_settings, **options):
        settings = {**server_settings, 'statement_timeout': str(CEILING * 2000)}
        return create_pool(*args, server_settings=settings, **options)

    async def executed(connection, query, *args, **options):
        if _unhurried.get():
            query = _LIMIT.sub(rf"\g<1>'{CEILING * 2}s'", query)
        return await execute(connection, query, *args, **options)

    monkeypatch.setattr(asyncpg, 'create_pool', lifted)
    monkeypatch.setattr(asyncpg.connection.Connection, 'execute', executed)
    monkeypatch.setattr(job_queue, 'PUBLISH_TIMEOUT_SECONDS', CEILING)
    monkeypatch.setattr(job_queue, 'QUEUE_TRANSACTION_SECONDS', CEILING)
    monkeypatch.setattr(job_queue, 'ACQUIRE_TIMEOUT_SECONDS', CEILING)
    monkeypatch.setattr(job_queue, 'IDLE_TRANSACTION_TIMEOUT_MS', CEILING * 1000)

    def run(scenario):
        async def with_hold(database):
            await database.execute(HOLD_AT_COMMIT)
            await scenario(database)

        registry_database(with_hold, pool_size=12)

    return run


# --- Writing as the app writes ---


def box(label: str) -> dict[str, Any]:
    return {'label': label, 'bbox': [0, 0, 1, 1]}


def sample(path: str, **options: Any) -> dict[str, Any]:
    return {'filepath': path, **options}


async def upload(samples: list, on_duplicate: str = 'error', **options: Any) -> list[int]:
    answer = await datasets.add_samples(1, {'samples': samples, 'on_duplicate': on_duplicate, **options}, user=USER)
    assert isinstance(answer, dict), f'the upload was refused: {answer.body!r}'
    return answer['ids']


async def edit(sample_id: int, **changes: Any) -> None:
    await datasets.update_sample(1, sample_id, datasets.SampleUpdate(**changes), USER)


async def list_field(name: str = 'reviewed') -> None:
    await datasets.create_array_field(1, datasets.CreateArrayFieldRequest(field_name=name), USER)


async def set_type(name: str, kind: str) -> None:
    await datasets.set_field_type(1, name, datasets.SetFieldTypeRequest(field_type=kind), USER)


async def shown_as_a_list(name: str) -> None:
    """A number field shown as a list: its values, not its range, are what the page offers."""
    await datasets.set_field_display_type(1, name, datasets.SetDisplayTypeRequest(display_type='enum'), USER)


# --- A held writer, and other sessions that hold something ---


async def blocked_by(database: Any, *pids: int) -> Optional[int]:
    """A session that waits for a lock one of these sessions has, if any does."""
    return await database.fetchval(
        'SELECT pid FROM pg_stat_activity WHERE pg_blocking_pids(pid) && $1::int[] LIMIT 1',
        list(pids),
    )


async def until(look: Do, what: str) -> Any:
    """What `look()` answers once it is something: a state another session or task comes to by itself."""
    end = time.monotonic() + CEILING
    while not (found := await look()):
        assert time.monotonic() < end, f'{what} (a ceiling of {CEILING} s)'
        await asyncio.sleep(0.01)
    return found


class Held:
    """A writer, seen waiting at its commit for the test's lock."""

    def __init__(self, database: Any, write: Do):
        self.database, self.write = database, write
        self.holder: Any = None
        self.transaction: Any = None
        self.task: Optional[asyncio.Task] = None
        self.pid: Optional[int] = None  # the writer's session, once seen waiting

    async def start(self) -> None:
        self.holder = await self.database.pool.acquire()
        self.transaction = self.holder.transaction()
        await self.transaction.start()
        await self.holder.execute('SELECT pg_advisory_xact_lock($1::int, $2::int)', *HOLD)
        self.task = asyncio.create_task(unhurried(self.write))
        holder = self.holder.get_server_pid()

        async def waiting() -> Optional[int]:
            assert self.task is not None
            if self.task.done():
                self.task.result()
                pytest.fail('the writer ended without coming to the hold: it wrote no sample')
            return await blocked_by(self.database, holder)

        self.pid = await until(waiting, 'the writer was never seen waiting for the hold')

    async def release(self) -> Any:
        """Let the writer commit; what it answered."""
        assert self.task is not None
        if self.transaction is not None:
            transaction, self.transaction = self.transaction, None
            await transaction.rollback()
        return await asyncio.wait_for(asyncio.shield(self.task), CEILING)

    async def close(self) -> None:
        if self.transaction is not None:
            await self.transaction.rollback()
            self.transaction = None
        if self.task is not None:
            done, _ = await asyncio.wait({self.task}, timeout=CEILING)
            if not done:
                self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.holder is not None:
            await self.database.pool.release(self.holder)


@contextlib.asynccontextmanager
async def holding(database: Any, write: Do, *, start: bool = True):
    """The writer held at its commit; `start=False`: once its start() is called, from inside a run."""
    writer = Held(database, write)
    try:
        if start:
            await writer.start()
        yield writer
    finally:
        await writer.close()


@contextlib.asynccontextmanager
async def gate_busy(database: Any, dataset_id: int = 1):
    """The gate held shared by a session of the test's, as an open upload or a map's re-ranking holds it: whoever
    needs it alone does not get it, and a write that shares it goes on."""
    connection = await database.pool.acquire()
    transaction = connection.transaction()
    await transaction.start()
    try:
        await connection.execute('SELECT pg_advisory_xact_lock_shared($1::int, $2::int)', GATE, dataset_id)
        yield
    finally:
        await transaction.rollback()
        await database.pool.release(connection)


# --- Statistics runs ---


@dataclass
class Beside:
    """Something placed inside a run, once: `measured()` after the run measured `name` and before it publishes it,
    `written(connection)` after its statements on the field's kept row and before their commit, on its connection."""

    name: str
    measured: Optional[Do] = None
    written: Optional[Callable[[Any], Awaitable[Any]]] = None
    came: list = field(default_factory=list)

    def into(self, handler: Callable[[dict], Awaitable[Any]]) -> Callable[[dict], Awaitable[Any]]:
        async def step(job: dict) -> Any:
            result = await handler(job)
            names, index = (job['checkpoint'].get(key) for key in CHECKPOINT)
            here = names[index] if names is not None and index is not None and index < len(names) else None
            if here != self.name or result.publish is None or self.came:
                return result
            self.came.append(True)
            if self.measured is not None:
                await self.measured()
            if self.written is None:
                return result
            publish, written = result.publish, self.written

            async def published(connection: Any) -> None:
                await publish(connection)
                await written(connection)

            return replace(result, publish=published)

        return step


async def ask(database: Any, dataset_id: int = 1) -> dict:
    return await statistics.request_refresh(database.pool, dataset_id)


async def go(database: Any, job: dict, *beside: Beside, through: bool = False) -> str:
    """The run, by a runner's slot: 'ended', or, where it met a row a writer has and gave the job back for later,
    'gave way at <field>'. `through`: past every such wait, to its end."""
    handler = statistics.handler(database.pool)
    for placed in beside:
        handler = placed.into(handler)
    worker = await make_worker(
        database,
        {statistics.KIND: handler, field_kinds.KIND: field_kinds.handler(database.pool)},
        policies={
            statistics.KIND: replace(statistics.POLICY, max_unit_seconds=CEILING),
            field_kinds.KIND: field_kinds.POLICY,
        },
        step_budget_seconds=CEILING,
    )
    end = time.monotonic() + CEILING
    while True:
        await worker.run_once()
        row = await database.fetchrow('SELECT * FROM jobs WHERE id = $1', job['id'])
        if row['state'] not in ('queued', 'running'):
            assert row['state'] == 'succeeded', dict(row)
            for placed in beside:
                assert placed.came, f'the run never came to {placed.name}'
            return 'ended'
        if row['error'] is not None:
            if not through:
                names, index = (row['checkpoint'].get(key) for key in CHECKPOINT)
                return f'gave way at {names[index] if names and index < len(names) else "its end"}'
            await database.execute('UPDATE jobs SET available_at = clock_timestamp() WHERE id = $1', job['id'])
        assert time.monotonic() < end, f'the run did not end (a ceiling of {CEILING} s)'


async def run(database: Any, dataset_id: int = 1) -> None:
    """One run of the dataset, asked for now, to its end."""
    await go(database, await ask(database, dataset_id), through=True)


async def beside_a_run(database: Any, name: str, write: Do, dataset_id: int = 1) -> str:
    """One writer beside a run. The run measures the field; the writer comes and is held at its commit, seen waiting;
    the run goes on to publish the field: it ends, or it gives way, or it waits for the writer (as long as it takes:
    its limit on that is lifted, so that the order is certain). Then the writer commits, and the run goes on to its
    end. Says what the run did beside the writer."""
    job = await ask(database, dataset_id)
    async with holding(database, write, start=False) as writer:
        going = asyncio.create_task(
            unhurried(lambda: go(database, job, Beside(name, measured=writer.start))),
        )
        try:

            async def waits_or_is_through() -> Any:
                return going.done() or (writer.pid is not None and await blocked_by(database, writer.pid))

            await until(waits_or_is_through, 'the run neither waited for the writer nor came to an end')
            waited = not going.done()
            await writer.release()
            did = await asyncio.wait_for(asyncio.shield(going), CEILING)
        finally:
            await writer.close()
            going.cancel()
            await asyncio.gather(going, return_exceptions=True)
    if did != 'ended':
        await go(database, job, through=True)
    return f'{did}, having waited for the writer' if waited else did


# --- What the page does ---


class _Reader:
    """A client that stays until it has its answer (Request.receive)."""

    async def receive(self) -> dict:
        await asyncio.Event().wait()
        return {}


async def page(dataset_id: int = 1, **body: Any) -> dict[str, dict[str, Any]]:
    """The page's fields by name, as its request answers them: the whole sidebar, or `fields=[...]`."""
    reader: Any = _Reader()
    answer = await datasets.get_dataset_field_stats_post(dataset_id, datasets.FieldStatsRequest(**body), reader)
    return {entry['name']: entry for entry in json.loads(answer.body)}


@contextlib.contextmanager
def while_the_page_counts(name: str, do: Do):
    """`do()` once, after the page measured the field's values and before it keeps them."""
    fetch = asyncpg.connection.Connection.fetch
    came: list = []

    async def fetched(connection, query, *args, **options):
        rows = await fetch(connection, query, *args, **options)
        if not came and PAGE_COUNTS[name] in re.sub(r'\s+', ' ', query):
            came.append(True)
            await do()
        return rows

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(asyncpg.connection.Connection, 'fetch', fetched)
        yield
    assert came, f'the page never counted {name} by {PAGE_COUNTS[name]!r}'


# --- Reading the lists, and judging them ---

BOXES, HEATMAPS = '__detection_fields__', '__heatmap_fields__'
_OVERLAYS = {
    BOXES: ('detections', "jsonb_typeof(e.value) = 'array' AND e.value->0 ? 'bbox'"),
    HEATMAPS: ('heatmap', "e.value->>'type' = 'heatmap'"),
}


async def held_by_samples(database: Any, name: str, dataset_id: int = 1) -> set[str]:
    """Every value of the field that a committed sample holds, in the form the count lists it."""
    args: list[str] = []
    if name == 'media_type':
        query = 'SELECT DISTINCT media_type AS value FROM samples WHERE dataset_id = $1'
    elif name in ('tags', 'reviewed'):
        query = f'SELECT DISTINCT unnest({name}) AS value FROM samples WHERE dataset_id = $1'
    elif name in _OVERLAYS:
        query = (
            'SELECT DISTINCT e.key AS value FROM samples, jsonb_each(metadata) e '
            f'WHERE dataset_id = $1 AND {_OVERLAYS[name][1]}'
        )
    elif name.endswith('.label'):
        args = [name.removesuffix('.label')]
        query = (
            "SELECT DISTINCT jsonb_array_elements(metadata->$2::text)->>'label' AS value FROM samples "
            'WHERE dataset_id = $1 AND metadata ? $2'
        )
    else:
        args = [name]
        query = 'SELECT DISTINCT metadata->>$2::text AS value FROM samples WHERE dataset_id = $1 AND metadata ? $2'
    return {row['value'] for row in await database.fetch(query, dataset_id, *args)} - {None}


def judged(values: Optional[list], complete: bool, held: set[str]) -> str:
    """`right`, `not complete`, or what is wrong with a list that says it is complete."""
    listed = set(values or [])
    if not complete:
        return 'not complete'
    if lacks := held - listed:
        return f"{'SHORT' if listed else 'EMPTY'} (lists {sorted(listed)[:5]}, lacks {sorted(lacks)[:5]})"
    return f'TOO LONG (lists {sorted(listed - held)[:5]}, which no sample has)' if listed - held else 'right'


async def kept_row(database: Any, name: str, dataset_id: int = 1) -> Optional[dict]:
    """The field's kept row, with its identity (xmin); None where there is none."""
    row = await database.fetchrow(
        'SELECT unique_values, values_complete, xmin::text AS identity FROM dataset_field_stats '
        'WHERE dataset_id = $1 AND field_name = $2',
        dataset_id,
        name,
    )
    return None if row is None else dict(row)


async def kept_rows(database: Any, dataset_id: int = 1) -> dict[str, dict]:
    rows = await database.fetch(
        'SELECT field_name, unique_values, values_complete, xmin::text AS identity FROM dataset_field_stats '
        'WHERE dataset_id = $1',
        dataset_id,
    )
    return {row['field_name']: dict(row) for row in rows}


async def kept(database: Any, name: str, dataset_id: int = 1) -> str:
    """The kept row judged: `no row`, or its list."""
    row = await kept_row(database, name, dataset_id)
    if row is None:
        return 'no row'
    # An overlay record is believed whatever its values_complete says: only one with no list is "not looked for yet".
    complete = row['unique_values'] is not None if name in _OVERLAYS else row['values_complete']
    return judged(row['unique_values'], complete, await held_by_samples(database, name, dataset_id))


def on_the_page(entries: dict[str, dict], name: str, held: set[str]) -> str:
    if name in _OVERLAYS:
        kind, shown = _OVERLAYS[name][0], {field: entries.get(field, {}).get('type') for field in sorted(held)}
        wrong = {field: found for field, found in shown.items() if found != kind}
        return f'EMPTY (shows {wrong} for {kind})' if wrong else 'right'
    entry = entries.get(name)
    if entry is None:
        return f'EMPTY (not listed at all, lacks {sorted(held)[:5]})' if held else 'right'
    if entry.get('type') == 'number':
        return 'a range'  # it lists no values
    return judged(entry.get('values'), bool(entry.get('values_complete')), held)


@dataclass
class Reading:
    name: str
    when: str
    kept: str
    page: str
    own: str

    def __str__(self) -> str:
        return f'{self.name}, {self.when}: kept row {self.kept}; page {self.page}; its own request {self.own}'


async def read(database: Any, names: Any, when: str, dataset_id: int = 1) -> list[Reading]:
    """The lists judged: in the kept rows first (the page may fill them), on the page, and by each field's own
    request."""
    rows = {name: await kept(database, name, dataset_id) for name in names}
    entries = await page(dataset_id)
    readings = []
    for name in names:
        held = await held_by_samples(database, name, dataset_id)
        asked = sorted(held) if name in _OVERLAYS else [name]
        own = await page(dataset_id, fields=asked) if asked else {}
        readings.append(
            Reading(name, when, rows[name], on_the_page(entries, name, held), on_the_page(own, name, held)),
        )
    return readings


def never_short(readings: list[Reading], beside: str = '') -> None:
    """No list says it is complete and lacks a value."""
    wrong = [str(one) for one in readings if re.search('EMPTY|SHORT', f'{one.kept} {one.page} {one.own}')]
    said = f' (the run beside the writer: {beside})' if beside else ''
    assert not wrong, f'a list says it is complete and is not{said}:\n' + '\n'.join(wrong)


def all_right(readings: list[Reading]) -> None:
    """Every list is complete and holds exactly what the samples hold, everywhere."""
    wrong = [str(one) for one in readings if {one.kept, one.page, one.own} - {'right', 'a range'}]
    assert not wrong, 'not right and complete:\n' + '\n'.join(wrong)


# --- A dataset that is not new ---

COUNTED = ('media_type', 'tags', 'reviewed', 'color', 'code', 'grade', 'boxes.label')


def base() -> list[dict[str, Any]]:
    """Two images whose lists hold one value each. `grade` is a number; `crates` is a second list of boxes."""
    metadata = {'color': 'red', 'code': '7', 'grade': 5, 'boxes': [box('car')], 'crates': [box('car')]}
    return [
        sample(f'base-{index}.jpg', tags=['day'], array_fields={'reviewed': ['seen']}, metadata=metadata)
        for index in range(2)
    ]


async def counted(database: Any) -> list[int]:
    """`base()`, every list counted, complete and right, its samples' ids."""
    await list_field()
    ids = await upload(base())
    await shown_as_a_list('grade')
    await run(database)
    all_right(await read(database, COUNTED, 'before anything (a precondition)'))
    return ids


async def list_taken_away(database: Any, name: str, ids: list[int]) -> None:
    """The field's kept list taken away as the app takes it away in ordinary use, the field staying. Whether its row
    goes too is the contract's rule B1, and is not looked at here."""
    if name in ('media_type', 'reviewed'):
        await upload(base()[:1], on_duplicate='update')
    elif name == 'tags':
        await edit(ids[0], tags=['day'])
    elif name == 'code':
        await set_type('code', 'number')
        await set_type('code', 'string')
    elif name == 'grade':
        await set_type('grade', 'string')
        await set_type('grade', 'number')
        await shown_as_a_list('grade')
    else:
        assert name == 'boxes.label', name
        onto = datasets.FieldRenameRequest(new_name='boxes', overwrite=True)
        await datasets.clone_field(1, 'crates', onto, USER)
    row = await kept_row(database, name)
    assert row is None or (row['unique_values'] is None and not row['values_complete']), f'{name} still has a list'


async def row_without_a_list(database: Any, name: str, dataset_id: int = 1) -> dict:
    """The kept row a page leaves whose reader went away between its count and its keeping it: it has no list yet. The
    page tries the gate for a moment only before it makes the row, and another of its counts may have it then: it is
    opened again until the row is there."""

    class Left(Exception):
        pass

    async def leaves() -> None:
        raise Left

    async def left_behind() -> Optional[dict]:
        with contextlib.suppress(Left), while_the_page_counts(name, leaves):
            await page(dataset_id)
        return await kept_row(database, name, dataset_id)

    row = await until(left_behind, f'no page ever made the row of {name}, the gate being free')
    assert row['unique_values'] is None and not row['values_complete'], (name, row)
    return row


async def with_a_version(database: Any) -> tuple[list[int], int]:
    """A counted dataset whose only video, the one sample with these values, was deleted since a version was made: the
    first samples' ids, and the version's."""
    ids = await counted(database)
    metadata = {'color': 'blue', 'code': 'new', 'grade': 6, 'boxes': [box('truck')]}
    video = await upload(
        [sample('gone.mp4', tags=['night'], array_fields={'reviewed': ['checked']}, metadata=metadata)],
    )
    version = await versions.create_version(1, versions.CreateVersionRequest(name='with the video'))
    await datasets.delete_sample(1, video[0], USER)
    await run(database)
    return ids, version['id']


# --- Counting statements ---

_sending: ContextVar[Optional[list]] = ContextVar('sending', default=None)


@contextlib.contextmanager
def counting(sent: list):
    """Every statement this task sends, and those it starts, goes into `sent`: its text, spaces as one. What a pool
    sends when it takes a connection back is left out."""
    token = _sending.set(sent)
    try:
        yield sent
    finally:
        _sending.reset(token)


@contextlib.contextmanager
def statements_seen():
    """Makes `counting` see: around it, for as long as it is needed."""

    def seen(real):
        async def method(connection, query, *args, **options):
            sent = _sending.get()
            if sent is not None and 'pg_advisory_unlock_all' not in str(query):
                sent.append(re.sub(r'\s+', ' ', str(query)).strip())
            return await real(connection, query, *args, **options)

        return method

    with pytest.MonkeyPatch.context() as patch:
        for name in ('fetch', 'fetchrow', 'fetchval', 'execute', 'executemany'):
            patch.setattr(asyncpg.connection.Connection, name, seen(getattr(asyncpg.connection.Connection, name)))
        yield


async def statements_of_a_run(database: Any, job: dict) -> list[str]:
    """What the run's own steps send, and their publications (not the queue's claim, nor the slot's telemetry)."""
    sent: list[str] = []
    real_handler, real_publish = statistics.handler, job_queue.publish_step

    def handler(pool: Any) -> Any:
        measure = real_handler(pool)

        async def step(job: dict) -> Any:
            with counting(sent):
                return await measure(job)

        return step

    async def publish_step(*args: Any, **options: Any) -> Any:
        with counting(sent):
            return await real_publish(*args, **options)

    with statements_seen(), pytest.MonkeyPatch.context() as patch:
        patch.setattr(statistics, 'handler', handler)
        patch.setattr(job_queue, 'publish_step', publish_step)
        # Its limits lifted: a run that gives the job back because the machine is slow sends its last step twice.
        assert await unhurried(lambda: go(database, job)) == 'ended'
    return sent


# --- A mirror: a primary and its follower in one database, as test_follower_sync has them ---

_CONTENT = """SELECT md5(string_agg(row_to_json(s)::text, ',' ORDER BY s.filepath)) FROM (
    SELECT filepath, media_type, tags, metadata {columns} FROM samples WHERE dataset_id = $1) s"""


@dataclass
class Mirror:
    """Dataset 1's copy here, and the sync that keeps it."""

    database: Any
    link: int
    id: int = 0
    columns: str = ''  # the list fields the primary has in columns of their own

    async def sync(self) -> None:
        """The follower's own job, until the mirror holds what the primary holds."""

        async def brought() -> bool:
            await test_follower_sync.sync(self.database, self.link)
            mirror = await test_follower_sync.mirror_of(self.database)
            assert mirror['last_error'] is None, f"the sync failed: {mirror['last_error']}"
            self.id = mirror['dataset_id']
            query = _CONTENT.format(columns=self.columns)
            primary, copy = [await self.database.fetchval(query, dataset_id) for dataset_id in (1, self.id)]
            return primary == copy

        await until(brought, 'the sync never brought what the primary holds')


async def mirrored(monkeypatch: Any, database: Any) -> Mirror:
    """A mirror of dataset 1 as it is now, its first copy made; nothing counted there."""
    _, link = await test_follower_sync.setup(monkeypatch, database)
    follower = await database.fetchval('SELECT id FROM followers')
    await followers.follow_dataset(follower, 1, followers.FollowOptions(), user=USER)
    lists = await database.fetch(
        "SELECT field_name FROM dataset_fields WHERE dataset_id = 1 AND origin = 'native_array' ORDER BY field_name",
    )
    mirror = Mirror(database, link, columns=''.join(f', {row["field_name"]}' for row in lists))
    await mirror.sync()
    return mirror
