"""The server's "Statistics pending" is truthful (piece g32, rules 6 and 7), and what stays as it is (rule 8's pins).

Written from the contract (DRAFT 3), not from the code; the helpers and the internals header are in
test_statistics_pending_follows_spec.py. The rules held here:

6. A never-counted field is counted by the first statistics run whose measurement includes the write that made it
   pending. A run already under way when that write landed, the write's block already measured, leaves it pending (it
   does not publish it as counted with no range, "No compatible range available"); the next run counts it with its
   range. (D3) A run under way whose barrier came before the write but which measures the write's block after it
   counts the field, with its range. No reading gives a number or datetime field that holds a value as counted with
   no range, or with a range that misses that write; a field of nulls only is rightly counted with none. Not for ever:
   a field written again inside every run is counted after the first run that began after its first write.
7. A write that did not create a field does not end its pending: after a type change, a rename onto a field that had
   values or a clone onto one, an append of the field before any run leaves it pending (no reading gives that batch's
   range as the field's), and the run after it gives the full range.
8. Kept (pins, expected to pass on main): an append bringing a new number field has its exact range at once and is
   never pending; two appends bringing the same new field, the first held open before its commit, leave it counted at
   once; continuous ingest into a fixed set of fields makes none of them pending and leaves the fields digest as it
   was.

Every reading is the sidebar's own fields answer (what a page opened then would show). A write lands inside a run at
a named point (the run held at its measurement of the written sample's block, before or after it), never by timing.

Where the contract leaves a reading open, these tests read it this way: a field of nulls only (unknown) has no range
even when counted, so for it only "pending" and "counted" are told apart; "the run that began after its first write"
is the run asked for after it (its barrier taken then); "an append" is a write of new samples in insert mode.
"""

import asyncio
import contextvars
import os
import time
from typing import Any, Awaitable, Callable, Optional

import asyncpg
import pytest

from backend.tests import test_statistics_pending_follows_spec as spec
from backend.tests.test_access_rule_spec import ADMIN, World
from backend.tests.test_statistics_pending_follows_spec import (
    FIXED,
    D,
    base,
    block_of,
    bulk_set,
    continuous_ingest,
    digest,
    field_shown,
    patch_sample,
    plant,
    route,
    run,
    run_holding,
    sidebar,
    write,
)

registry_database = spec.registry_database
spec_world = spec.spec_world
spec_round = spec.spec_round
pytest_generate_tests = spec.pytest_generate_tests
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')

# --- Internals these tests lean on that the contract does not name, beside test_statistics_pending_follows_spec's. ---
# The append route called in process (as the digest's tests call it), so the first of two appends can be held.
APPEND = 'backend.routers.datasets.add_samples'
# Where the first append is held: the exit of its outermost transaction (its commit) once it has written the field's
# statistics row (a statement `INSERT INTO dataset_field_stats` naming the field), asyncpg's Transaction.__aexit__.
COMMIT = 'asyncpg.transaction.Transaction.__aexit__'
MERGE_STATEMENT = 'INSERT INTO dataset_field_stats'
ADMIN_USER = {'id': ADMIN, 'role': 'admin', 'username': f'user-{ADMIN}'}

WHEN = '2024-03-05T10:00:00Z'
# A first write of a new field, per kind: the value written, and how its range reads once counted.
VALUES: dict[str, tuple[Any, Optional[Callable[[str], bool]]]] = {
    'number': (3.5, lambda seen: seen == '3.5..3.5'),
    'datetime': (WHEN, lambda seen: seen.count('2024-03-05T10:00:00') == 2),
    'unknown': (None, None),  # nulls only: counted, with no range
}


def has_range(kind: str) -> bool:
    return VALUES[kind][1] is not None


async def first_write(w: World, how: str, ids: list[int], name: str, value: Any) -> None:
    """The field's first write: a PATCH of one sample, a bulk set of two, an update-mode write of one."""
    if how == 'PATCH' or how == "a mirror's PATCH":
        await patch_sample(w, ids[1], {name: value})
    elif how == 'bulk set':
        await bulk_set(w, ids[1:3], {name: value})
    else:
        await write(w, [base(1, **{name: value})], on_duplicate='update')


