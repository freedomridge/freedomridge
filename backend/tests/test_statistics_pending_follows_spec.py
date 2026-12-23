"""An open page follows the statistics run that counted a field it shows as "Statistics pending" (piece g32, rules 2,
3 and 5; rules 6 to 8 are in test_statistics_pending_follows_spec_truthful.py).

Written from the contract (DRAFT 3), not from the code, and tested where a reader meets it: the HTTP API, signed in
with real API tokens, on the test database. The rules held here:

2. The jobs poll's answer (GET /api/datasets/{id}/jobs/active) carries `stats_marker`, and every 200 answer of the
   sidebar's fields request (POST /api/datasets/{id}/field-stats: the whole sidebar, a facet, streamed or not) carries
   the header X-Stats-Marker: an opaque text, equal at two moments exactly when no statistics run of the dataset
   finished between them; null, and no header, while none ever finished. One formatter: the poll's and the header's
   are the same text.
3. The marker a fields answer carries is read before the answer's field statistics: a run that finishes while an
   answer is being made leaves the older marker on it (one more asking, never a missed run).
5. The poll makes no new statement and reads nothing per field (counted here; its time is the builder's measurement).
   (D3) Before the dataset's first-ever finished run a pending field's answer has no header and the poll's marker is
   null; after it both are text.

Each change is made through the app's own routes, and each statistics run is the real handler run to its end by a
worker (statistics_helpers). Nothing is timed: a run is held, or a write placed, at a named point (the internals
header below), and the order of calls does the rest.

G32_SPEC_ROUNDS=N runs every test N times in a row (the repeat check of the forced cases); it is 1 by default.

Where the contract leaves a reading open, these tests read it this way: "every 200 answer" is the four answers of the
digest's tests (the sidebar, the sidebar filtered with lightning off, one section's facet, the opened sections' facets
filtered and streamed); a run "of the dataset" is a statistics job whose dataset it is, whether it counted anything
or not; a failed run is one whose measurement raises an error that is no infrastructure fault (the job fails at once).
"""

import importlib
import json
import os
import sys
import time
from typing import Any, Awaitable, Callable, Optional

import httpx
import pytest

from backend import database as database_module
from backend import main, statistics
from backend.tests import test_field_registry_postgres
from backend.tests.test_access_rule_spec import ADMIN, ROLES, World

registry_database = test_field_registry_postgres.registry_database
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')

# --- Internals these tests lean on that the contract does not name. A build that moves one fails with its name. ---
# How a statistics run is made: asked for with request_refresh (its barrier taken then) and run to its end by a worker
# with the real handler (statistics.KIND, statistics.handler, statistics.POLICY; test_job_runner.make_worker), as
# statistics_helpers.run_refresh does.
RUN_REQUEST = 'backend.statistics.request_refresh'
RUN_ONE = 'backend.tests.statistics_helpers.run_refresh'
MAKE_WORKER = 'backend.tests.test_job_runner.make_worker'
# Where a run is held while it measures (modelled on statistics_helpers.refresh_during's phases): its measurement of
# one block of the dataset, `before_measurement` (the run has its barrier, the block is not measured yet) or
# `after_measurement` (the block is measured, nothing published yet). A block holds the samples whose id // BLOCK_SIZE
# is its number.
HOLD_MEASURING = 'backend.statistics_measure.measure_part'
BLOCK_SIZE = 'backend.statistics_measure.BLOCK_SIZE'
# Rule 3's seam: the fields route's read of the field statistics (field_registry.field_stats, which
# routers.datasets._get_dataset_field_stats_impl calls under the name `field_stats`, every 200 branch).
STATISTICS_READ = 'backend.field_registry.field_stats'
# Rule 5's counter: the suite's statement recorder (every statement text a connection is handed while it records);
# the pool's own reset of a connection it takes back is left out (it is no statement of the route).
STATEMENT_RECORDER = 'backend.tests.test_backend_four_spec.statements'
POOL_RESET = 'SELECT pg_advisory_unlock_all();'
# A mirror, as the digest's tests make one: a mirrors row, and the fields it had marked the primary's.
MIRROR_SQL = 'INSERT INTO mirrors (dataset_id, origin_dataset_id, feed_cursor) VALUES ($1, 9, 0)'
PRIMARY_SQL = "UPDATE dataset_fields SET owner = 'primary' WHERE dataset_id = $1"


