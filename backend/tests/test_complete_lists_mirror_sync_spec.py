"""A mirror's sync joins the values it brings into the lists the page shows (piece g60, part g60a; rules A1 to A7).

Written from the contract, not from the code. On the base a sync told the kept lists nothing: after it brought a new
value, every list of the mirror went on saying it was complete, without that value, until the next statistics run.

A1. A sync joins the values its block brings into the kept lists that lack them, in its own transaction, as an upload
    joins its own: in the form the count writes them, and by the count's own limit for the field.
A2. A sync of values the lists hold leaves every list complete and as it was.
A3. One new value for one field: that list right and complete, the others untouched.
A4. A list that was not complete stays so; one that passes its limit by the join becomes not complete.
A5. All kinds of list: media_type, tags, list fields, text fields, numbers shown as a list, labels, overlay records.
A6. The mirror's own `@local.` fields are not touched.
A7. A kept row with no list gets none of the sync's few values, and is written all the same, so that a page's count
    measured before the sync's commit is not kept over it. A missing row stays missing.

The primary and its mirror are in one database, and each sync is the follower's own job (complete_lists_spec_helpers).
"Right" is always: complete, and exactly what the samples hold, in the kept row, on the page and by the field's own
request. No statistics run is near a sync here unless the test says so. All of it turns green with g60a.
"""

import os
from typing import Any

import pytest

from backend.routers import datasets
from backend.tests import complete_lists_spec_helpers as lists
from backend.tests.complete_lists_spec_helpers import BOXES, COUNTED, HEATMAPS, box, sample, upload
from backend.tests.test_field_registry_postgres import USER

registry_database = lists.registry_database
lists_database = lists.lists_database
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')

# A sample of the primary's that brings one new value to one list, and nothing new to any other.
BRINGS: dict[str, dict[str, Any]] = {
    'media_type': sample('new.mp4'),
    'tags': sample('new.jpg', tags=['night']),
    'reviewed': sample('new.jpg', array_fields={'reviewed': ['checked']}),
    'color': sample('new.jpg', metadata={'color': 'blue'}),
    'code': sample('new.jpg', metadata={'code': '8'}),  # indexed on the mirror: the page reads the index
    'grade': sample('new.jpg', metadata={'grade': 6}),  # a number field shown as a list
    'boxes.label': sample('new.jpg', metadata={'boxes': [box('truck')]}),
}
BRINGS_ALL = sample(
    'all.mp4',
    tags=['night'],
    array_fields={'reviewed': ['checked']},
    metadata={'color': 'blue', 'code': '8', 'grade': 6, 'boxes': [box('truck')]},
)
PAGE_COUNTED = ('media_type', 'tags', 'reviewed', 'boxes.label')  # the lists the page counts by itself


async def counted_mirror(database: Any, monkeypatch: Any) -> lists.Mirror:
    """A mirror of lists.base(), every list of it counted, complete and right."""
    await lists.list_field()
    await upload(lists.base())
    await lists.shown_as_a_list('grade')
    mirror = await lists.mirrored(monkeypatch, database)
    await database.execute(
        "UPDATE dataset_fields SET is_promoted = TRUE WHERE dataset_id = $1 AND field_name = 'code'",
        mirror.id,
    )
    await lists.run(database, mirror.id)
    lists.all_right(await lists.read(database, COUNTED, 'before the sync (a precondition)', mirror.id))
    return mirror


def one_field_of_boxes() -> list[dict[str, Any]]:
    """lists.base() without its second field of boxes: the page counts one list of labels, so no two of its counts try
    the gate side by side, and each has it at its first try, however slow the machine is."""
    samples = lists.base()
    for one in samples:
        one['metadata'] = {name: value for name, value in one['metadata'].items() if name != 'crates'}
    return samples


def values_of(rows: dict[str, dict], *, without: tuple[str, ...] = ()) -> dict[str, tuple]:
    return {name: (row['unique_values'], row['values_complete']) for name, row in rows.items() if name not in without}


# --- A1, A3, A5: the values a sync brings ---


def test_g60a_a_sync_joins_every_new_value_it_brings_into_every_kind_of_list(lists_database, monkeypatch):
    async def scenario(database):
        mirror = await counted_mirror(database, monkeypatch)
        await upload([BRINGS_ALL])
        await mirror.sync()
        lists.all_right(await lists.read(database, COUNTED, 'after the sync', mirror.id))
        await lists.run(database, mirror.id)
        lists.all_right(await lists.read(database, COUNTED, 'after the next run', mirror.id))

    lists_database(scenario)


