"""A kept list that has to be counted anew, and when it becomes a counted one (piece g60, part g60b; rules B1 to B8 and
the contract's cases 8 to 13, 16 and 19).

Written from the contract, not from the code.

B1. Where a field stays and its list must be counted anew, the writer empties the kept row (no list, not complete) and
    keeps the row, where the base takes the row away. Where the field goes, its rows go; a field another one is renamed
    or cloned onto is judged by what is shown of it, not by whether its row is there (case 19).
B2. A writer that joins values and meets such a row leaves it without a list, never making its own few values the list,
    and writes the row all the same: a page's count goes by the row's identity (case 11).
B3. A list's first row, and a row a writer made that nobody has counted since, becomes a counted one only while the gate
    is held alone: tried, never waited for, by a run and by the page alike. Gate busy: the run says of no such list
    that it is complete, ends, and one more follows by itself, each after a longer wait than the last (cases 12 and 13).
    A list that was counted so and emptied since needs no gate again: every writer open now has met its row (case 16).
B5. A number field first written by an edit is counted by the first run all the same (case 8).
B6. An opened page keeps an overlay record only behind the gate alone.
B7. What does not change (case 10); no filter answers by an overlay record (case 9).
B8. A row nobody has counted shows nowhere as "None".

How a row says that a writer made it and nobody has counted it since is the builder's: these tests see it only by what
follows from it. "The gate busy" is a session of the test's that shares it (complete_lists_spec_helpers.gate_busy), as
an open upload does, or a map's re-ranking for half an hour. All of it turns green with g60b; a pin says it is one.
"""

import os
from typing import Any

import pytest

from backend import field_registry, statistics
from backend.routers import datasets, sampling, versions
from backend.tests import complete_lists_spec_helpers as lists
from backend.tests import test_assistant_core, test_bulk_jobs
from backend.tests.complete_lists_spec_helpers import BOXES, base, box, edit, sample, upload
from backend.tests.test_field_registry_postgres import USER

registry_database = lists.registry_database
lists_database = lists.lists_database
world = test_assistant_core.world
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')
# What a page tries the gate with, a few times over a moment (backend/field_registry.py): one test lifts that limit.
TRIES_THE_GATE = '_briefly_try_lifecycle'


def tagging(sample_id: int, **changes: Any) -> Any:
    return datasets.bulk_tag_samples(1, datasets.BulkTagRequest(sample_ids=[sample_id], **changes), USER)


async def tag_by_a_job(database: Any, sample_id: int, tag: str, name: str = 'tags') -> None:
    test_bulk_jobs.submitted(await tagging(sample_id, add_tags=[tag], field_name=name, background=True))
    await test_bulk_jobs.finish_retrying_contention(database)


# --- B1: emptied, not taken away ---


async def reverted(database: Any) -> None:
    _, version = await lists.with_a_version(database)
    await versions.revert_to_version(1, version, restore_deleted=True, user=USER)


def carried_onto_boxes(route: Any) -> Any:
    onto = datasets.FieldRenameRequest(new_name='boxes', overwrite=True)
    return route(1, 'crates', onto, USER)


async def untagged(sample_id: int) -> None:
    await tagging(sample_id, add_tags=['old'])
    await tagging(sample_id, remove_tags=['old'])


# What an ordinary change does to a counted dataset (its samples' ids), and the list that must be counted anew after it.
CHANGES: dict[str, tuple[str, Any]] = {
    'an upload in update mode: media_type': ('media_type', lambda ids: upload(base()[:1], on_duplicate='update')),
    'an upload in update mode: a list field it sends': (
        'reviewed',
        lambda ids: upload(base()[:1], on_duplicate='update'),
    ),
    'an upload in update mode that replaces tags': (
        'tags',
        lambda ids: upload(base()[:1], on_duplicate='update', replace_tags=True),
    ),
    "an edit of a sample's tags": ('tags', lambda ids: edit(ids[0], tags=['day'])),
    'tags removed by a bulk tag in the request': ('tags', lambda ids: untagged(ids[0])),
    'a type change': ('code', lambda ids: lists.set_type('code', 'number')),
    'a clone onto a field with labels': ('boxes.label', lambda ids: carried_onto_boxes(datasets.clone_field)),
    'a rename onto a field with labels': ('boxes.label', lambda ids: carried_onto_boxes(datasets.rename_field)),
}


