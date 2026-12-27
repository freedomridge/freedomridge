"""What every other statement that joins a version with something reads: the status of a dataset, two versions compared,
the samples behind a count as a page selects and browses them, a version seen through a view it recorded, and the two
at once. Written from the piece's contract (its section 3d, point 3: the rule holds for every statement of versions.py
that joins a version with anything) and from what the release before reads, not from the change.

Counted, placed and bounded as in test_revert_reads_by_rows_spec.py, whose instruments and ceilings these are: the
server's counters and the plans it says it ran, on the same run; a large dataset and its version beside; two sizes. The
sizes are that file's too, but for what a page browses (GET .../versions/{id}/samples): at that file's smaller size,
with nothing analysed, the release before does not answer in ten minutes. So those are asked of versions of 3,000 rows
and of 6,000, and a statement is stopped after half a minute: one that reads each version once takes a small part of a
second.

THE STATES. For a dataset and a version they are that file's three. For two versions they are, the ordinary one first:
- THE_NEW_ONE_NOT: the older version is known to the statistics, and the new one, made a moment ago, is not.
- NEITHER_VERSION: neither is.
- BOTH_VERSIONS: both are.

Between the version and the dataset, and between the two versions, one sample is gone, one has come and one has changed,
but where a test says otherwise. So each answer is known, and is asked for in every state."""

import asyncio
import os
from collections.abc import Awaitable, Callable, Iterator
from typing import Any, NamedTuple

import asyncpg
import pytest

from backend.database import Database
from backend.routers import versions
from backend.tests import test_revert_reads_by_rows_spec as by_rows
from backend.tests.test_revert_reads_by_rows_spec import (
    ANALYSED,
    EACH,
    EXPLAINING,
    FIRST_ID,
    IMAGES,
    KNOWN,
    LARGE,
    LARGER,
    LIMIT,
    SAMPLES,
    SMALLER,
    TABLES,
    VERSIONS,
    Run,
    app_on,
    counted,
    first_object,
    goes_through_too_much,
    laid_out,
    new_database,
    over,
    place,
    reads_samples_too_often,
    reads_the_version_too_often,
    require_state,
    run,
    set_up,
    told,
)

laid = by_rows.laid
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)

THE_NEW_ONE_NOT = 'the older version analysed, the new one not'
NEITHER_VERSION = 'neither version analysed'
BOTH_VERSIONS = 'both versions analysed'
PAIR_STATES = (THE_NEW_ONE_NOT, NEITHER_VERSION, BOTH_VERSIONS)


# --- One sample gone, one come, one changed ---


def gone(dataset_id: int) -> int:
    return first_object(dataset_id)


def come(dataset_id: int) -> int:
    return FIRST_ID[dataset_id] + 900_000


def changed(dataset_id: int) -> int:
    return FIRST_ID[dataset_id]


async def one_of_each(connection: Any, dataset_id: int) -> None:
    await connection.execute('DELETE FROM samples WHERE id = $1', gone(dataset_id))
    added = """INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
               VALUES ($1, $2, 's3://laid/come.jpg', 'image', '{}')"""
    await connection.execute(added, come(dataset_id), dataset_id)
    edited = """UPDATE samples SET metadata = metadata || '{"score": 2.5}' WHERE id = $1"""
    await connection.execute(edited, changed(dataset_id))


EVERY_SAMPLE_CHANGED = """UPDATE samples SET metadata = metadata || '{"score": 2.5}' WHERE dataset_id = $1"""
# A new version, of an older one's ($1) rows: $3 is gone, $4 has come, and $5 has changed.
NEW_VERSION = """
    INSERT INTO dataset_versions (dataset_id, name, sample_count, snapshot_format, dataset_snapshot, saved_views)
    SELECT dataset_id, 'the new one', sample_count, snapshot_format, dataset_snapshot, saved_views
      FROM dataset_versions WHERE id = $1 RETURNING id"""
NEW_ROWS = """
    INSERT INTO version_snapshots (version_id, sample_id, metadata_hash, hashes_hash, metadata, tags, filepath,
                                   location, heading, array_fields_snapshot, media_type, created_at, last_modified_at)
    SELECT $2, CASE sample_id WHEN $3 THEN $4 ELSE sample_id END,
           CASE sample_id WHEN $5 THEN md5('changed') ELSE metadata_hash END, hashes_hash, metadata, tags, filepath,
           location, heading, array_fields_snapshot, media_type, created_at, last_modified_at
      FROM version_snapshots WHERE version_id = $1 ORDER BY 2"""