async def give_the_run_work(w: World, ids: list[int], mirror: bool) -> None:
    """A write of a field the dataset has, so an incremental run has a block to measure."""
    await patch_sample(w, ids[0], {'@local.seed': 2} if mirror else {'score': 30})


CASES = [(how, kind, 'incremental') for how in ('PATCH', 'bulk set', 'update mode') for kind in VALUES]
CASES += [('PATCH', 'number', 'full'), ("a mirror's PATCH", 'number', 'incremental')]
CASES += [("a mirror's PATCH", 'number', 'full')]


# --- Rule 6 ---


@pytest.mark.parametrize('how, kind, run_kind', CASES)
def test_rule6_a_first_write_landing_while_a_run_measures_leaves_the_field_pending_until_the_next_run(
    spec_world,
    monkeypatch,
    how,
    kind,
    run_kind,
):
    async def scenario(w: World) -> None:
        mirror = how.startswith('a mirror')
        ids = await plant(w, mirror=mirror)
        name = '@local.fresh' if mirror else 'fresh'
        value, counted = VALUES[kind]
        readings: list[tuple[str, str]] = []

        async def read(when: str) -> str:
            readings.append((when, await field_shown(w, name)))
            return readings[-1][1]

        async def landing() -> None:
            await first_write(w, how, ids, name, value)
            await read('written, its block measured by the run under way')

        if run_kind == 'incremental':
            await give_the_run_work(w, ids, mirror)
        await run_holding(w, monkeypatch, landing, force=run_kind == 'full', block=block_of(ids[1]))
        assert readings[0][1] == 'pending', f'precondition: the first write did not make {name} pending: {readings}'
        await read('the run under way ended')
        await run(w)
        seen = await read('the next run ended')
        if counted is not None:
            wrong = [(when, shown) for when, shown in readings if shown not in ('pending',) and not counted(shown)]
            assert not wrong, f'rule 6: {name} (it holds {value!r}) was counted with no range or another range: {wrong}'
        assert readings[1][1] == 'pending', (
            f'rule 6: the run under way, which had measured its block when the first write of {name} landed, ended its '
            f'pending: {readings}'
        )
        assert seen != 'pending', f'rule 6: the next run did not count {name}: {readings}'

    spec_world(scenario)


PLACED_BEFORE = [('number', 'incremental'), ('number', 'full'), ('datetime', 'incremental')]


@pytest.mark.parametrize('kind, run_kind', PLACED_BEFORE)
def test_pin_rule6_a_first_write_after_the_barrier_before_its_block_is_measured_is_counted_by_that_run_with_its_range(
    spec_world,
    monkeypatch,
    kind,
    run_kind,
):
    """Kept (expected to pass on main), D3: the run's barrier came before the first write, its measurement of the
    write's block after it; that run counts the field with its range, and no reading gives it counted without one."""

    async def scenario(w: World) -> None:
        ids = await plant(w)
        value, counted = VALUES[kind]
        assert counted is not None
        readings: list[tuple[str, str]] = []

        async def landing() -> None:
            await first_write(w, 'PATCH', ids, 'fresh', value)
            readings.append(('written, its block not measured yet', await field_shown(w, 'fresh')))

        if run_kind == 'incremental':
            await give_the_run_work(w, ids, False)
        await run_holding(
            w,
            monkeypatch,
            landing,
            force=run_kind == 'full',
            phase='before_measurement',
            block=block_of(ids[1]),
        )
        readings.append(('that run ended', await field_shown(w, 'fresh')))
        assert readings[0][1] == 'pending', f'precondition: the first write did not make fresh pending: {readings}'
        wrong = [(when, shown) for when, shown in readings if shown != 'pending' and not counted(shown)]
        assert not wrong, f'rule 6: fresh (it holds {value!r}) was counted with no range or another range: {wrong}'
        assert counted(readings[1][1]), f'rule 6: the run that measured the write did not count fresh: {readings}'

    spec_world(scenario)