def internal(path: str) -> Any:
    """The object at a dotted path of the internals header, or the test fails naming it."""
    module, _, name = path.rpartition('.')
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError) as error:
        pytest.fail(f'internals header: {path} is gone ({error}); these tests lean on it (see the header)')


ROUNDS = int(os.getenv('G32_SPEC_ROUNDS', '1'))


def pytest_generate_tests(metafunc: Any) -> None:
    """G32_SPEC_ROUNDS=N: every test N times, one after another."""
    if ROUNDS > 1:
        metafunc.fixturenames.append('spec_round')
        metafunc.parametrize('spec_round', range(1, ROUNDS + 1), indirect=True)


@pytest.fixture
def spec_round(request: Any) -> int:
    return request.param


D = 10  # the dataset
OTHER = 11  # another dataset
SCORE_FILTER = {'logic': 'AND', 'filters': [{'field': 'score', 'operator': '>=', 'value': 0}]}
# Rule 2's "every 200 answer": the sidebar, the sidebar filtered with lightning off, a facet, facets streamed.
READS: dict[str, dict[str, Any]] = {
    'the whole sidebar': {},
    'the whole sidebar, filtered, lightning off': {'filters': SCORE_FILTER, 'lightning_mode': False},
    "one section's facet": {'fields': ['note']},
    "the opened sections' facets, filtered and streamed": {
        'filters': SCORE_FILTER,
        'lightning_mode': True,
        'fields': ['note', 'score'],
        'stream': True,
    },
}


@pytest.fixture
def spec_world(registry_database, monkeypatch):
    """spec_world(scenario) runs `scenario(World)`: the whole app on the test's schema, a user of each role signed in
    with an API token (test_access_rule_spec.world), on a pool of 10 (a run made inside a request needs its own)."""

    def run(scenario: Callable[[World], Awaitable[None]]) -> None:
        async def with_app(database: Any) -> None:
            monkeypatch.setattr(database_module.db, 'pool', database.pool)
            await database.execute('UPDATE datasets SET is_global = FALSE WHERE id IN (1, 2)')
            await database.execute("SELECT setval(pg_get_serial_sequence('datasets', 'id'), 1000)")
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
                w = World(database, client)
                for user_id, role in ROLES.items():
                    await w.user(user_id, role)
                await scenario(w)

        registry_database(with_app, pool_size=10)

    return run


# --- Reading what a page reads ---


async def poll(w: World, dataset_id: int = D) -> dict[str, Any]:
    """The jobs poll's answer, as a page gets it."""
    response = await w.call(ADMIN, 'GET', f'/api/datasets/{dataset_id}/jobs/active')
    assert response.status_code == 200, response.text
    body = response.json()
    assert isinstance(body, dict), body
    return body


def marker_of(body: dict[str, Any], where: str = 'the active-jobs answer') -> Optional[str]:
    """Rule 2's `stats_marker` of a poll's answer: present, and text or null."""
    assert 'stats_marker' in body, f'rule 2: {where} carries no stats_marker: {sorted(body)}'
    value = body['stats_marker']
    assert value is None or (isinstance(value, str) and value != ''), f'rule 2: stats_marker is no text: {value!r}'
    return value


async def marker(w: World, dataset_id: int = D) -> Optional[str]:
    return marker_of(await poll(w, dataset_id))