async def there_and_empty(database: Any, name: str) -> dict:
    row = await lists.kept_row(database, name)
    assert row is not None, f'the kept row of {name} is gone (rule B1: emptied, not taken away)'
    assert (row['unique_values'], row['values_complete']) == (None, False), (name, row)
    return row


@pytest.mark.parametrize('change', list(CHANGES))
def test_g60b_a_list_to_be_counted_anew_is_emptied_and_its_row_stays(lists_database, change):
    async def scenario(database):
        name, make = CHANGES[change]
        await make(await lists.counted(database))
        await there_and_empty(database, name)
        await lists.run(database)
        lists.all_right(await lists.read(database, [name], 'after the next run'))

    lists_database(scenario)


def test_g60b_a_revert_empties_the_list_of_media_types_and_keeps_its_row(lists_database):
    async def scenario(database):
        await reverted(database)
        await there_and_empty(database, 'media_type')
        await lists.run(database)
        lists.all_right(await lists.read(database, ['media_type'], 'after the next run'))

    lists_database(scenario)


GONE: dict[str, tuple[tuple[str, ...], Any]] = {  # the rows that go, and the change that takes their field away
    'a clear': (('color',), lambda: datasets.clear_field(1, 'color', USER)),
    'a clear of a field with labels': (('boxes', 'boxes.label'), lambda: datasets.clear_field(1, 'boxes', USER)),
    'the source of a rename': (('color',), lambda: renamed('color')),
    'the source of a rename, with labels': (('boxes', 'boxes.label'), lambda: renamed('boxes')),
}


async def renamed(name: str) -> None:
    await datasets.rename_field(1, name, datasets.FieldRenameRequest(new_name='renamed'), USER)


@pytest.mark.parametrize('change', list(GONE))
def test_g60b_where_a_field_goes_its_kept_rows_go(lists_database, change):
    """Case 19, a pin: after a clear, and for the source of a rename, there is no row, before the next run and after it.
    The label list of the target of a rename and of a clone stays, and is emptied (above); of its own row, below."""

    async def scenario(database):
        names, make = GONE[change]
        await lists.counted(database)
        await make()
        for when in ('after the change', 'after the next run'):
            rows = await lists.kept_rows(database)
            assert not set(names) & set(rows), f'{when}: {[name for name in names if name in rows]}'
            assert not set(names) & set(await lists.page()), when
            await lists.run(database)

    lists_database(scenario)


@pytest.mark.parametrize('source', ['height', 'color'])
@pytest.mark.parametrize('route', [datasets.clone_field, datasets.rename_field])
def test_g60b_a_field_carried_onto_another_shows_nothing_of_the_old_one(lists_database, route, source):
    """Case 19, a pin: numbers, or a text, carried onto `depth`, which held 1 to 3. Whether depth has a row before the
    next run is not looked at: no list says it is complete and lacks a value, and the old range is not shown."""

    async def scenario(database):
        await upload(
            [
                sample('one.jpg', metadata={'depth': 1, 'height': 100, 'color': 'red'}),
                sample('two.jpg', metadata={'depth': 2, 'height': 200, 'color': 'blue'}),
                sample('three.jpg', metadata={'depth': 3, 'color': 'red'}),  # without a height it keeps its depth
            ],
        )
        await lists.run(database)
        shown = (await lists.page())['depth']
        assert (shown['declared_type'], shown['min'], shown['max']) == ('number', 1, 3), shown

        await route(1, source, datasets.FieldRenameRequest(new_name='depth', overwrite=True), USER)
        kind, *new = ('number', 3, 200) if source == 'height' else ('string', None, None)
        lists.never_short(await lists.read(database, ['depth'], 'after the change'))
        for entries in (await lists.page(), await lists.page(fields=['depth'])):
            shown = entries['depth']
            there = [shown.get('min'), shown.get('max')]
            pending = shown['stats_pending'] is True and there == [None, None]
            assert shown['declared_type'] == kind and (pending or there == new), shown

        await lists.run(database)
        lists.all_right(await lists.read(database, ['depth'], 'after the next run'))
        shown = (await lists.page())['depth']
        assert (shown['declared_type'], shown['stats_pending']) == (kind, False), shown
        assert [shown.get('min'), shown.get('max')] == new, shown

    lists_database(scenario)