@pytest.mark.parametrize('name', list(BRINGS))
def test_g60a_one_new_value_for_one_field_joins_that_list_and_leaves_the_others(lists_database, monkeypatch, name):
    async def scenario(database):
        mirror = await counted_mirror(database, monkeypatch)
        before = await lists.kept_rows(database, mirror.id)
        await upload([BRINGS[name]])
        await mirror.sync()
        after = await lists.kept_rows(database, mirror.id)
        lists.all_right(await lists.read(database, COUNTED, 'after the sync', mirror.id))
        brought = (name, name.removesuffix('.label'))
        assert values_of(after, without=brought) == values_of(before, without=brought)

    lists_database(scenario)


def test_g60a_a_sync_joins_what_an_edit_of_a_sample_it_has_brings(lists_database, monkeypatch):
    """The other image still holds every old value, so each list grows by one."""

    async def scenario(database):
        mirror = await counted_mirror(database, monkeypatch)
        edited = await database.fetchval('SELECT min(id) FROM samples WHERE dataset_id = 1')
        changes = {key: value for key, value in BRINGS_ALL.items() if key in ('tags', 'array_fields', 'metadata')}
        await lists.edit(edited, **changes)
        await mirror.sync()
        lists.all_right(await lists.read(database, COUNTED, 'after the sync', mirror.id))

    lists_database(scenario)


def test_g60a_numbers_are_joined_in_the_form_the_count_writes(lists_database, monkeypatch):
    """The count lists a number as the database writes it: 0.00001, not 1e-05."""

    async def scenario(database):
        await upload([sample('one.jpg', metadata={'grade': 5})])
        await lists.shown_as_a_list('grade')
        mirror = await lists.mirrored(monkeypatch, database)
        await lists.run(database, mirror.id)
        lists.all_right(await lists.read(database, ['grade'], 'before the sync (a precondition)', mirror.id))
        numbers = (0.00001, 3.0, 1e21, -0.5, 12)
        await upload([sample(f'{n}.jpg', metadata={'grade': number}) for n, number in enumerate(numbers)])
        await mirror.sync()
        lists.all_right(await lists.read(database, ['grade'], 'after the sync', mirror.id))

    lists_database(scenario)


def test_g60a_a_kept_list_of_booleans_is_never_short(lists_database, monkeypatch):
    """No page shows this list, but the count keeps one and says it is complete: it may lose that word, as by an
    upload, or take the new value in the form the count writes."""

    async def scenario(database):
        await upload([sample('one.jpg', metadata={'flag': True})])
        mirror = await lists.mirrored(monkeypatch, database)
        await lists.run(database, mirror.id)
        assert await lists.kept(database, 'flag', mirror.id) == 'right'
        await upload([sample('two.jpg', metadata={'flag': False})])
        await mirror.sync()
        assert await lists.kept(database, 'flag', mirror.id) in ('right', 'not complete')

    lists_database(scenario)


def test_g60a_the_mirrors_first_list_of_boxes_joins_the_overlay_record(lists_database, monkeypatch):
    """The records an opened page and a run keep of which fields are drawn over the image, empty until then."""

    async def scenario(database):
        await upload([sample('plain.jpg', metadata={'color': 'red'})])
        mirror = await lists.mirrored(monkeypatch, database)
        await lists.run(database, mirror.id)
        rows = await lists.kept_rows(database, mirror.id)
        assert rows[BOXES]['unique_values'] == rows[HEATMAPS]['unique_values'] == []
        drawn = {'boxes': [box('car')], 'heat': {'type': 'heatmap', 'heatmapPath': 'heat.png'}}
        await upload([sample('drawn.jpg', metadata=drawn)])
        await mirror.sync()
        lists.all_right(await lists.read(database, [BOXES, HEATMAPS], 'after the sync', mirror.id))
        lists.never_short(await lists.read(database, ['boxes.label'], 'after the sync', mirror.id))
        await lists.run(database, mirror.id)
        names = [BOXES, HEATMAPS, 'boxes.label']
        lists.all_right(await lists.read(database, names, 'after the next run', mirror.id))

    lists_database(scenario)


# --- A2, A4, A6: what a sync leaves as it is, and the limit ---


def test_g60a_a_sync_of_known_values_leaves_every_list_complete_and_as_it_was(lists_database, monkeypatch):
    """Else a mirror of a primary that is being fed would lose its tick boxes at every sync."""

    async def scenario(database):
        mirror = await counted_mirror(database, monkeypatch)
        boxes = ('boxes', 'crates')  # they list no values of their own: their labels do
        before = values_of(await lists.kept_rows(database, mirror.id), without=boxes)
        known = {key: value for key, value in lists.base()[0].items() if key != 'filepath'}
        for n in range(3):
            await upload([sample(f'known-{n}.jpg', **known)])
            await mirror.sync()
            lists.all_right(await lists.read(database, COUNTED, f'after sync {n + 1} of known values', mirror.id))
        assert values_of(await lists.kept_rows(database, mirror.id), without=boxes) == before

    lists_database(scenario)


