"""A revert beside somebody else's write: a script's to a sample, a person's new view, and another dataset's revert.
Written from the piece's contract (its rules 6 and 7, and should 2 of its 3c) and from what the release before does, not
from the change.

Nothing is timed. A revert is stopped at a row of its own that a trigger of the test's holds (its automatic snapshot's,
which it writes after its transaction has fixed what it sees), the other write is made and committed while it stands
there, and it goes on. The triggers count a revert's tries in a sequence, which a rollback does not take back. The API
with real tokens, the held revert and the small dataset (a, b and c in the version; since then a edited, b deleted and d
added) are those of test_revert_sees_the_upload_spec.py."""

import asyncio
import os
from collections.abc import Callable, Iterator
from typing import Any, NamedTuple

import asyncpg
import pytest

from backend.routers import versions
from backend.tests import test_regions_spec, test_upgrade_paths
from backend.tests import test_revert_sees_the_upload_spec as upload_spec
from backend.tests.test_access_rule_spec import ADMIN
from backend.tests.test_field_registry_postgres import USER
from backend.tests.test_regions_spec import Regions, post
from backend.tests.test_revert_reads_by_rows_spec import (
    ANALYSED,
    LARGER,
    LIMIT,
    SMALLER,
    app_on,
    dsn_of,
    laid_out,
    new_database,
    place,
    set_up,
)
from backend.tests.test_revert_sees_the_upload_spec import (
    A,
    B,
    C,
    D,
    asking,
    ended,
    live,
    names,
    ok,
    placed,
    recorded,
    until,
)
from backend.tests.test_write_keeps_type_spec import add

database = test_upgrade_paths.database
regions_world = test_regions_spec.regions_world
world = upload_spec.world
pytestmark = pytest.mark.skipif(
    not (os.getenv('FRIDGE_TEST_POSTGRES_DSN') and os.getenv('FRIDGE_TEST_POSTGRES_CONTAINER')),
    reason='Requires disposable PostgreSQL',
)

kinds = pytest.mark.parametrize('kind', ['exact', 'keeping-newer-samples'])
PATH_WORDS = 'A sample filepath conflicts with the snapshot; restore was rolled back'
VIEW_WORDS = 'Rename or delete the private ones, then restore again'


def counts(answer: dict[str, Any]) -> tuple[int, int, int]:
    return answer['samples_reverted'], answer['samples_restored'], answer['samples_removed']


# --- Rule 6: a conflict is a change to a row the revert writes ---

BY_A_SCRIPT = """UPDATE samples SET metadata = metadata || '{"note": "by a script"}' WHERE id = $1"""


@kinds
@pytest.mark.parametrize('whose', ['the revert', 'the undo'])
def test_6_a_write_to_a_row_the_revert_does_not_write_ends_the_same_during_it_and_after_it(world, whose, kind):
    """c is as the version has it, so neither the revert nor its undo has anything to write there. A script writes it
    without the gate, once while the revert (or the undo) stands in its transaction, and once right after it: the
    dataset, the automatic snapshot and the answer are the same, and c has what the script wrote."""
    found: dict[str, Any] = {}

    async def scenario(r: Regions, when: str) -> None:
        d = await upload_spec.dataset(r)
        target = d.saved
        if whose == 'the undo':
            async with asking() as ask:
                target = (await ok(ask(upload_spec.revert(r, d, d.saved, kind))))['auto_snapshot_id']
        stops = (1,) if when == 'during' else ()
        async with asking() as ask, upload_spec.session(r) as script, placed(r, stops=stops) as run:
            reverting = ask(upload_spec.revert(r, d, target, kind))
            if when == 'during':
                await run.stopped(1, reverting)
                await script.execute(BY_A_SCRIPT, d.ids[C])
                await run.let_go(1)
            answer = await ok(reverting)
            if when == 'after':
                await script.execute(BY_A_SCRIPT, d.ids[C])
            samples = await live(r.database, d)
            found[when] = {
                "c's metadata": samples[d.ids[C]][3],
                'the samples': samples,
                'the automatic snapshot': await recorded(r, answer['auto_snapshot_id']),
                'reverted, restored and removed': counts(answer),
                'tries': await run.runs(),
            }

    for when in ('after', 'during'):
        world(lambda r: scenario(r, when))
    assert 'by a script' in found['after']["c's metadata"]
    assert found['during'] == found['after']