async def fields_answer(w: World, body: Optional[dict[str, Any]] = None, dataset_id: int = D) -> httpx.Response:
    """The sidebar's fields request (or a facet request), read to its end."""
    sent = {} if body is None else body
    response = await w.call(ADMIN, 'POST', f'/api/datasets/{dataset_id}/field-stats', json=sent)
    assert response.status_code == 200, (sent, response.text)
    return response


def header(response: httpx.Response) -> Optional[str]:
    return response.headers.get('x-stats-marker')


def entries(response: httpx.Response) -> dict[str, dict[str, Any]]:
    """The fields of a fields answer by name (a streamed facet answer is one JSON line per field)."""
    if 'ndjson' in response.headers.get('content-type', ''):
        lines = [json.loads(line) for line in response.text.splitlines() if line.strip()]
        return {line['name']: line for line in lines if 'name' in line}
    return {entry['name']: entry for entry in response.json()}


async def sidebar(w: World, dataset_id: int = D) -> dict[str, dict[str, Any]]:
    """The sidebar's own fields answer (no filter, lightning), by field."""
    return entries(await fields_answer(w, {}, dataset_id))


def shown(entry: Optional[dict[str, Any]]) -> str:
    """What the sidebar shows of a field: absent; pending ("Statistics pending"); no range ("No compatible range
    available", for a number or a datetime); or its range."""
    if entry is None:
        return 'absent'
    if entry.get('stats_pending'):
        return 'pending'
    if entry.get('min') is None or entry.get('max') is None:
        return 'no range'
    return f"{whole(entry['min'])}..{whole(entry['max'])}"


def whole(value: Any) -> Any:
    """A number as the range reads it: 4.0 as 4, 3.5 as 3.5; anything else as it is."""
    return int(value) if isinstance(value, float) and value.is_integer() else value


async def field_shown(w: World, name: str, dataset_id: int = D) -> str:
    return shown((await sidebar(w, dataset_id)).get(name))


async def digest(w: World, dataset_id: int = D) -> str:
    """The fields digest of the poll (g26's; on main)."""
    return (await poll(w, dataset_id))['fields_digest']


# --- Writing as the app's routes write ---


def base(index: int, **changes: Any) -> dict[str, Any]:
    """A sample of the planted dataset: a number, a text, a text of a number, a text of a datetime."""
    return {
        'filepath': f'g32-{index}.jpg',
        'metadata': {
            'score': 1 + index,
            'note': ('alpha', 'beta', 'gamma')[index % 3],
            'code': str(4 + 8 * index),
            **changes,
        },
    }


async def write(w: World, samples: list[dict[str, Any]], dataset_id: int = D, **options: Any) -> list[int]:
    body = {'samples': samples, **options}
    response = await w.call(ADMIN, 'POST', f'/api/datasets/{dataset_id}/samples', json=body)
    assert response.status_code == 200, response.text
    return response.json()['ids']


async def patch_sample(w: World, sample_id: int, metadata: dict[str, Any], dataset_id: int = D) -> None:
    path = f'/api/datasets/{dataset_id}/samples/{sample_id}'
    response = await w.call(ADMIN, 'PATCH', path, json={'metadata': metadata})
    assert response.status_code == 200, response.text


async def bulk_set(w: World, sample_ids: list[int], metadata: dict[str, Any], dataset_id: int = D) -> None:
    body = {'sample_ids': sample_ids, 'metadata': metadata}
    response = await w.call(ADMIN, 'POST', f'/api/datasets/{dataset_id}/samples/bulk-set', json=body)
    assert response.status_code == 200, response.text


async def route(w: World, method: str, path: str, body: Optional[dict[str, Any]] = None) -> None:
    response = await w.call(ADMIN, method, f'/api/datasets/{D}/{path}', json=body)
    assert response.status_code == 200, response.text


# --- Statistics runs ---


async def run(w: World, dataset_id: int = D, *, force: bool = False) -> None:
    """One statistics run of the dataset, asked for now and run to its end; it must succeed."""
    await internal(RUN_ONE)(w.database, dataset_id, force=force)