CORN = {'viewStages': [{'type': 'filter', 'filter': {'field': 'crop', 'operator': '=', 'value': 'corn'}}]}


async def ours_of(database: Database, dataset_id: int) -> int:
    ours = "SELECT id FROM dataset_versions WHERE dataset_id = $1 AND name = 'ours'"
    return await database.fetchval(ours, dataset_id)


async def make_new_versions(database: Database) -> dict[int, int]:
    made = {}
    for dataset_id in IMAGES:
        ours = await ours_of(database, dataset_id)
        async with set_up(database) as connection:
            made[dataset_id] = await connection.fetchval(NEW_VERSION, ours)
            ends = gone(dataset_id), come(dataset_id), changed(dataset_id)
            await connection.execute(NEW_ROWS, ours, made[dataset_id], *ends)
    return made


async def place_pair(database: Database, state: str) -> dict[int, int]:
    """The new versions, by dataset, and what the statistics know, asked of the catalog."""
    if state == THE_NEW_ONE_NOT:
        await database.execute('ANALYZE version_snapshots')
    made = await make_new_versions(database)
    if state == BOTH_VERSIONS:
        await database.execute('ANALYZE version_snapshots')
    every_version = await database.fetch('SELECT id, dataset_id FROM dataset_versions')
    owners = {row['id']: row['dataset_id'] for row in every_version}
    expected = {
        THE_NEW_ONE_NOT: owners.keys() - made.values(),
        NEITHER_VERSION: {number for number, owner in owners.items() if owner == LARGE},
        BOTH_VERSIONS: set(owners),
    }
    assert set(await database.fetchval(KNOWN, VERSIONS, 'version_id')) == expected[state]
    return made


# --- The kinds ---

CHANGES = ('added', 'removed', 'modified')
Asking = Callable[[int, int, int], Awaitable[Any]]  # of the dataset, its older version, and the new one (or 0)


async def status(dataset_id: int, _: int, __: int) -> Any:
    answer = await versions.version_status(dataset_id)
    return answer['has_changes'], (answer['current_version'] or {}).get('name')


async def selected(dataset_id: int, ours: int, _: int) -> Any:
    return [(await versions.diff_current_select(dataset_id, ours, change))['total'] for change in CHANGES]


async def browsed(dataset_id: int, ours: int, _: int, view: str | None = None) -> Any:
    answers = [
        await versions.get_version_samples(dataset_id, ours, change_type=change, view=view) for change in CHANGES
    ]
    return [(answer['sample_ids'], answer['total']) for answer in answers]


async def seen_through_a_view(dataset_id: int, ours: int, _: int) -> Any:
    answer = await versions.get_version_samples(dataset_id, ours, view='corn')
    return answer['sample_ids'], answer['total']


async def compared(dataset_id: int, ours: int, new: int) -> Any:
    answer = await versions.diff_versions(dataset_id, ours, new)
    return [answer[count] for count in (*CHANGES, 'unchanged')]


async def pair_lists(dataset_id: int, ours: int, new: int) -> Any:
    return [(await versions.diff_samples(dataset_id, ours, new, change))['sample_ids'] for change in CHANGES]


async def pair_selected(dataset_id: int, ours: int, new: int) -> Any:
    return [(await versions.diff_pair_select(dataset_id, ours, new, change))['total'] for change in CHANGES]


async def pair_browsed(dataset_id: int, ours: int, new: int, view: str | None = None) -> Any:
    """A sample that came is seen in the new version, and the others in the older."""
    answers = []
    for change in CHANGES:
        answer = await versions.get_version_samples(
            dataset_id,
            new if change == 'added' else ours,
            change_type=change,
            diff_base=ours,
            diff_target=new,
            view=view,
        )
        answers.append((answer['sample_ids'], answer['total']))
    return answers


def each_one(dataset_id: int) -> list[int]:
    return [come(dataset_id), gone(dataset_id), changed(dataset_id)]


class Kind(NamedTuple):
    ask: Asking
    right: Callable[[int, int], Any]  # the answer, of the dataset and its images