def test_pin_rule6_a_field_written_inside_every_run_is_counted_after_the_first_run_begun_after_its_first_write(
    spec_world,
    monkeypatch,
):
    """Kept (expected to pass on main): a new field written in update mode, then a further write of it (update mode,
    a new sample) placed inside each of three runs. Counted, with a range, after the first of them."""

    async def scenario(w: World) -> None:
        await plant(w)
        await write(w, [base(0, grow=7)], on_duplicate='update')
        assert await field_shown(w, 'grow') == 'pending', 'precondition: the first write did not make grow pending'
        for step, value in enumerate((8, 9, 10), start=1):

            async def again(step: int = step, value: int = value) -> None:
                await write(w, [base(100 + step, grow=value)], on_duplicate='update')

            await run_holding(w, monkeypatch, again)
            seen = await field_shown(w, 'grow')
            assert seen not in ('pending', 'no range'), (
                f'rule 6: run {step} began after the first write of grow and was written inside; grow shows {seen}'
            )
            low, high = (float(end) for end in seen.split('..'))
            assert low <= 7 <= high, f'rule 6: run {step}: the range of grow {seen} misses its first write (7)'

    spec_world(scenario)


# --- Rule 7 ---


async def onto_a_valued_target(w: World, operation: str) -> None:
    """a = 4 and 12 on two samples, b = 20 on a third, counted; then a renamed or cloned onto b, overwriting."""
    await w.dataset(D)
    samples = [
        {'filepath': 'g32-a-0.jpg', 'metadata': {'a': 4, 'note': 'alpha'}},
        {'filepath': 'g32-a-1.jpg', 'metadata': {'a': 12, 'note': 'beta'}},
        {'filepath': 'g32-b-2.jpg', 'metadata': {'b': 20, 'note': 'gamma'}},
    ]
    await write(w, samples)
    await run(w)
    await route(w, 'POST', f'fields/a/{operation}', {'new_name': 'b', 'overwrite': True})


async def type_changed(w: World) -> None:
    """code = '4', '12', '20' (texts), counted; then its type changed to number."""
    await plant(w)
    await route(w, 'PATCH', 'fields/code/type', {'field_type': 'number'})


# The operation, the field it leaves pending, and that field's range once a run counted it after the append of 50.
OPERATIONS: dict[str, tuple[str, Callable[[World], Awaitable[None]], str]] = {
    'a type change': ('code', type_changed, '4..50'),
    'a rename onto a field that had values': ('b', lambda w: onto_a_valued_target(w, 'rename'), '4..50'),
    'a clone onto a field that had values': ('b', lambda w: onto_a_valued_target(w, 'clone'), '4..50'),
}


@pytest.mark.parametrize('operation', list(OPERATIONS))
def test_rule7_an_append_before_any_run_leaves_pending_a_field_it_did_not_create(spec_world, operation):
    async def scenario(w: World) -> None:
        name, operate, full = OPERATIONS[operation]
        await operate(w)
        assert await field_shown(w, name) == 'pending', f'precondition: {operation} did not leave {name} pending'
        await write(w, [{'filepath': 'g32-appended.jpg', 'metadata': {name: 50, 'note': 'delta'}}])
        seen = await field_shown(w, name)
        assert seen != '50..50', f"rule 7: after {operation}, an append of {name} = 50 showed the batch's range"
        assert seen == 'pending', f'rule 7: after {operation}, an append of {name} that did not create it: {seen}'
        await run(w)
        seen = await field_shown(w, name)
        assert seen == full, f'rule 7: after {operation} and a run, {name} shows {seen}, not {full}'

    spec_world(scenario)


# --- Rule 8's pins ---


def test_pin_rule8_an_append_bringing_a_new_number_or_datetime_field_has_its_exact_range_at_once(spec_world):
    """Kept (expected to pass on main)."""

    async def scenario(w: World) -> None:
        await plant(w)
        later = '2024-03-07T10:00:00Z'
        await write(w, [base(5, fresh=5, fresh_at=WHEN), base(6, fresh=9, fresh_at=later)])
        fields = await sidebar(w)
        assert spec.shown(fields.get('fresh')) == '5..9', fields.get('fresh')
        dates = spec.shown(fields.get('fresh_at'))
        assert dates.count('2024-03-05T10:00:00') == 1 and dates.count('2024-03-07T10:00:00') == 1, dates

    spec_world(scenario)


FIRST = contextvars.ContextVar('g32_first_append', default=False)