async def run_to_end(w: World, job_id: Any) -> str:
    """The statistics job run to its end by a worker with the real handler; its final state."""
    worker = await internal(MAKE_WORKER)(
        w.database,
        {statistics.KIND: statistics.handler(w.database.pool)},
        policies={statistics.KIND: statistics.POLICY},
    )
    deadline = time.monotonic() + 120
    while (state := await w.database.fetchval('SELECT state FROM jobs WHERE id = $1', job_id)) in ('queued', 'running'):
        assert time.monotonic() < deadline, 'the statistics run did not end within 120 s (a ceiling)'
        await worker.run_once()
    return state


def block_of(sample_id: int) -> int:
    """The statistics block that holds a sample."""
    return sample_id // internal(BLOCK_SIZE)


async def run_holding(
    w: World,
    monkeypatch: pytest.MonkeyPatch,
    during: Callable[[], Awaitable[Any]],
    *,
    force: bool = False,
    dataset_id: int = D,
    phase: str = 'after_measurement',
    block: Optional[int] = None,
) -> None:
    """A statistics run of the dataset asked for now (its barrier taken), held at its first measurement of `block` (any
    block when None) while `during` runs, `after_measurement` (a write placed there lands inside the run, after the
    block was measured) or `before_measurement` (after the barrier, before the block is measured); then run on to its
    end; it must succeed. Checks the forcing: the hold was reached at that block while the job was running."""
    job = await internal(RUN_REQUEST)(w.database.pool, dataset_id, force=force)
    module_name, _, name = HOLD_MEASURING.rpartition('.')
    module = importlib.import_module(module_name)
    original = internal(HOLD_MEASURING)
    held: dict[str, Any] = {'reached': False, 'state': None, 'blocks': []}
    assert phase in ('after_measurement', 'before_measurement'), phase

    async def measuring(pool: Any, target: int, *args: Any, **kwargs: Any) -> Any:
        measured_block = args[0] if args else kwargs.get('block_id')
        holding = target == dataset_id and not held['reached'] and (block is None or measured_block == block)
        if target == dataset_id:
            held['blocks'].append(measured_block)
        if holding and phase == 'before_measurement':
            held['reached'] = True
            held['state'] = await w.database.fetchval('SELECT state FROM jobs WHERE id = $1', job['id'])
            await during()
        measured = await original(pool, target, *args, **kwargs)
        if holding and phase == 'after_measurement':
            held['reached'] = True
            held['state'] = await w.database.fetchval('SELECT state FROM jobs WHERE id = $1', job['id'])
            await during()
        return measured

    with monkeypatch.context() as patched:
        patched.setattr(module, name, measuring)
        state = await run_to_end(w, job['id'])
    assert held['reached'], f"precondition: the run never measured block {block} (it measured {held['blocks']})"
    assert held['state'] == 'running', f"precondition: the hold was reached with the job {held['state']}"
    assert state == 'succeeded', f'precondition: the held run ended {state}'


async def plant(w: World, count: int = 3, *, mirror: bool = False) -> list[int]:
    """The dataset (private; the admins have it) with `count` samples, counted by one run. `mirror`: then made a mirror
    of a dataset on another server, with a field of its own (`@local.seed`) counted too."""
    await w.dataset(D)
    ids = await write(w, [base(index) for index in range(count)], field_types={'code': 'string'})
    if mirror:
        await w.database.execute(MIRROR_SQL, D)
        await w.database.execute(PRIMARY_SQL, D)
        await patch_sample(w, ids[0], {'@local.seed': 1})
    await run(w)
    return ids


# --- Rule 2: the marker ---


