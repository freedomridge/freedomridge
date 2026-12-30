"""A dataset's first rows are made with the dataset (piece g60, part g60b; rule B9 and the contract's cases 17 and 18).

Written from the contract, not from the code.

B9. The transaction that creates a dataset through the product's route makes the kept rows of its built-in lists (tags,
    media_type and the eight overlay records): empty and complete, which is true of a dataset with no samples, when no
    writer can be open. The first upload meets them and joins its values, as any later one does: each of these lists is
    right and complete at once after its commit, with no statistics run, the gate busy or not.
    A dataset made without them goes by the gate (rule B3): a mirror's, one of an older release, and those this suite's
    fixtures make by an INSERT of their own, as the datasets of the other files of this piece are.
B5. A field that has no row is counted by a run with the gate busy too: a mirror's new number field shows its range
    after the first run, its list not said to be complete.

Each test here makes its dataset by the route (`made_by_the_route`) or says that it is a mirror. All of it turns green
with g60b; a pin says it is one.
"""

import os
from typing import Any

import pytest

from backend.routers import datasets
from backend.tests import complete_lists_spec_helpers as lists
from backend.tests.complete_lists_spec_helpers import BOXES, HEATMAPS, box, sample
from backend.tests.test_field_registry_postgres import USER

registry_database = lists.registry_database
lists_database = lists.lists_database
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')

# Each overlay record, with a field of its kind and how the page draws it.
DRAWN: dict[str, tuple[str, Any, str]] = {
    BOXES: ('boxes', [box('car')], 'detections'),
    '__polyline_fields__': ('lanes', [{'label': 'lane', 'points': [[0, 0], [1, 1]]}], 'polygons'),
    '__keypoint_fields__': ('joints', [{'_type': 'keypoints', 'points': [[0.5, 0.5]]}], 'keypoints'),
    '__cuboid_fields__': ('blocks', [{'_type': 'cuboid', 'label': 'car'}], 'cuboids'),
    HEATMAPS: ('heat', {'type': 'heatmap', 'mapPath': 'heat.png'}, 'heatmap'),
    '__probability_fields__': (
        'weeds',
        {'type': 'class_probabilities', 'probPath': 'weeds.png', 'classes': 2},
        'class_probabilities',
    ),
    '__mask_overlay_fields__': ('leaf', {'maskPath': 'leaf.png'}, 'segmentation'),
    '__classification_fields__': ('verdict', {'label': 'good'}, 'classification'),
}
BUILT_IN = ('tags', 'media_type', *DRAWN)
FIRST = [
    sample('one.jpg', tags=['day'], metadata={name: value for name, value, _ in DRAWN.values()}),
    sample('two.mp4', tags=['night']),
]


async def made_by_the_route(database: Any) -> int:
    # The fixture's own datasets have the ids 1 and 2, given by hand.
    await database.execute("SELECT setval(pg_get_serial_sequence('datasets', 'id'), 2)")
    made = datasets.DatasetCreate(name='made by the route')
    return (await datasets.create_dataset(made, user=USER))['id']


async def first_upload(dataset_id: int) -> None:
    await datasets.add_samples(dataset_id, {'samples': FIRST}, user=USER)


async def every_built_in_list_is_right(database: Any, dataset_id: int, when: str) -> None:
    """In the kept rows first, then on the page, which finds them all kept."""
    rows = await lists.kept_rows(database, dataset_id)
    kept = {name: (rows[name]['unique_values'], rows[name]['values_complete']) for name in BUILT_IN if name in rows}
    right = {
        'tags': (['day', 'night'], True),
        'media_type': (['image', 'video'], True),
        **{record: ([name], True) for record, (name, _, _) in DRAWN.items()},
    }
    wrong = {name: kept.get(name, 'no row') for name in BUILT_IN if kept.get(name) != right[name]}
    assert not wrong, f'{when}: {wrong}'
    lists.all_right(await lists.read(database, ['tags', 'media_type', BOXES, HEATMAPS], when, dataset_id))
    page = await lists.page(dataset_id)
    drawn = {name: page.get(name, {}).get('type') for name, _, _ in DRAWN.values()}
    assert drawn == {name: kind for name, _, kind in DRAWN.values()}, when


# --- Case 17 ---


def test_g60b_a_dataset_made_by_the_route_has_the_rows_of_its_built_in_lists(lists_database):
    async def scenario(database):
        made = await made_by_the_route(database)
        rows = await lists.kept_rows(database, made)
        missing = [name for name in BUILT_IN if name not in rows]
        assert not missing, f'no row at its creation: {missing}'
        said = {name: (row['unique_values'], row['values_complete']) for name, row in rows.items()}
        assert said == dict.fromkeys(BUILT_IN, ([], True))
        lists.all_right(await lists.read(database, ['tags', 'media_type'], 'on the page of an empty dataset', made))

    lists_database(scenario)