def test_g60b_after_a_type_change_a_field_shows_no_range_and_waits_for_its_count(lists_database):
    """A pin: with its row kept, the range and the date go with the list."""

    async def scenario(database):
        await lists.counted(database)
        await lists.set_type('grade', 'string')
        await lists.set_type('grade', 'number')
        shown = (await lists.page())['grade']
        assert shown['type'] == 'number' and shown['stats_pending'] is True, shown
        assert (shown.get('min'), shown.get('max')) == (None, None), shown
        await lists.run(database)
        shown = (await lists.page())['grade']
        assert (shown['stats_pending'], shown.get('min'), shown.get('max')) == (False, 5, 5)

    lists_database(scenario)


# --- B2 and case 11: a writer that joins values meets a row with no list ---

NIGHT = sample('new.jpg', tags=['night'])
TRUCK = {'boxes': [box('truck')]}
JOINS: dict[str, tuple[str, Any]] = {  # (database, ids): the write that brings a new value to a list
    'media_type, by an upload': ('media_type', lambda db, ids: upload([sample('new.mp4')])),
    'tags, by an upload': ('tags', lambda db, ids: upload([NIGHT])),
    'tags, by a bulk tag in the request': ('tags', lambda db, ids: tagging(ids[1], add_tags=['night'])),
    'tags, by a bulk tag as a job': ('tags', lambda db, ids: tag_by_a_job(db, ids[1], 'night')),
    'a list field, by an upload': (
        'reviewed',
        lambda db, ids: upload([sample('new.jpg', array_fields={'reviewed': ['checked']})]),
    ),
    'a list field, by an edit': ('reviewed', lambda db, ids: edit(ids[1], array_fields={'reviewed': ['checked']})),
    'labels, by an upload': ('boxes.label', lambda db, ids: upload([sample('new.jpg', metadata=TRUCK)])),
    'labels, by an edit': ('boxes.label', lambda db, ids: edit(ids[1], metadata=TRUCK)),
}
UNCOUNTED_JOINS: dict[str, tuple[str, Any]] = {  # lists the page never counts by itself
    'a text field, by an upload': ('code', lambda db, ids: upload([sample('new.jpg', metadata={'code': 'new'})])),
    'a text field, by an edit': ('code', lambda db, ids: edit(ids[1], metadata={'code': 'new'})),
    'a number shown as a list, by an upload': (
        'grade',
        lambda db, ids: upload([sample('new.jpg', metadata={'grade': 6})]),
    ),
}


@pytest.mark.parametrize('join', [*JOINS, *UNCOUNTED_JOINS])
def test_g60b_a_writer_leaves_an_emptied_row_without_a_list_and_writes_it(lists_database, join):
    async def scenario(database):
        name, write = {**JOINS, **UNCOUNTED_JOINS}[join]
        ids = await lists.counted(database)
        await lists.list_taken_away(database, name, ids)
        before = await there_and_empty(database, name)
        await write(database, ids)
        after = await there_and_empty(database, name)
        assert after['identity'] != before['identity'], 'the row is untouched: a count begun before the write is kept'
        await lists.run(database)
        lists.all_right(await lists.read(database, [name], 'after the next run'))

    lists_database(scenario)


@pytest.mark.parametrize('join', list(JOINS))
def test_g60b_a_pages_count_is_not_kept_over_a_write_that_came_meanwhile(lists_database, join):
    """Case 11, a pin: the page measured a list that had none; a writer brings a new value and commits; the page keeps
    nothing of what it measured, and does not say it is complete."""

    async def scenario(database):
        name, write = JOINS[join]
        ids = await lists.counted(database)
        await lists.list_taken_away(database, name, ids)
        with lists.while_the_page_counts(name, lambda: write(database, ids)):
            answered = await lists.page()
        said = lists.on_the_page(answered, name, await lists.held_by_samples(database, name))
        assert said == 'not complete', f"{name}, counted before the write's commit: the page answered {said}"
        lists.never_short(await lists.read(database, [name], 'on the page opened next'))
        await lists.run(database)
        lists.all_right(await lists.read(database, [name], 'after the next run'))

    lists_database(scenario)