LIMITED = ('tags', 'reviewed', 'boxes.label', 'color', 'grade')
# The count's own limits (statistics_measure.value_limit): 200 for tags, list fields and labels; 100 for a text field
# and for a number field, shown as a list or not.
MANY, FEW = 200, 100


def filling(short: int) -> list[dict[str, Any]]:
    """Samples whose lists each hold `short` values less than their limit."""
    many, few = range(MANY - short), range(FEW - short)
    listed = sample(
        'lists.jpg',
        tags=[f't{n}' for n in many],
        array_fields={'reviewed': [f'r{n}' for n in many]},
        metadata={'boxes': [box(f'l{n}') for n in many]},
    )
    return [listed, *(sample(f'{n}.jpg', metadata={'color': f'c{n}', 'grade': n}) for n in few)]


ONE_MORE = sample(
    'more.jpg',
    tags=['more'],
    array_fields={'reviewed': ['more']},
    metadata={'boxes': [box('more')], 'color': 'more', 'grade': 1000},
)


async def filled_mirror(database: Any, monkeypatch: Any, short: int) -> lists.Mirror:
    await lists.list_field()
    await upload(filling(short))
    await lists.shown_as_a_list('grade')
    mirror = await lists.mirrored(monkeypatch, database)
    await lists.run(database, mirror.id)
    readings = await lists.read(database, LIMITED, 'before the sync (a precondition)', mirror.id)
    if short >= 0:
        lists.all_right(readings)
    else:
        assert {one.kept for one in readings} == {'not complete'}, readings
    return mirror


def test_g60a_a_join_that_reaches_the_limit_leaves_the_list_complete(lists_database, monkeypatch):
    async def scenario(database):
        mirror = await filled_mirror(database, monkeypatch, short=1)
        await upload([ONE_MORE])
        await mirror.sync()
        lists.all_right(await lists.read(database, LIMITED, 'after the sync', mirror.id))
        await lists.run(database, mirror.id)
        lists.all_right(await lists.read(database, LIMITED, 'after the next run', mirror.id))

    lists_database(scenario)


def test_g60a_a_join_that_passes_the_limit_makes_the_list_not_complete(lists_database, monkeypatch):
    """The limit is the count's own for the field: the next run says the same."""

    async def scenario(database):
        mirror = await filled_mirror(database, monkeypatch, short=0)
        await upload([ONE_MORE])
        await mirror.sync()
        for when in ('after the sync', 'after the next run'):
            readings = await lists.read(database, LIMITED, when, mirror.id)
            complete = [str(one) for one in readings if {one.kept, one.page, one.own} != {'not complete'}]
            assert not complete, 'a list past its limit says it is complete:\n' + '\n'.join(complete)
            await lists.run(database, mirror.id)

    lists_database(scenario)


def test_g60a_a_list_that_was_not_complete_stays_not_complete(lists_database, monkeypatch):
    async def scenario(database):
        mirror = await filled_mirror(database, monkeypatch, short=-1)
        await upload([ONE_MORE])
        await mirror.sync()
        readings = await lists.read(database, LIMITED, 'after the sync', mirror.id)
        assert {one.kept for one in readings} == {'not complete'}, readings
        rows = await lists.kept_rows(database, mirror.id)
        longest = {name: len(rows[name]['unique_values'] or []) for name in LIMITED}
        assert all(count <= (FEW if name in ('color', 'grade') else MANY) for name, count in longest.items()), longest

    lists_database(scenario)


def test_g60a_the_mirrors_own_fields_are_not_touched(lists_database, monkeypatch):
    """`@local.color` and `@local.tags` beside the primary's color and tags, which the sync brings new values of."""

    async def scenario(database):
        mirror = await counted_mirror(database, monkeypatch)
        ours = await database.fetchval('SELECT min(id) FROM samples WHERE dataset_id = $1', mirror.id)
        change = datasets.SampleUpdate(metadata={'@local.color': 'mine'}, array_fields={'@local.tags': ['ours']})
        await datasets.update_sample(mirror.id, ours, change, USER)
        await lists.run(database, mirror.id)
        before = {name: row for name, row in (await lists.kept_rows(database, mirror.id)).items() if name[0] == '@'}
        assert values_of(before) == {'@local.color': (['mine'], True), '@local.tags': (['ours'], True)}
        await upload([BRINGS_ALL])
        await mirror.sync()
        after = {name: row for name, row in (await lists.kept_rows(database, mirror.id)).items() if name[0] == '@'}
        assert after == before  # their identities too: not written at all

    lists_database(scenario)