@pytest.mark.parametrize('gate', ['free', 'busy'])
def test_g60b_every_built_in_list_is_right_at_once_after_the_first_upload(lists_database, gate):
    """No statistics run, and no page opened before: the upload itself makes them right."""

    async def scenario(database):
        made = await made_by_the_route(database)
        if gate == 'free':
            await first_upload(made)
            await every_built_in_list_is_right(database, made, 'after the first upload')
            return
        async with lists.gate_busy(database, made):
            await first_upload(made)
            await every_built_in_list_is_right(database, made, 'after the first upload, the gate busy')

    lists_database(scenario)


@pytest.mark.parametrize('beside', ['a run', 'an opened page'])
def test_g60b_what_comes_beside_the_first_upload_leaves_them_right(lists_database, beside):
    """The browser test's own case: the upload is open, a run or an opened page comes, and the upload commits. A run
    that meets the upload's rows goes on after the commit or is put back for later: the lists are right either way."""

    async def scenario(database):
        made = await made_by_the_route(database)
        job: Any = None
        async with lists.holding(database, lambda: first_upload(made)) as writer:
            if beside == 'a run':
                job = await lists.ask(database, made)
                await lists.go(database, job)
            else:
                await lists.page(made)
            await writer.release()
        await every_built_in_list_is_right(database, made, "after the upload's commit")
        if job is not None:
            await lists.go(database, job, through=True)
        await lists.run(database, made)
        await every_built_in_list_is_right(database, made, 'after the next run')

    lists_database(scenario)


def test_g60b_a_mirrors_dataset_is_made_without_rows(lists_database, monkeypatch):
    """A pin: with rows from the start, every step of a first copy would measure its samples. There are none after the
    first copy, so there were none when it was made. Its lists are right after its first run, by rule B3."""

    async def scenario(database):
        await datasets.add_samples(1, {'samples': FIRST}, user=USER)
        mirror = await lists.mirrored(monkeypatch, database)
        assert await lists.kept_rows(database, mirror.id) == {}
        await lists.run(database, mirror.id)
        await every_built_in_list_is_right(database, mirror.id, "after the mirror's first run")

    lists_database(scenario)


# --- Case 18: a field with no row, the gate busy through a run ---


async def mirror_with_a_new_number(database: Any, monkeypatch: Any) -> int:
    """A counted mirror whose last sync brought a field it did not have, `score`: 4 and 9. A sync makes no row."""
    await datasets.add_samples(1, {'samples': [sample('one.jpg', metadata={'color': 'red'})]}, user=USER)
    mirror = await lists.mirrored(monkeypatch, database)
    await lists.run(database, mirror.id)
    scored = [sample(f'score-{number}.jpg', metadata={'score': number}) for number in (4, 9)]
    await datasets.add_samples(1, {'samples': scored}, user=USER)
    await mirror.sync()
    assert await lists.kept_row(database, 'score', mirror.id) is None, 'the sync made a row of its own'
    return mirror.id


def test_g60b_a_mirrors_new_number_is_counted_with_the_gate_busy(lists_database, monkeypatch):
    """A pin: its range is shown after the first run, not "Statistics pending" until the gate is free."""

    async def scenario(database):
        mirror = await mirror_with_a_new_number(database, monkeypatch)
        async with lists.gate_busy(database, mirror):
            await lists.run(database, mirror)
            shown = (await lists.page(mirror))['score']
        assert (shown['stats_pending'], shown.get('min'), shown.get('max')) == (False, 4, 9), shown

    lists_database(scenario)


def test_g60b_a_mirrors_new_number_is_not_said_complete_while_the_gate_is_busy(lists_database, monkeypatch):
    """Nor after a second run with the gate still busy; and its range stays. The first run that has the gate may."""

    async def scenario(database):
        mirror = await mirror_with_a_new_number(database, monkeypatch)
        async with lists.gate_busy(database, mirror):
            for when in ('after a run with the gate busy', 'after a second run with the gate still busy'):
                await lists.run(database, mirror)
                kept = await lists.kept(database, 'score', mirror)
                assert kept == 'not complete', f'score, {when}: kept row {kept}'
                shown = (await lists.page(mirror))['score']
                assert (shown['stats_pending'], shown.get('min'), shown.get('max')) == (False, 4, 9), (when, shown)
        await lists.run(database, mirror)
        assert await lists.kept(database, 'score', mirror) == 'right', 'after the first run that found the gate free'

    lists_database(scenario)