@pytest.mark.parametrize('join', list(JOINS))
def test_g60b_a_writer_never_makes_its_own_few_values_the_list(lists_database, join):
    """The same moment, seen on the row: it has no list when the writer comes, and none when it has gone."""

    async def scenario(database):
        name, write = JOINS[join]
        ids = await lists.counted(database)
        await lists.list_taken_away(database, name, ids)
        seen: list[Any] = []

        async def comes() -> None:
            seen.append(await lists.kept_row(database, name))
            await write(database, ids)
            seen.append(await lists.kept_row(database, name))

        with lists.while_the_page_counts(name, comes):
            await lists.page()
        before, after = seen
        assert before is not None and before['unique_values'] is None, f'the page counts {name} without a row: {before}'
        assert after is not None and after['identity'] != before['identity'], (before, after)
        assert (after['unique_values'], after['values_complete']) == (None, False), (
            f"the writer made its own few values the list: {after['unique_values']}"
        )

    lists_database(scenario)


# --- B3 and case 12: a first row is counted behind the gate ---


async def a_first_row(database: Any) -> str:
    """media_type of a new dataset: no row at all."""
    await lists.list_field()
    await upload(base())
    return 'media_type'


async def a_bulk_jobs_row(database: Any) -> str:
    """tags of a new dataset, whose row a bulk job made."""
    await upload([sample('one.jpg', tags=['day'])])
    await tag_by_a_job(database, await database.fetchval('SELECT id FROM samples'), 'night')
    return 'tags'


async def a_bulk_jobs_row_emptied_since(database: Any) -> str:
    """The same row, emptied by an edit before anybody counted it (case 16): still nobody has."""
    name = await a_bulk_jobs_row(database)
    await edit(await database.fetchval('SELECT id FROM samples'), tags=['dusk'])
    return name


async def a_number_first_written_by_an_edit(database: Any) -> str:
    ids = await lists.counted(database)
    await edit(ids[0], metadata={'score': 4})
    return 'score'


ROWS = [a_first_row, a_bulk_jobs_row, a_bulk_jobs_row_emptied_since, a_number_first_written_by_an_edit]


async def kept_by_a_page(database: Any, name: str) -> None:
    """The page opened with the gate free, until it has kept the list. A page tries the gate for a moment only, and the
    lists it counts side by side get in each other's way there; each opening tries again, and nothing else has it."""

    async def opened() -> bool:
        await lists.page()
        return await lists.kept(database, name) == 'right'

    await lists.until(opened, f'no page ever kept {name}, the gate being free')


@pytest.mark.parametrize('made', ROWS)
def test_g60b_a_row_nobody_has_counted_becomes_a_counted_one_only_behind_the_gate(lists_database, made):
    """Case 12. Counted while the gate is busy, the list does not say it is complete; nor after the next run with the
    gate still busy, which must not take the first one's count for one behind the gate; it does after the first run
    that finds the gate free with nothing waiting. No page is opened with the gate free before that run."""

    async def scenario(database):
        name = await made(database)
        async with lists.gate_busy(database):
            for when in ('after a run with the gate busy', 'after a second run with the gate still busy'):
                await lists.run(database)
                kept = await lists.kept(database, name)
                assert kept in ('no row', 'not complete'), f'{name}, {when}: kept row {kept}'
                lists.never_short(await lists.read(database, [name], when))
                kept = await lists.kept(database, name)
                assert kept in ('no row', 'not complete'), f'{name}, counted by the page, {when}: kept row {kept}'
        await lists.run(database)
        assert await lists.kept(database, name) == 'right', 'after the first run that found the gate free'
        lists.all_right(await lists.read(database, [name], 'after the first run that found the gate free'))

    lists_database(scenario)


@pytest.mark.parametrize('made', [a_first_row, a_bulk_jobs_row, a_bulk_jobs_row_emptied_since])
def test_g60b_the_page_keeps_a_first_count_only_behind_the_gate(lists_database, made):
    """No run at all: with the gate busy the page answers what it measured as not complete and keeps nothing."""

    async def scenario(database):
        name = await made(database)
        async with lists.gate_busy(database):
            reading = (await lists.read(database, [name], 'on a page opened with the gate busy'))[0]
            assert (reading.page, reading.own) == ('not complete', 'not complete'), str(reading)
            kept = await lists.kept(database, name)
            assert kept in ('no row', 'not complete'), f'{name}: the page kept its count with the gate busy: {kept}'
        await kept_by_a_page(database, name)
        lists.all_right(await lists.read(database, [name], 'on a page opened with the gate free'))

    lists_database(scenario)