STATUS = 'the status, nothing changed'
STATUS_CHANGED = 'the status, every sample changed'
SELECTED = 'the changed samples selected'
BROWSED = 'the changed samples browsed'
BROWSED_IN_A_VIEW = 'the changed samples browsed, kept to a view'
VIEWED = 'a version seen through a view'
COMPARED = 'two versions compared'
PAIR_LISTS = 'the lists of two versions compared'
PAIR_SELECTED = 'the changed samples of two versions selected'
PAIR_BROWSED = 'the changed samples of two versions browsed'
PAIR_BROWSED_IN_A_VIEW = 'the changed samples of two versions browsed, kept to a view'

WITH_THE_DATASET = {
    # The latest version that has as many samples is asked first, and is the dataset.
    STATUS: Kind(status, lambda dataset_id, images: (False, 'a second')),
    STATUS_CHANGED: Kind(status, lambda dataset_id, images: (True, None)),
    SELECTED: Kind(selected, lambda dataset_id, images: [1, 1, 1]),
    # A sample added since is in no version.
    BROWSED: Kind(
        browsed,
        lambda dataset_id, images: [([], 0), ([gone(dataset_id)], 1), ([changed(dataset_id)], 1)],
    ),
    # The view shows the images of corn: the one that changed, and not the object that is gone.
    BROWSED_IN_A_VIEW: Kind(
        lambda dataset_id, ours, new: browsed(dataset_id, ours, new, 'corn'),
        lambda dataset_id, images: [([], 0), ([], 0), ([changed(dataset_id)], 1)],
    ),
    VIEWED: Kind(
        seen_through_a_view,
        lambda dataset_id, images: ([FIRST_ID[dataset_id] + n for n in range(100)], images),
    ),
}
WITH_A_VERSION = {
    COMPARED: Kind(compared, lambda dataset_id, images: [1, 1, 1, images * (1 + EACH) - 2]),
    PAIR_LISTS: Kind(pair_lists, lambda dataset_id, images: [[number] for number in each_one(dataset_id)]),
    PAIR_SELECTED: Kind(pair_selected, lambda dataset_id, images: [1, 1, 1]),
    PAIR_BROWSED: Kind(pair_browsed, lambda dataset_id, images: [([number], 1) for number in each_one(dataset_id)]),
    # Both versions recorded the view. The sample that has come is an object too.
    PAIR_BROWSED_IN_A_VIEW: Kind(
        lambda dataset_id, ours, new: pair_browsed(dataset_id, ours, new, 'corn'),
        lambda dataset_id, images: [([], 0), ([], 0), ([changed(dataset_id)], 1)],
    ),
}
KINDS = {**WITH_THE_DATASET, **WITH_A_VERSION}
IN_A_VIEW = (VIEWED, BROWSED_IN_A_VIEW, PAIR_BROWSED_IN_A_VIEW)
BROWSING = (BROWSED, PAIR_BROWSED, *IN_A_VIEW)
FEWER = {SMALLER: 1_000, LARGER: 2_000}  # the images of the datasets whose versions are browsed
STOPPED = 30  # seconds after which a statement of theirs is stopped


def images_of(kind: str) -> dict[int, int]:
    return FEWER if kind in BROWSING else IMAGES


CELLS = [(state, kind) for kind in WITH_THE_DATASET for state in ANALYSED]
CELLS += [(state, kind) for kind in WITH_A_VERSION for state in PAIR_STATES]
cells = pytest.mark.parametrize(('state', 'kind'), CELLS)


# --- The runs, each made once ---


async def change_what_is_laid(database: Database, kind: str) -> None:
    for dataset_id in IMAGES:
        async with set_up(database) as connection:
            if kind == STATUS_CHANGED:
                await connection.execute(EVERY_SAMPLE_CHANGED, dataset_id)
            if kind in (SELECTED, BROWSED, BROWSED_IN_A_VIEW):
                await one_of_each(connection, dataset_id)
            if kind in IN_A_VIEW:
                view = {'name': 'corn', 'description': None, 'content': CORN, 'slug': 'corn', 'user_id': None}
                recorded = 'UPDATE dataset_versions SET saved_views = $2 WHERE id = $1'
                await connection.execute(recorded, await ours_of(database, dataset_id), [view])