def test_rule2_no_marker_on_the_poll_and_no_header_on_any_fields_answer_while_no_run_ever_finished(spec_world):
    async def scenario(w: World) -> None:
        await w.dataset(D)
        await write(w, [base(index) for index in range(3)], field_types={'code': 'string'})
        body = await poll(w)
        assert marker_of(body) is None, f"rule 2: stats_marker {body['stats_marker']!r} while no run ever finished"
        for read, sent in READS.items():
            response = await fields_answer(w, sent)
            assert header(response) is None, f'rule 2: {read}: X-Stats-Marker {header(response)!r} with no run finished'
        assert await marker(w) is None, 'rule 2: the fields answers moved the marker'

    spec_world(scenario)


def test_rule2_the_poll_and_every_fields_answer_carry_one_marker(spec_world):
    async def scenario(w: World) -> None:
        await plant(w)
        polled = await marker(w)
        assert isinstance(polled, str), f'rule 2: a run finished and stats_marker is {polled!r}'
        for read, sent in READS.items():
            response = await fields_answer(w, sent)
            assert header(response) is not None, f'rule 2: {read}: no X-Stats-Marker: {sorted(response.headers)}'
            assert header(response) == polled, f'rule 2: {read}: X-Stats-Marker {header(response)!r}, polled {polled!r}'
        assert await marker(w) == polled, 'rule 2: the marker moved while no run finished'

    spec_world(scenario)


def test_rule2_writes_no_run_has_counted_and_another_datasets_run_leave_the_marker(spec_world):
    async def scenario(w: World) -> None:
        ids = await plant(w)
        before = await marker(w)
        assert isinstance(before, str), f'rule 2: a run finished and stats_marker is {before!r}'

        async def other_dataset_run() -> None:
            await w.dataset(OTHER)
            await write(w, [base(index) for index in range(2)], dataset_id=OTHER)
            await run(w, OTHER)

        changes: list[tuple[str, Callable[[], Awaitable[Any]]]] = [
            ('an append of samples with the same fields', lambda: write(w, [base(5), base(6)])),
            ('an append bringing a new field', lambda: write(w, [base(7, extra=3)])),
            ('a PATCH of a new field', lambda: patch_sample(w, ids[0], {'fresh': 3.5})),
            ('a bulk set', lambda: bulk_set(w, ids[:2], {'bulk': 2})),
            ('an update-mode write', lambda: write(w, [base(1, score=40)], on_duplicate='update')),
            ('a type change', lambda: route(w, 'PATCH', 'fields/code/type', {'field_type': 'number'})),
            ("another dataset's run", other_dataset_run),
        ]
        for what, change in changes:
            await change()
            assert await marker(w) == before, f'rule 2: {what} moved the marker, and no run of the dataset finished'
            response = await fields_answer(w, {})
            assert header(response) == before, f'rule 2: after {what}, X-Stats-Marker {header(response)!r}'

    spec_world(scenario)


def test_rule2_each_finished_run_of_the_dataset_moves_the_marker(spec_world):
    async def scenario(w: World) -> None:
        ids = await plant(w)
        seen = [await marker(w)]
        steps: list[tuple[str, Callable[[], Awaitable[Any]]]] = [
            ('a run after a write', lambda: patch_sample(w, ids[0], {'score': 30})),
            ('a run with nothing to count', _nothing),
        ]
        for what, before_run in steps:
            await before_run()
            await run(w)
            seen.append(await marker(w))
            assert seen[-1] not in seen[:-1], f'rule 2: {what}: the marker {seen[-1]!r} was seen before: {seen}'
            response = await fields_answer(w, {})
            assert header(response) == seen[-1], f'rule 2: {what}: X-Stats-Marker {header(response)!r}, {seen}'
        await run(w, force=True)
        seen.append(await marker(w))
        assert seen[-1] not in seen[:-1], f'rule 2: a full run: the marker {seen[-1]!r} was seen before: {seen}'

    spec_world(scenario)


async def _nothing() -> None:
    return None