# --- B3 and case 16: a list that was counted behind the gate, emptied since ---


@pytest.mark.parametrize('name', ['media_type', 'tags'])
@pytest.mark.parametrize('counts', ['a run', 'an opened page'])
def test_g60b_a_counted_list_emptied_since_comes_back_with_the_gate_busy(lists_database, counts, name):
    """It comes back during a long upload or a map's re-ranking, not after it. media_type is emptied by an upload in
    update mode, which has the gate alone, just before; tags by an edit in that time. By a run this is a pin: the base
    counts a list whose row is gone. By a page it is red there: the base's page needs the gate alone to make the row."""

    async def scenario(database):
        ids = await lists.counted(database)
        if name == 'media_type':
            await upload([sample('base-0.jpg', media_type='video')], on_duplicate='update')
        async with lists.gate_busy(database):
            if name == 'tags':
                await edit(ids[0], tags=['night'])
            await (lists.run(database) if counts == 'a run' else lists.page())
            kept = await lists.kept(database, name)
            assert kept == 'right', f'{name}, after {counts} with the gate busy: kept row {kept}'
            lists.all_right(await lists.read(database, [name], f'after {counts} with the gate busy'))

    lists_database(scenario)


def test_g60b_no_list_of_a_page_is_refused_for_good_because_of_another(lists_database, monkeypatch):
    """A pin. The first page of a quiet dataset: nothing is kept yet and nobody else is there, so whatever has the gate
    is another count of the same page (the labels of its two fields of boxes are counted side by side). Each of them
    comes to it in the end, and the page says that every list it counts is complete.

    The page tries the gate for a moment only, a fifth of a second on the base. Whether another count has let it go by
    then is a matter of the machine's speed, and no part of the rule: so that limit is lifted here. The helper that
    tries is asked again until it has the gate, up to a ceiling that only fails the test clearly."""
    tries = getattr(field_registry, TRIES_THE_GATE, None)
    assert tries is not None, f'field_registry.{TRIES_THE_GATE} is gone: this test lifts its limit'
    asked: list[Any] = []
    refused: list[str] = []

    async def until_it_has_it(*args: Any, **options: Any) -> bool:
        asked.append(args)
        try:
            return await lists.until(lambda: tries(*args, **options), 'a count of the page never had the gate')
        except AssertionError as error:  # kept for the test: the page answers a count that failed with no list
            refused.append(str(error))
            return False

    monkeypatch.setattr(field_registry, TRIES_THE_GATE, until_it_has_it)

    async def scenario(database):
        await lists.list_field()
        await upload(base())
        shown = await lists.page()
        assert asked, f'the page did not try the gate by field_registry.{TRIES_THE_GATE}: this test lifts its limit'
        assert not refused, refused
        names = ('media_type', 'tags', 'reviewed', 'boxes.label', 'crates.label')
        said = {name: lists.on_the_page(shown, name, await lists.held_by_samples(database, name)) for name in names}
        assert set(said.values()) == {'right'}, said

    lists_database(scenario)


# --- B5, case 8 ---


def test_g60b_a_number_first_written_by_an_edit_is_counted_with_the_gate_busy(lists_database):
    """A pin: its range shows after the first run that measured it; its list may say it is not complete."""

    async def scenario(database):
        ids = await lists.counted(database)
        async with lists.gate_busy(database):
            await edit(ids[0], metadata={'score': 4})
            await edit(ids[1], metadata={'score': 9})
            await lists.run(database)
            shown = (await lists.page())['score']
        assert (shown['stats_pending'], shown.get('min'), shown.get('max')) == (False, 4, 9), shown

    lists_database(scenario)


# --- B3, case 13: the runs that follow behind a held gate ---

WAITS = [2, 4, 8, 16, 32, 64, 120, 120, 120]  # seconds, the queue's own steps for a run (statistics.POLICY)


async def passes(database: Any) -> list[dict]:
    """The runs one pass of the runner's schedule queues for the dataset."""
    return [job for job in await statistics.schedule_statistics(database.pool) if job['dataset_id'] == 1]