@kinds
def test_6_a_write_to_a_row_the_revert_writes_is_a_conflict_and_the_revert_is_tried_again(world, kind):
    """a was edited since the version. The second try sees what the script wrote: it is in the automatic snapshot, and
    the dataset is the version's."""

    async def scenario(r: Regions) -> None:
        d = await upload_spec.dataset(r)
        async with asking() as ask, upload_spec.session(r) as script, placed(r, stops=(1,)) as run:
            reverting = ask(upload_spec.revert(r, d, d.saved, kind))
            await run.stopped(1, reverting)
            await script.execute(BY_A_SCRIPT, d.ids[A])
            await run.let_go(1)
            answer = await ok(reverting)
            assert await run.runs() == 2
        saved, after = await recorded(r, d.saved), await live(r.database, d)
        assert after[d.ids[A]] == saved[d.ids[A]]
        assert 'by a script' in (await recorded(r, answer['auto_snapshot_id']))[d.ids[A]][3]

    world(scenario)


# --- Rule 7: a view made during the revert ---


def shows(score: int) -> dict[str, Any]:
    return {'viewStages': [{'type': 'filter', 'filter': {'field': 'score', 'operator': '=', 'value': score}}]}


async def save_view(r: Regions, d: upload_spec.Dataset, name: str, score: int, public: bool) -> int:
    body = {'name': name, 'content': shows(score), 'is_public': public}
    made = await post(r, f'/api/datasets/{d.id}/views', body)
    assert made.status_code == 200, made.text
    return made.json()['id']


async def with_a_view_deleted_since(r: Regions, d: upload_spec.Dataset) -> int:
    """A version that has a public view, `evaluation`, which the dataset has no more."""
    view = await save_view(r, d, 'evaluation', 1, True)
    version = await post(r, f'/api/datasets/{d.id}/versions', {'name': 'with the view'})
    assert version.status_code == 200, version.text
    deleted = await r.call(ADMIN, 'DELETE', f'/api/views/{view}')
    assert deleted.status_code == 200, deleted.text
    return version.json()['id']


async def views(r: Regions, d: upload_spec.Dataset) -> list[tuple[str, bool, Any]]:
    sql = 'SELECT name, is_public, content FROM views WHERE dataset_id = $1 ORDER BY name'
    return [tuple(row) for row in await r.database.fetch(sql, d.id)]


@kinds
def test_7_a_public_view_made_during_the_revert_under_a_name_it_brings_back_gets_the_versions_filters(world, kind):
    """As one that was there from the beginning does. The revert is tried again, and its second try sees the view."""

    async def scenario(r: Regions) -> None:
        d = await upload_spec.dataset(r)
        version = await with_a_view_deleted_since(r, d)
        async with asking() as ask, placed(r, stops=(1,)) as run:
            reverting = ask(upload_spec.revert(r, d, version, kind))
            await run.stopped(1, reverting)
            await save_view(r, d, 'evaluation', 5, True)
            await run.let_go(1)
            status, text = await ended(reverting)
            assert status == 200, (status, text)
            assert (reverting.result().json()['views_restored'], await run.runs()) == (1, 2)
        assert await views(r, d) == [('evaluation', True, shows(1))]

    world(scenario)


@kinds
def test_7_a_private_view_made_during_the_revert_under_such_a_name_stops_it_in_the_right_words(world, kind):
    async def scenario(r: Regions) -> None:
        d = await upload_spec.dataset(r)
        version = await with_a_view_deleted_since(r, d)
        async with asking() as ask, placed(r, stops=(1,)) as run:
            reverting = ask(upload_spec.revert(r, d, version, kind))
            await run.stopped(1, reverting)
            await save_view(r, d, 'evaluation', 5, False)
            before = await upload_spec.whole(r.database, d)
            await run.let_go(1)
            status, text = await ended(reverting)
            assert status == 409 and VIEW_WORDS in text and "['evaluation']" in text, (status, text)
            assert await run.runs() == 2
        assert await upload_spec.whole(r.database, d) == before

    world(scenario)


