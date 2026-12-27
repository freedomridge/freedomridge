"""What an exact revert reads does not depend on the dataset beside it. Written from the piece's contract (its rule 1
and the ceiling on the whole of a revert) and from what the release before reads, not from the change.

An exact revert asks two things more than others: which objects lose an image, and which samples go. For both the
planner guesses from what it knows of every dataset's objects at once, so the same writing can be planned well beside
one dataset and badly beside another, and it may show in the rows a step of the plan goes through and not in the rows
read. (With the dataset analysed and the version not, the release before reads 16 million rows of the version for the
objects that lose an image beside a dataset without objects, and 20,000 beside one with; and its delete, beside either,
reads a version of 12,000 rows once and goes through 72 million.)

THE NEIGHBOURS. A large dataset of 85,000 samples with a version of its own, always known to the statistics:
- WITHOUT_OBJECTS: images alone;
- WITH_OBJECTS: 28,000 images with two objects each, as the measured dataset has, and 1,000 without.
The measured dataset is the only other one: each size has a database of its own.

Otherwise as test_revert_reads_by_rows_spec.py, whose states, sizes, instruments and ceilings these are."""

import asyncio
import os
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from backend.database import Database
from backend.tests.test_revert_reads_by_rows_spec import (
    ANALYSED,
    BY_LOT,
    EACH,
    EXPLAINING,
    FIRST_ID,
    GONE,
    IMAGES,
    LARGER,
    LAY_IMAGES,
    LAY_OBJECTS,
    LIMIT,
    MORE,
    SMALLER,
    TABLES,
    Run,
    app_on,
    goes_through_too_much,
    laid_out,
    new_database,
    over,
    place,
    reads_samples_too_often,
    reads_the_version_too_often,
    require_state,
    revert,
    run,
    set_up,
    told,
)

pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)

WITHOUT_OBJECTS = 'beside one without objects'
WITH_OBJECTS = 'beside one with objects'
NEIGHBOURS = {WITHOUT_OBJECTS: (0, 1, 85_000), WITH_OBJECTS: (28_000, 2, 1_000)}
ONE_DELETED = 'one object deleted'
AS_MANY_ADDED = 'as many samples added'
SINCE = (ONE_DELETED, AS_MANY_ADDED)


async def change(database: Database, dataset_id: int, images: int, since: str) -> None:
    async with set_up(database) as connection:
        if since == ONE_DELETED:
            await connection.execute(GONE, dataset_id)
            return
        first, first_object = FIRST_ID[dataset_id] + 700_000, FIRST_ID[dataset_id] + 800_000
        await connection.execute(LAY_IMAGES, dataset_id, first, images)
        await connection.execute(LAY_OBJECTS, dataset_id, first, images, first_object, EACH)


async def made(template: str, dataset_id: int, state: str, since: str) -> Run:
    images = IMAGES[dataset_id]
    held = images * (1 + EACH)
    with pytest.MonkeyPatch.context() as patched:
        async with (
            asyncio.timeout(LIMIT),
            new_database(template) as name,
            app_on(name, patched, **EXPLAINING) as database,
        ):
            await change(database, dataset_id, images, since)
            await place(database, state)
            await require_state(database, state)
            ours = await database.fetchval("SELECT id FROM dataset_versions WHERE name = 'ours'")
            exact = revert(exact_membership=True)
            there = held * 2 if since == AS_MANY_ADDED else held
            return await run(database, held, lambda: exact(dataset_id, ours), there)


Measured = Callable[[str, str, str], dict[int, Run]]


@pytest.fixture(scope='module')
def measured() -> Iterator[Measured]:
    """measured(neighbour, state, since): the reverts, by dataset, each made once. A database is laid for each neighbour
    and size when it is first asked for."""
    done: dict[tuple[str, str, str], Any] = {}
    laid: dict[tuple[str, int], Any] = {}
    with asyncio.Runner() as runner:

        def template(neighbour: str, dataset_id: int) -> str:
            if (neighbour, dataset_id) not in laid:
                there = laid_out({dataset_id: IMAGES[dataset_id]}, large=NEIGHBOURS[neighbour])
                laid[neighbour, dataset_id] = there, runner.run(there.__aenter__())
            return laid[neighbour, dataset_id][1]

        def runs_of(neighbour: str, state: str, since: str) -> dict[int, Run]:
            asked = neighbour, state, since
            if asked not in done:
                runs: dict[int, Run] = {}
                try:
                    for dataset_id in IMAGES:
                        if not told(runs):
                            name = template(neighbour, dataset_id)
                            runs[dataset_id] = asyncio.run(made(name, dataset_id, state, since))
                            print(f'{neighbour}; {state}; {since}: {runs[dataset_id]}')
                    done[asked] = runs
                except Exception as error:
                    done[asked] = error
            found = done[asked]
            if isinstance(found, Exception):
                raise AssertionError(f'the run was not made: {type(found).__name__}: {found}') from found
            return found

        yield runs_of
        for there, _ in laid.values():
            runner.run(there.__aexit__(None, None, None))