async def let_pass(database: Any, seconds: float) -> None:
    """As if so many seconds had gone since: every time the dataset's ended runs recorded in `jobs` moved back."""
    moved = ', '.join(
        f"{column} = {column} - $1::float8 * interval '1 second'"
        for column in ('created_at', 'updated_at', 'available_at', 'started_at', 'finished_at')
    )
    await database.execute(
        f"UPDATE jobs SET {moved} WHERE dataset_id = 1 AND kind = 'statistics' AND state NOT IN ('queued', 'running')",
        seconds,
    )


async def since_the_last_run(database: Any) -> float:
    return await database.fetchval(
        'SELECT extract(epoch FROM clock_timestamp() - max(finished_at))::float8 FROM jobs '
        "WHERE dataset_id = 1 AND kind = 'statistics'",
    )


async def is_held_back(database: Any, wait: int) -> None:
    """No run is queued before `wait` seconds have gone since the last one's end. The test sleeps nowhere: where the
    machine was so slow that the wait was over by the time the pass answered, the pass says nothing, and it is made
    again as if the run had just ended."""
    for _ in range(20):
        jobs = await passes(database)
        gone = await since_the_last_run(database)
        if not jobs:
            return
        assert gone >= wait, f'a run was queued {gone:.1f} s after the last one, which is to be followed after {wait} s'
        await database.execute('DELETE FROM jobs WHERE id = $1', jobs[0]['id'])
        await let_pass(database, -gone)
    pytest.fail(f'no pass of twenty was made within {wait} s of a run')


async def follows(database: Any, why: str) -> None:
    """Exactly one run is queued now; it is run to its end."""
    jobs = await passes(database)
    assert len(jobs) == 1, f'{why}: {len(jobs)} runs queued'
    assert await passes(database) == [], 'a second run beside a queued one'
    assert await lists.go(database, jobs[0], through=True) == 'ended'


def test_g60b_the_runs_behind_a_held_gate_are_few_and_new_work_waits_for_none(lists_database):
    """Case 13. The gate stays busy and the only thing left is a list that waits for it: each run is followed by one
    more, after 2, 4, 8 ... 120 seconds and then every 120, reckoned from the last run's end as its row in `jobs`
    records it. A write in that time gets its run at once. Once a run found the gate free nothing follows, and the next
    list that waits begins at 2 again."""

    async def scenario(database):
        ids = await upload([sample('one.jpg', tags=['day'])])
        async with lists.gate_busy(database):
            await follows(database, 'the first upload is to be counted')
            for number, wait in enumerate(WAITS, 1):
                await is_held_back(database, wait)
                await let_pass(database, wait + 1)
                await follows(database, f'{wait} s after run {number}, which left a list waiting for the gate')
                kept = await lists.kept(database, 'media_type')
                assert kept in ('no row', 'not complete'), f'after run {number + 1}, the gate still busy: {kept}'
            await is_held_back(database, WAITS[-1])
            await edit(ids[0], tags=['night'])
            await follows(database, 'a write came, right after a run')
        await let_pass(database, WAITS[-1] + 1)
        await follows(database, 'the gate is free, and the longest wait is over')
        lists.all_right(await lists.read(database, ['media_type', 'tags'], 'after the run that found the gate free'))
        await let_pass(database, 3600)
        assert await passes(database) == [], 'a run is queued though nothing is left to count'

        await lists.list_field()
        await tag_by_a_job(database, ids[0], 'checked', 'reviewed')
        async with lists.gate_busy(database):
            await follows(database, 'a bulk job made the row of a new list')
            await let_pass(database, WAITS[0] + 1)
            await follows(database, 'the first list that waits after a run that left nothing')
        await let_pass(database, WAITS[1] + 1)
        await follows(database, 'the gate is free again')
        lists.all_right(await lists.read(database, ['media_type', 'tags', 'reviewed'], 'at the end'))

    lists_database(scenario)


# --- B6: the overlay record an opened page keeps ---