# --- A7: a row with no list, and no row ---


@pytest.mark.parametrize('name', PAGE_COUNTED)
def test_g60a_a_pages_count_is_not_kept_over_a_sync_that_came_meanwhile(lists_database, monkeypatch, name):
    """The page measured the list; a sync brings a new value and commits; the page keeps what it measured. The row had
    no list, so the sync has none to join its value to: its writing the row is what tells the page."""

    async def scenario(database):
        await lists.list_field()
        await upload(one_field_of_boxes())
        mirror = await lists.mirrored(monkeypatch, database)
        await upload([BRINGS[name]])
        with lists.while_the_page_counts(name, mirror.sync):
            answered = await lists.page(mirror.id)
        held = await lists.held_by_samples(database, name, mirror.id)
        said = lists.on_the_page(answered, name, held)
        kept = await lists.kept(database, name, mirror.id)
        assert not {'EMPTY', 'SHORT'} & {said.split()[0], kept.split()[0]}, (
            f"{name}, counted by the page before the sync's commit: kept row {kept}; the page answered {said}"
        )
        lists.never_short(await lists.read(database, [name], 'on the page opened next', mirror.id))
        await lists.run(database, mirror.id)
        lists.all_right(await lists.read(database, [name], 'after the next run', mirror.id))

    lists_database(scenario)


@pytest.mark.parametrize('name', PAGE_COUNTED)
def test_g60a_a_sync_writes_a_row_that_has_no_list_and_gives_it_none(lists_database, monkeypatch, name):
    async def scenario(database):
        await lists.list_field()
        await upload(one_field_of_boxes())
        mirror = await lists.mirrored(monkeypatch, database)
        before = await lists.row_without_a_list(database, name, mirror.id)
        await upload([BRINGS[name]])
        await mirror.sync()
        after = await lists.kept_row(database, name, mirror.id)
        assert after is not None, 'the row is gone'
        assert (after['unique_values'], after['values_complete']) == (None, False), 'the few values of one sync'
        assert after['identity'] != before['identity'], 'the row is untouched, so a count begun before the sync is kept'
        lists.never_short(await lists.read(database, [name], 'on the page opened next', mirror.id))

    lists_database(scenario)


def test_g60a_a_missing_row_stays_missing(lists_database, monkeypatch):
    """Neither the first copy nor a later sync makes a row of its own."""

    async def scenario(database):
        await lists.list_field()
        await upload(lists.base())
        mirror = await lists.mirrored(monkeypatch, database)
        assert await lists.kept_rows(database, mirror.id) == {}
        await upload([BRINGS_ALL])
        await mirror.sync()
        assert await lists.kept_rows(database, mirror.id) == {}
        await lists.run(database, mirror.id)
        lists.all_right(await lists.read(database, COUNTED[:4] + ('boxes.label',), 'after the next run', mirror.id))

    lists_database(scenario)


# --- A1: a run meets the sync on the rows that are there ---


@pytest.mark.parametrize('row', ['its lists counted', 'a row with no list'])
def test_g60a_a_run_beside_a_sync_meets_it_on_the_row(lists_database, monkeypatch, row):
    """The sync is held at its commit, seen waiting, before the run is asked for. Its values are not committed, so the
    run can only learn of them by the row the sync has locked: it waits, and joins what the sync wrote."""

    async def scenario(database):
        names: tuple[str, ...] = COUNTED
        if row == 'its lists counted':
            mirror = await counted_mirror(database, monkeypatch)
            await upload([BRINGS_ALL])
        else:
            names = ('tags',)
            await lists.list_field()
            await upload(lists.base())
            mirror = await lists.mirrored(monkeypatch, database)
            await lists.row_without_a_list(database, 'tags', mirror.id)
            await upload([BRINGS['tags']])
        async with lists.holding(database, mirror.sync) as writer:
            job = await lists.ask(database, mirror.id)
            did = await lists.go(database, job)
            await writer.release()
        lists.never_short(await lists.read(database, names, "after the sync's commit", mirror.id), did)
        if did != 'ended':
            await lists.go(database, job, through=True)
            lists.never_short(await lists.read(database, names, 'after that run went on', mirror.id), did)
        await lists.run(database, mirror.id)
        lists.all_right(await lists.read(database, names, 'after the next run', mirror.id))

    lists_database(scenario)