async def made(template: str, state: str, kind: str) -> dict[int, Run]:
    runs: dict[int, Run] = {}
    settings = {**EXPLAINING, **({'statement_timeout': f'{STOPPED}s'} if kind in BROWSING else {})}
    with pytest.MonkeyPatch.context() as patched:
        async with (
            asyncio.timeout(LIMIT),
            new_database(template) as name,
            app_on(name, patched, **settings) as database,
        ):
            new: dict[int, int] = {}
            await change_what_is_laid(database, kind)
            if state in PAIR_STATES:
                new = await place_pair(database, state)
            else:
                await place(database, state)
                await require_state(database, state)
            for dataset_id, images in images_of(kind).items():
                if told(runs):
                    break
                asked = dataset_id, await ours_of(database, dataset_id), new.get(dataset_id, 0)
                before = await counted(database.pool)
                try:
                    runs[dataset_id] = await run(database, images * (1 + EACH), lambda: KINDS[kind].ask(*asked))
                except asyncpg.QueryCanceledError:
                    after = await counted(database.pool)
                    read = ' and '.join(f'{after[table][0] - before[table][0]:,} rows of {table}' for table in TABLES)
                    raise AssertionError(f'a statement was stopped after {STOPPED} s, {read} read') from None
                print(f'{state}; {kind}: {runs[dataset_id]}')
    return runs


@pytest.fixture(scope='module')
def laid_smaller() -> Iterator[str]:
    with asyncio.Runner() as runner:
        there = laid_out(FEWER)
        yield runner.run(there.__aenter__())
        runner.run(there.__aexit__(None, None, None))


Measured = Callable[[str, str], dict[int, Run]]


@pytest.fixture(scope='module')
def measured(laid, laid_smaller) -> Measured:
    """measured(state, kind): the runs by dataset, made once."""
    done: dict[tuple[str, str], Any] = {}

    def runs_of(state: str, kind: str) -> dict[int, Run]:
        if (state, kind) not in done:
            try:
                done[state, kind] = asyncio.run(made(laid_smaller if kind in BROWSING else laid, state, kind))
            except Exception as error:
                done[state, kind] = error
        found = done[state, kind]
        if isinstance(found, Exception):
            raise AssertionError(f'the run was not made: {type(found).__name__}: {found}') from found
        return found

    return runs_of


# --- Rule 1, for every statement that joins a version with anything ---


@cells
def test_3d_each_statement_reads_a_version_once_each_time_it_names_one(measured, state, kind):
    """Two versions compared are named once each, and each is read once."""
    assert not over(measured(state, kind), reads_the_version_too_often)


@cells
def test_3d_no_statement_goes_through_a_version_for_each_sample(measured, state, kind):
    assert not over(measured(state, kind), goes_through_too_much)


@cells
def test_3d_a_statement_that_reads_a_version_reads_the_datasets_samples_once(measured, state, kind):
    """And those of no other dataset. Two versions compared read none."""
    runs = measured(state, kind)
    assert not over(runs, reads_samples_too_often)
    if kind in WITH_A_VERSION:
        assert [done.read[SAMPLES] for done in runs.values()] == [0] * len(runs)


@pytest.mark.parametrize(('state', 'kind'), [cell for cell in CELLS if cell[1] != STATUS_CHANGED])
def test_3d_twice_the_objects_read_about_twice_as_much(measured, state, kind):
    runs = measured(state, kind)
    assert list(runs) == [SMALLER, LARGER], f'known at the smaller size already: {runs[SMALLER]}'
    for table in TABLES:
        smaller, larger = (done.read[table] for done in runs.values())
        assert larger <= 2.5 * smaller, f'{larger:,} rows of {table} read for {smaller:,} at half the size'


@pytest.mark.parametrize('state', list(ANALYSED))
def test_3d_the_status_stops_at_the_first_difference(measured, state):
    """Every sample differs from both versions, so whichever is looked at first is a difference. Of the two sides of the
    question one may be read whole, to look the other's rows up in it; the other is read as far as that first row. (A
    count of the differences reads both. How many samples the dataset has is asked before, by a statement that names no
    version; whose samples are read is the test's above.)"""
    for done in measured(state, STATUS_CHANGED).values():
        questions = [statement for statement in done.statements if statement.looks(VERSIONS)]
        assert len(questions) == 2  # one for each version of as many samples
        for question in questions:
            assert min(question.read.values()) <= done.held / 100, question.read


@cells
def test_3d_the_answers_are_right_in_every_state(measured, state, kind):
    for dataset_id, done in measured(state, kind).items():
        assert done.answer == KINDS[kind].right(dataset_id, images_of(kind)[dataset_id])