def test_g60b_a_page_keeps_an_overlay_record_only_behind_the_gate(lists_database):
    """With the gate busy the page shows what it found and keeps no record; with the gate free it keeps it."""

    async def scenario(database):
        await upload([sample('one.jpg', metadata={'boxes': [box('car')]})])
        async with lists.gate_busy(database):
            shown = await lists.page()
            assert shown['boxes']['type'] == 'detections' and shown['boxes.label']['values'] == ['car']
            records = {name: row for name, row in (await lists.kept_rows(database)).items() if name.startswith('__')}
            kept = sorted(name for name, row in records.items() if row['unique_values'] is not None)
            assert not kept, f'kept with the gate busy: {kept}'
        await kept_by_a_page(database, BOXES)
        await kept_by_a_page(database, 'boxes.label')
        lists.all_right(await lists.read(database, [BOXES, 'boxes.label'], 'on a page opened with the gate free'))

    lists_database(scenario)


def test_g60b_a_run_keeps_an_overlay_record_only_behind_the_gate(lists_database):
    """A record is believed by its list, so a run that finds no record and the gate busy keeps none, where it would make
    the row of a field, not complete, for what it counted of it (rule B5)."""

    async def scenario(database):
        await upload([sample('one.jpg', metadata={'boxes': [box('car')]})])
        async with lists.gate_busy(database):
            await lists.run(database)
            rows = {name: row['unique_values'] for name, row in (await lists.kept_rows(database)).items()}
            kept = sorted(name for name, listed in rows.items() if name.startswith('__') and listed is not None)
            assert not kept, f'kept with the gate busy: {kept}'
        await lists.run(database)
        assert await lists.kept(database, BOXES) == 'right', 'after the first run that found the gate free'

    lists_database(scenario)


# --- Case 9: no filter answers by an overlay record ---


def test_g60b_a_filter_on_labels_answers_the_same_whatever_the_overlay_record_says(lists_database):
    """A pin: `boxes.label` and its NOT, with the record right, empty and missing. A list of boxes is known by the
    field's registration as well as by the record."""

    def leaf(operator: str) -> dict[str, Any]:
        return {'field': 'boxes.label', 'operator': operator, 'value': 'truck'}

    filters = {
        '=': {'logic': 'AND', 'filters': [leaf('=')]},
        '!=': {'logic': 'AND', 'filters': [leaf('!=')]},
        'NOT =': {'logic': 'NOT', 'filters': [leaf('=')]},
    }

    async def scenario(database):
        labels = {'car.jpg': [box('car')], 'truck.jpg': [box('truck')], 'both.jpg': [box('car'), box('truck')]}
        metadata: list[dict[str, Any]] = [{'boxes': boxes} for boxes in labels.values()]
        paths = [*labels, 'empty.jpg', 'none.jpg']
        metadata += [{'boxes': []}, {'color': 'red'}]
        await upload([sample(path, metadata=value) for path, value in zip(paths, metadata)])
        await lists.run(database)
        assert await lists.kept(database, BOXES) == 'right'

        async def answers() -> dict[str, list[str]]:
            found = {}
            for name, filter_obj in filters.items():
                request = datasets.SamplesRequest(filters=filter_obj, limit=100)
                items = (await datasets.list_samples_post(1, request))['items']
                found[name] = sorted(item['filepath'] for item in items)
            return found

        right = await answers()
        assert right['='] == ['both.jpg', 'truck.jpg'] and 'car.jpg' in right['NOT =']
        await database.execute("UPDATE dataset_field_stats SET unique_values = '{}' WHERE field_name = $1", BOXES)
        assert await answers() == right, 'the record is empty'
        await database.execute('DELETE FROM dataset_field_stats WHERE field_name = $1', BOXES)
        assert await answers() == right, 'the record is missing'

    lists_database(scenario)


# --- B7, case 10: what each thing sends ---

# What the base sends, counted by the scenario below (a dataset of ten metadata fields, one of them boxes). A page of a
# dataset with nothing kept yet, whose overlay records are kept in another way now (rule B6), is held to what it reads.
ON_THE_BASE = {
    'the first upload': 38,
    'a later upload': 37,
    'the page': 18,
    'the page, of the samples': 2,
    'the page, two lists to count': 44,
    'the page, two lists to count, of the samples': 4,
    'the page, nothing kept yet, of the samples': 13,
    'the first run': 493,
    'a later run': 493,
}
FIRST_RUN_MORE = 20  # what a new dataset's first run may send more, with ten fields