def every_cell(test):
    for name, values in (('since', SINCE), ('state', list(ANALYSED)), ('neighbour', list(NEIGHBOURS))):
        test = pytest.mark.parametrize(name, values)(test)
    return test


@every_cell
def test_1_each_statement_reads_the_version_once_each_time_it_names_it(measured, neighbour, state, since):
    assert not over(measured(neighbour, state, since), reads_the_version_too_often)


@every_cell
def test_1_no_statement_goes_through_the_version_for_each_sample(measured, neighbour, state, since):
    assert not over(measured(neighbour, state, since), goes_through_too_much)


@every_cell
def test_1_a_statement_that_reads_the_version_reads_the_datasets_samples_once(measured, neighbour, state, since):
    assert not over(measured(neighbour, state, since), reads_samples_too_often)


@every_cell
def test_1_twice_the_objects_read_about_twice_as_much(measured, neighbour, state, since):
    runs = measured(neighbour, state, since)
    assert list(runs) == list(IMAGES), f'known at the smaller size already: {runs[SMALLER]}'
    for table in TABLES:
        smaller, larger = (runs[dataset_id].read[table] for dataset_id in IMAGES)
        assert larger <= 2.5 * smaller, f'{larger:,} rows of {table} read for {smaller:,} at half the size'


# As MAIN_READS of test_revert_reads_by_rows_spec.py: what the release before reads once the statistics have seen both,
# with the version read twice, and not once and looked up, for the objects that lose an image.
# (It then reads every dataset's samples to bring the one object back, or to find that none is to come: that is for
# test_1_a_statement_that_reads_the_version_reads_the_datasets_samples_once to refuse.)
MAIN_READS = {
    (WITHOUT_OBJECTS, ONE_DELETED): {SMALLER: (72_000, 173_004), LARGER: (144_000, 261_004)},
    (WITH_OBJECTS, ONE_DELETED): {SMALLER: (72_000, 173_004), LARGER: (144_000, 269_004)},
    (WITHOUT_OBJECTS, AS_MANY_ADDED): {SMALLER: (72_000, 209_004), LARGER: (144_000, 333_004)},
    (WITH_OBJECTS, AS_MANY_ADDED): {SMALLER: (72_000, 209_004), LARGER: (144_000, 349_004)},
}


@every_cell
def test_3c_the_whole_reads_no_more_than_it_did_analysed_and_once_the_version(measured, neighbour, state, since):
    for dataset_id, done in measured(neighbour, state, since).items():
        for table, before in zip(TABLES, MAIN_READS[neighbour, since][dataset_id]):
            most = BY_LOT * before + MORE[table] * done.held
            assert done.read[table] <= most, (
                f'{IMAGES[dataset_id] * EACH:,} objects: {done.read[table]:,} rows of {table} read, at most {most:,.0f}'
            )


@every_cell
def test_2_a_revert_writes_as_many_rows_as_differ(measured, neighbour, state, since):
    """The one object, which comes back; or none, where the samples added since go."""
    for done in measured(neighbour, state, since).values():
        differ = 1 if since == ONE_DELETED else 0
        assert done.written == differ, f'{done.written:,} rows of samples written, where {differ} differ'


@every_cell
def test_4_the_answer_counts_as_before(measured, neighbour, state, since):
    for done in measured(neighbour, state, since).values():
        counts = tuple(done.answer[f'samples_{what}'] for what in ('reverted', 'restored', 'removed'))
        assert counts == ((done.held - 1, 1, 0) if since == ONE_DELETED else (done.held, 0, done.held))