@kinds
def test_7_a_view_made_during_the_revert_under_another_name_stays_and_the_revert_runs_once(world, kind):
    async def scenario(r: Regions) -> None:
        d = await upload_spec.dataset(r)
        version = await with_a_view_deleted_since(r, d)
        async with asking() as ask, placed(r, stops=(1,)) as run:
            reverting = ask(upload_spec.revert(r, d, version, kind))
            await run.stopped(1, reverting)
            await save_view(r, d, 'another', 5, True)
            await run.let_go(1)
            await ok(reverting)
            assert await run.runs() == 1
        assert await views(r, d) == [('another', True, shows(5)), ('evaluation', True, shows(1))]

    world(scenario)


@pytest.mark.parametrize('when', ['before', 'during'])
def test_7_a_path_that_is_taken_keeps_its_refusal_and_its_words_and_is_not_tried_again(world, when):
    """Before: c was given another path, and a new sample has its old one; a revert that keeps newer samples can't give
    it back. During: b was deleted, and as the exact revert that brings it back stands in its transaction, a script
    writes a sample at its path."""

    async def scenario(r: Regions) -> None:
        d = await upload_spec.dataset(r)
        if when == 'before':
            await r.database.execute("UPDATE samples SET filepath = 'moved.jpg' WHERE id = $1", d.ids[C])
            again = await add(r, d.id, {C: {}})
            assert again.status_code == 200, again.text
        during = when == 'during'
        async with asking() as ask, placed(r, stops=(1,) if during else ()) as run:
            reverting = ask(upload_spec.revert(r, d, d.saved, 'exact' if during else 'keeping-newer-samples'))
            if during:
                await run.stopped(1, reverting)
                write = "INSERT INTO samples (dataset_id, filepath, media_type) VALUES ($1, $2, 'image')"
                await r.database.execute(write, d.id, B)
                await run.let_go(1)
            status, text = await ended(reverting)
            assert status == 409 and PATH_WORDS in text, (status, text)
            assert await run.runs() == 1
        after = await live(r.database, d)
        assert names(after) == ([A, B, C, D] if during else [A, C, D, 'moved.jpg'])
        assert 'edited since' in after[d.ids[A]][3]

    world(scenario)


# --- 3c, should 2: two reverts at once, of two datasets ---

HOLD = 5051  # this file's own: (HOLD, n) holds the revert of dataset n
BEGUN, ENDING = 'as it has begun', 'as it has written its samples'
# Where a revert stands: at its automatic snapshot's row, or at its last word to the statistics of the dataset.
HELD_AT = {
    BEGUN: 'BEFORE INSERT ON dataset_versions FOR EACH ROW',
    ENDING: 'BEFORE UPDATE OF stats_full_requests ON datasets FOR EACH ROW',
}
COUNT_AND_HOLD = f"""
    CREATE FUNCTION spec_count() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN PERFORM nextval('spec_tries_' || NEW.dataset_id); RETURN NEW; END $$;
    CREATE FUNCTION spec_hold() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        PERFORM pg_advisory_xact_lock_shared({HOLD}, (to_jsonb(NEW)->>TG_ARGV[0])::int);
        RETURN NEW;
    END $$;
    CREATE TRIGGER spec_a_count BEFORE INSERT ON dataset_versions FOR EACH ROW EXECUTE FUNCTION spec_count();"""
WAITS = """
    SELECT EXISTS (SELECT 1 FROM pg_locks
                    WHERE locktype = 'advisory' AND classid = $1 AND objid = $2 AND NOT granted
                      AND database = (SELECT oid FROM pg_database WHERE datname = current_database()))"""
SINCE = """
    WITH gone AS (DELETE FROM samples WHERE id = (SELECT max(id) FROM samples WHERE dataset_id = $1))
    UPDATE samples SET metadata = metadata || '{"score": 7}'
     WHERE id = (SELECT min(id) FROM samples WHERE dataset_id = $1)"""
# What a serializable transaction has read of the two tables, marked as the whole table and not by row or page.
MARKED = """
    SELECT DISTINCT relation::regclass::text AS marked FROM pg_locks
     WHERE mode = 'SIReadLock' AND page IS NULL AND tuple IS NULL
       AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
       AND relation IN ('samples'::regclass, 'version_snapshots'::regclass)"""