def test_g60b_uploads_pages_and_runs_send_no_more_than_on_the_base(lists_database, monkeypatch):
    """A pin: the same statements, but for a new dataset's first run."""

    async def scenario(database):
        def ten(path: str) -> dict[str, Any]:
            metadata: dict[str, Any] = {f'text{n}': 'a' for n in range(6)}
            metadata.update({'number0': 1, 'number1': 2, 'flag': True, 'boxes': [box('car')]})
            return sample(path, tags=['day'], metadata=metadata)

        async def sent_by(do: Any) -> list[str]:
            # The list columns every dataset may have are read anew once a minute: here each time.
            monkeypatch.setattr(datasets, '_array_columns_cache', None)
            with lists.statements_seen(), lists.counting([]) as sent:
                await do()
            return sent

        def of_the_samples(sent: list[str]) -> int:
            return sum(' FROM samples' in text for text in sent)

        counted = {'the first upload': len(await sent_by(lambda: upload([ten('one.jpg')])))}
        counted['the first run'] = len(await lists.statements_of_a_run(database, await lists.ask(database)))
        counted['a later upload'] = len(await sent_by(lambda: upload([ten('two.jpg')])))
        counted['a later run'] = len(await lists.statements_of_a_run(database, await lists.ask(database)))
        sent = await sent_by(lists.page)
        counted['the page'], counted['the page, of the samples'] = len(sent), of_the_samples(sent)
        await upload([ten('two.jpg')], on_duplicate='update')
        await edit(await database.fetchval('SELECT min(id) FROM samples'), tags=['day'])
        sent = await sent_by(lists.page)
        counted['the page, two lists to count'] = len(sent)
        counted['the page, two lists to count, of the samples'] = of_the_samples(sent)
        await database.execute('DELETE FROM dataset_field_stats')
        first_page = await sent_by(lists.page)
        counted['the page, nothing kept yet, of the samples'] = of_the_samples(first_page)
        print(f'sent: {counted}; by the page with nothing kept yet {len(first_page)}')
        allowed = {**ON_THE_BASE, 'the first run': ON_THE_BASE['the first run'] + FIRST_RUN_MORE}
        more = {what: (count, allowed[what]) for what, count in counted.items() if count > allowed[what]}
        assert not more, f'(sent, allowed) {more}; all of them: {counted}'

    lists_database(scenario)


# --- B8: a row nobody has counted is shown nowhere as "None" ---


async def rows_nobody_has_counted(database: Any) -> None:
    """A number first written by an edit, one whose type was changed, tags and media_type emptied: no run since."""
    ids = await upload([sample('one.jpg', tags=['day'], metadata={'grade': 5, 'code': '7'})])
    await lists.run(database)
    await lists.set_type('code', 'number')
    await edit(ids[0], metadata={'score': 4}, tags=['night'])
    await upload([sample('one.jpg', metadata={'grade': 5, 'code': 7, 'score': 4})], on_duplicate='update')


def test_g60b_the_fields_to_sample_by_and_a_filtered_page_bear_an_uncounted_row(lists_database, monkeypatch):
    """A pin."""

    async def scenario(database):
        monkeypatch.setattr(sampling, 'db', database)
        await rows_nobody_has_counted(database)
        offered = {entry['name']: entry['description'] for entry in await sampling.get_available_fields(1)}
        assert offered and not [text for text in offered.values() if 'None' in text], offered
        score = {'logic': 'AND', 'filters': [{'field': 'score', 'operator': '=', 'value': 4}]}
        found = await datasets.list_samples_post(1, datasets.SamplesRequest(filters=score, limit=10, skip_count=True))
        assert [item['filepath'] for item in found['items']] == ['one.jpg']

    lists_database(scenario)


def test_g60b_the_assistant_describes_a_dataset_with_uncounted_rows(world):
    """A pin: `samples_with_value` is a count, or null where nothing is counted, as for a field with no row."""

    async def scenario(w):
        await w.switch_on(power_user=True)
        await rows_nobody_has_counted(w.database)
        answer = await w.tool(test_assistant_core.POWER, 'describe_dataset', dataset=test_assistant_core.TRIALS)
        assert answer['ok'] is True, answer
        fields = {field['name']: field for field in answer['result']['fields']}
        assert {'grade', 'code', 'score', 'tags', 'media_type'} <= set(fields)
        counts = {name: field['samples_with_value'] for name, field in fields.items()}
        assert all(count is None or type(count) is int for count in counts.values()), counts
        assert not fields['score']['complete'] and not fields['code']['complete'], fields

    world(scenario)