def test_rule2_a_failed_run_leaves_the_marker(spec_world, monkeypatch):
    async def scenario(w: World) -> None:
        ids = await plant(w)
        before = await marker(w)
        await patch_sample(w, ids[0], {'fresh': 3.5})  # work for the run
        module_name, _, name = HOLD_MEASURING.rpartition('.')
        module = importlib.import_module(module_name)
        original = internal(HOLD_MEASURING)
        failed = {'raised': False}

        async def failing(pool: Any, target: int, *args: Any, **kwargs: Any) -> Any:
            if target == D:
                failed['raised'] = True
                raise ValueError('g32 spec: this measurement fails')
            return await original(pool, target, *args, **kwargs)

        job = await internal(RUN_REQUEST)(w.database.pool, D)
        with monkeypatch.context() as patched:
            patched.setattr(module, name, failing)
            state = await run_to_end(w, job['id'])
        assert failed['raised'] and state == 'failed', f'precondition: the run did not fail ({state})'
        assert await marker(w) == before, 'rule 2: a failed run moved the marker'
        assert header(await fields_answer(w, {})) == before, 'rule 2: a failed run moved the X-Stats-Marker'
        await run(w)
        assert await marker(w) != before, 'rule 2: the run after the failed one did not move the marker'

    spec_world(scenario)


# --- The first round's continuous ingest into a fixed set of fields (rule 2 here; rule 8's pin in the other file) ---

FIXED = ('score', 'taken', 'empty')  # a number, a datetime, a field of nulls only (unknown); note and pests beside them
Mark = Callable[[str, str], Awaitable[None]]


def ingest_sample(prefix: str, index: int, version: int) -> dict[str, Any]:
    step = index + version
    return {
        'filepath': f'g32-ingest-{prefix}-{index}.jpg',
        'metadata': {
            'score': index + 10 * version,
            'taken': f'2026-0{1 + step % 9}-01T00:00:00Z',
            'empty': None,
            'note': ('alpha', 'beta', 'gamma')[step % 3],
        },
        'array_fields': {'pests': [('aphid', 'mite')[step % 2]]},
    }


async def continuous_ingest(w: World, monkeypatch: pytest.MonkeyPatch, mark: Mark) -> None:
    """The first round's sequence: three samples with score, taken, empty, note and a native list (pests); four rounds
    of an append of new samples, an update-mode write of the same samples and one of new samples, each followed by a
    run; then twice a write and a run inside which another write lands (append, then update mode), and a run after them.
    `mark(step, kind)` after each step, kind 'write' (no run finished since the mark before) or 'run' (one run finished
    since)."""
    await w.dataset(D)
    await route(w, 'POST', 'array-fields', {'field_name': 'pests'})
    await write(w, [ingest_sample('first', index, 0) for index in range(3)])
    await mark('planted', 'write')
    await run(w)
    await mark('planted, counted', 'run')
    for round_ in range(1, 5):
        writes = [
            ('an append', [ingest_sample(f'append{round_}', i, round_) for i in range(2)], 'error'),
            ('update mode, the same samples', [ingest_sample('first', i, round_) for i in range(3)], 'update'),
            ('update mode, new samples', [ingest_sample(f'update{round_}', i, round_) for i in range(2)], 'update'),
        ]
        for what, samples, mode in writes:
            await write(w, samples, on_duplicate=mode)
            await mark(f'round {round_}: {what}', 'write')
            await run(w)
            await mark(f'round {round_}: {what}, counted', 'run')
    # A write, then a run (with that write to measure) inside which a second write of the same mode lands.
    inside = [
        ('an append', [ingest_sample('before', 0, 7)], [ingest_sample('inside', 0, 8)], 'error'),
        ('an update-mode write', [ingest_sample('first', 1, 7)], [ingest_sample('first', 0, 8)], 'update'),
    ]
    for what, first, second, mode in inside:
        await write(w, first, on_duplicate=mode)
        await mark(what, 'write')

        async def landing(samples: list[dict[str, Any]] = second, mode: str = mode) -> None:
            await write(w, samples, on_duplicate=mode)

        await run_holding(w, monkeypatch, landing)
        await mark(f'{what} landing inside the run after it, the run ended', 'run')
    await run(w)
    await mark('the run after them', 'run')