class FirstHeld:
    """The append run where FIRST is set, held at its commit (the exit of its outermost transaction, COMMIT) once it
    has written the field's statistics row (MERGE_STATEMENT naming the field); `pid`: its server process."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, field: str) -> None:
        self.merged = False
        self.pid: Optional[int] = None
        self.held = asyncio.Event()
        self.go = asyncio.Event()
        transaction_class = spec.internal(COMMIT.rpartition('.')[0])
        original_exit = getattr(transaction_class, '__aexit__')
        original_execute = asyncpg.connection.Connection.execute
        holder = self

        async def execute(connection: Any, query: str, *args: Any, **kwargs: Any) -> Any:
            result = await original_execute(connection, query, *args, **kwargs)
            if FIRST.get() and MERGE_STATEMENT in query and field in args:
                holder.merged = True
            return result

        async def exit_(transaction: Any, kind: Any, error: Any, trace: Any) -> Any:
            outermost = not getattr(transaction, '_nested', False)
            if FIRST.get() and holder.merged and kind is None and outermost and not holder.held.is_set():
                holder.pid = transaction._connection.get_server_pid()
                holder.held.set()
                await holder.go.wait()
            return await original_exit(transaction, kind, error, trace)

        monkeypatch.setattr(asyncpg.connection.Connection, 'execute', execute)
        monkeypatch.setattr(transaction_class, '__aexit__', exit_)


def test_pin_rule8_two_appends_bringing_one_new_field_the_first_held_before_its_commit_count_it_at_once(
    spec_world,
    monkeypatch,
):
    """Kept (expected to pass on main): the second append waits for the first (the field's definition), and after
    both the field is counted with the range of both batches, never pending."""

    async def scenario(w: World) -> None:
        await plant(w)
        hold = FirstHeld(monkeypatch, 'twin')
        add = spec.internal(APPEND)

        async def append(index: int, value: int, first: bool) -> Any:
            FIRST.set(first)
            return await add(D, {'samples': [base(index, twin=value)]}, user=ADMIN_USER)

        first = asyncio.ensure_future(append(20, 5, True))
        held = asyncio.ensure_future(hold.held.wait())
        await asyncio.wait({first, held}, timeout=60, return_when=asyncio.FIRST_COMPLETED)
        if not hold.held.is_set():
            held.cancel()
            hold.go.set()
            await first
            pytest.fail(f'internals header: the first append ended without {MERGE_STATEMENT} for twin through {COMMIT}')
        second = asyncio.ensure_future(append(21, 9, False))
        deadline = time.monotonic() + 60
        while not await w.database.fetchval(
            'SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE $1 = ANY(pg_blocking_pids(pid)))',
            hold.pid,
        ):
            if second.done() or time.monotonic() > deadline:
                hold.go.set()
                await first
                done = second.result() if second.done() else 'still running'
                pytest.fail(f'precondition: the second append did not wait for the first ({done})')
            await asyncio.sleep(0.02)
        assert not second.done(), 'precondition: the second append ended while the first was held'
        hold.go.set()
        await first
        await second
        seen = await field_shown(w, 'twin')
        assert seen == '5..9', f'rule 8: after two appends bringing twin (5, then 9), it shows {seen}'

    spec_world(scenario)


def test_pin_rule8_continuous_ingest_into_fixed_fields_makes_none_pending_and_leaves_the_digest(
    spec_world,
    monkeypatch,
):
    """Kept (expected to pass on main): the first round's sequence (test_statistics_pending_follows_spec's
    continuous_ingest): no field of the fixed set (a number, a datetime, nulls only) ever pending, the fields digest
    as it was from the first write on."""

    async def scenario(w: World) -> None:
        seen: list[tuple[str, dict[str, str], str]] = []

        async def mark(step: str, kind: str) -> None:
            fields = await sidebar(w)
            seen.append((step, {name: spec.shown(fields.get(name)) for name in FIXED}, await digest(w)))

        await continuous_ingest(w, monkeypatch, mark)
        pending = [(step, state) for step, state, _ in seen if {'pending', 'absent'} & set(state.values())]
        assert not pending, f'rule 8: a field of the fixed set was pending (or missing): {pending}'
        moved = [step for step, _, now in seen if now != seen[0][2]]
        assert not moved, f'rule 8: the fields digest moved at {moved}'

    spec_world(scenario)