class AtOnce(NamedTuple):
    tries: dict[int, int]  # by dataset
    marked: set[str]  # the tables either revert had marked whole when the held one was let go


async def at_once(template: str, state: str, choices: dict[str, bool], moment: str) -> AtOnce:
    """Two reverts: one held at the moment, the other made from its beginning to its end while it stands there, and
    then the first let go. Both must go through."""
    with pytest.MonkeyPatch.context() as patched:
        async with asyncio.timeout(LIMIT), new_database(template) as called, app_on(called, patched) as database:
            ours = {}
            for number in (SMALLER, LARGER):
                async with set_up(database) as connection:
                    await connection.execute(SINCE, number)
                await database.execute(f'CREATE SEQUENCE spec_tries_{number}')
                named = "SELECT id FROM dataset_versions WHERE dataset_id = $1 AND name = 'ours'"
                ours[number] = await database.fetchval(named, number)
            await place(database, state)
            await database.execute(COUNT_AND_HOLD)
            column = 'id' if moment == ENDING else 'dataset_id'
            await database.execute(f"CREATE TRIGGER spec_hold {HELD_AT[moment]} EXECUTE FUNCTION spec_hold('{column}')")
            holder = await asyncpg.connect(dsn_of(called))
            try:
                await holder.execute('SELECT pg_advisory_lock($1, $2)', HOLD, LARGER)
                async with asking() as ask:
                    held = ask(versions.revert_to_version(LARGER, ours[LARGER], user=USER, **choices))
                    await until('the revert held', lambda: holder.fetchval(WAITS, HOLD, LARGER), held)
                    await versions.revert_to_version(SMALLER, ours[SMALLER], user=USER, **choices)
                    marked = {row['marked'] for row in await holder.fetch(MARKED)}
                    await holder.execute('SELECT pg_advisory_unlock($1, $2)', HOLD, LARGER)
                    await held
            finally:
                await holder.close()
            counted = 'SELECT last_value FROM spec_tries_{}'
            tries = {number: await database.fetchval(counted.format(number)) for number in (SMALLER, LARGER)}
            return AtOnce(tries, marked)


@pytest.fixture(scope='module')
def pairs() -> Iterator[Callable[[str, str, str], AtOnce]]:
    """pairs(state, kind, moment): the two reverts, made once, of two datasets of 60 images and 120 objects each, beside
    the large one and 2,000 empty ones. So small, because a transaction that has read more than some thirty pages of a
    table marks the whole of it in any case (max_pred_locks_per_relation)."""
    done: dict[tuple[str, str, str], AtOnce] = {}
    with asyncio.Runner() as runner:
        there = laid_out({SMALLER: 60, LARGER: 60}, others=2_000)
        template = runner.run(there.__aenter__())

        def of(state: str, kind: str, moment: str) -> AtOnce:
            if (state, kind, moment) not in done:
                choices = {'exact_membership': True} if kind == 'exact' else {}
                done[state, kind, moment] = asyncio.run(at_once(template, state, choices, moment))
                print(f'{state}; {kind}; {moment}: {done[state, kind, moment]}')
            return done[state, kind, moment]

        yield of
        runner.run(there.__aexit__(None, None, None))


cells = [
    pytest.mark.parametrize('moment', [BEGUN, ENDING]),
    pytest.mark.parametrize('kind', ['exact', 'keeping']),
    pytest.mark.parametrize('state', list(ANALYSED)),
]


def every_cell(test):
    for cell in cells:
        test = cell(test)
    return test


@every_cell
def test_3c_two_reverts_at_once_of_two_datasets_both_go_through_with_no_more_tries(pairs, state, kind, moment):
    """The release before needs two tries for the one that was held, in every cell: each revert reads the whole table of
    datasets (to learn whether any is followed) and writes its own row there, so any two that overlap are a conflict."""
    found = pairs(state, kind, moment)
    assert found.tries[SMALLER] == 1 and found.tries[LARGER] <= 2, found


@every_cell
def test_3c_a_revert_marks_neither_table_as_read_from_end_to_end(pairs, state, kind, moment):
    """What the tries can't tell: a statement that reads one of the two tables from end to end marks the whole of it,
    and every other dataset's revert, which writes there, is a conflict for it."""
    assert pairs(state, kind, moment).marked == set()