def test_rule2_under_continuous_ingest_the_marker_moves_at_each_run_and_at_no_write(spec_world, monkeypatch):
    async def scenario(w: World) -> None:
        seen: list[tuple[str, str, Optional[str]]] = []

        async def mark(step: str, kind: str) -> None:
            seen.append((step, kind, await marker(w)))

        await continuous_ingest(w, monkeypatch, mark)
        assert seen[0][2] is None, f'rule 2: stats_marker {seen[0][2]!r} before any run'
        for (_, _, earlier), (step, kind, now) in zip(seen, seen[1:]):
            if kind == 'run':
                assert now != earlier, f'rule 2: {step}: a run finished and the marker stayed {now!r}'
            else:
                assert now == earlier, f'rule 2: {step}: no run finished and the marker moved'
        runs = [now for _, kind, now in seen if kind == 'run']
        assert len(set(runs)) == len(runs), f'rule 2: a marker came back after another run: {runs}'

    spec_world(scenario)


# --- Rule 3: the marker is read before the answer's field statistics ---


class RunAtTheStatisticsRead:
    """At the fields route's first read of the field statistics for dataset D (STATISTICS_READ, wherever a module holds
    it), a whole statistics run of D is made to finish, then the read goes on. `finished`: the job's state."""

    def __init__(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.finished: Optional[str] = None
        self.started = False
        original = internal(STATISTICS_READ)

        async def reading(connection: Any, dataset_id: int, *args: Any, **kwargs: Any) -> Any:
            if dataset_id == D and not self.started:
                self.started = True
                job = await internal(RUN_REQUEST)(w.database.pool, D)
                self.finished = await run_to_end(w, job['id'])
            return await original(connection, dataset_id, *args, **kwargs)

        found = 0
        for module in list(sys.modules.values()):
            if getattr(module, '__dict__', {}).get('field_stats') is original:
                monkeypatch.setattr(module, 'field_stats', reading)
                found += 1
        assert found, f'internals header: nothing holds {STATISTICS_READ}'


@pytest.mark.parametrize('read', list(READS))
def test_rule3_a_run_finishing_between_the_markers_read_and_the_statistics_read_leaves_the_older_marker(
    spec_world,
    monkeypatch,
    read,
):
    """The answer's X-Stats-Marker is the one polled before it, not the one of the run that finished while it was
    made, and so it differs from the poll after it: the page asks once more."""

    async def scenario(w: World) -> None:
        ids = await plant(w)
        await patch_sample(w, ids[0], {'fresh': 3.5})  # the run at the seam counts it
        before = (await poll(w)).get('stats_marker')
        seam = RunAtTheStatisticsRead(w, monkeypatch)
        response = await fields_answer(w, READS[read])
        assert seam.finished == 'succeeded', f'precondition: no run finished at the statistics read ({seam.finished})'
        assert (await field_shown(w, 'fresh')) == '3.5..3.5', 'precondition: the run at the seam did not count fresh'
        after = await marker(w)
        assert isinstance(before, str) and after != before, f'rule 2: a run finished, the marker {before!r} → {after!r}'
        assert header(response) is not None, f'rule 2: {read}: no X-Stats-Marker: {sorted(response.headers)}'
        assert header(response) == before, (
            f'rule 3: {read}: the answer carries {header(response)!r}, the marker of the run that finished while it '
            f'was made, not {before!r}, read before its statistics'
        )

    spec_world(scenario)


# --- Rule 5 (D3): a field pending before the dataset's first-ever finished run ---


def test_rule5_a_field_pending_before_the_first_ever_run_has_no_header_and_a_null_marker_then_text(spec_world):
    """A first ingest in update mode leaves its new fields pending before any run finished: the fields answer has no
    X-Stats-Marker and the poll's stats_marker is null; after the first run both are the same text, and it counted
    them (a page that reads a missing header as "no run had finished" follows it)."""

    async def scenario(w: World) -> None:
        await w.dataset(D)
        await write(w, [base(index, fresh=3.5 + index) for index in range(2)], on_duplicate='update')
        response = await fields_answer(w, {})
        assert shown(entries(response).get('fresh')) == 'pending', 'precondition: the first ingest left fresh counted'
        assert marker_of(await poll(w)) is None, 'rule 5: a run finished before the first one'
        assert header(response) is None, f'rule 5: X-Stats-Marker {header(response)!r} before the first-ever run'
        await run(w)
        polled = await marker(w)
        assert isinstance(polled, str), f'rule 5: the first-ever run ended and stats_marker is {polled!r}'
        response = await fields_answer(w, {})
        assert header(response) == polled, f'rule 5: after the first run, X-Stats-Marker {header(response)!r}'
        assert shown(entries(response).get('fresh')) == '3.5..4.5', 'rule 5: the first run did not count fresh'

    spec_world(scenario)


# --- Rule 5: what the poll costs ---

# The statements one poll of the active-jobs route makes on main 86c1dd73, counted by STATEMENT_RECORDER on a
# dataset with no job (`idle`) and on one with a statistics job queued (`queued`), measured by this test there: the
# API token's user, its last use, the dataset's row, the jobs, the fields digest.
MAIN_POLL_STATEMENTS: dict[str, Optional[int]] = {'idle': 5, 'queued': 5}


async def poll_statements(w: World, dataset_id: int) -> list[str]:
    """The statements one poll makes, after two polls (warm connections)."""
    for _ in range(2):
        await poll(w, dataset_id)
    with internal(STATEMENT_RECORDER)() as seen:
        await poll(w, dataset_id)
    texts = [' '.join(str(text).split()) for text in seen]
    return [text for text in texts if not text.startswith(POOL_RESET)]


def test_pin_rule5_the_poll_makes_the_statements_it_made_on_main_and_none_per_field(spec_world):
    """Kept (expected to pass on main): the same number of statements on a dataset of 10 fields and on one of 300, with
    a pending field or none, with a job queued or none; and the number main makes."""

    async def scenario(w: World) -> None:
        texts: dict[str, list[str]] = {}
        for dataset_id, width in ((D, 10), (OTHER, 300)):
            await w.dataset(dataset_id)
            wide = {f'w{number:03d}': number for number in range(width - 3)}
            samples = [base(index, **wide) for index in range(2)]
            ids = await write(w, samples, dataset_id=dataset_id, field_types={'code': 'string'})
            await run(w, dataset_id)
            texts[f'{width} fields, idle'] = await poll_statements(w, dataset_id)
            await patch_sample(w, ids[0], {'fresh': 3.5}, dataset_id)
            texts[f'{width} fields, pending'] = await poll_statements(w, dataset_id)
            await internal(RUN_REQUEST)(w.database.pool, dataset_id)
            texts[f'{width} fields, queued'] = await poll_statements(w, dataset_id)
        counted = {label: len(found) for label, found in texts.items()}
        print(f'\nG32SPEC poll statements {json.dumps(counted)}')
        for label, found in texts.items():
            print(f'G32SPEC {label}: ' + ' | '.join(text[:160] for text in found))
        assert counted['10 fields, idle'] == counted['300 fields, idle'], f'rule 5: statements per field: {counted}'
        assert counted['10 fields, pending'] == counted['10 fields, idle'], f'rule 5: a pending field: {counted}'
        assert counted['10 fields, queued'] == counted['300 fields, queued'], f'rule 5: statements per field: {counted}'
        for state, expected in MAIN_POLL_STATEMENTS.items():
            assert expected is not None, f'MAIN_POLL_STATEMENTS[{state!r}] is not measured yet: {counted}'
            assert counted[f'10 fields, {state}'] == expected, f'rule 5: main made {expected} statements: {counted}'

    spec_world(scenario)
