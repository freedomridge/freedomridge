"""A revert writes the samples that differ from the version and no others, and the dataset is that version again, to the
letter: the columns themselves are compared, not only the comparison's word (routers/versions._restored_columns)."""

import asyncio
import os
import random

import pytest

from backend.routers import datasets, versions
from backend.tests import test_field_registry_postgres as registry_helpers

registry_database = registry_helpers.registry_database
USER = registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
LIMIT = 120  # seconds, only to end a test that would hang
# The samples of a version that are not to the letter as it has them.
OTHERWISE = """
    SELECT s.id FROM version_snapshots v JOIN samples s ON s.id = v.sample_id
     WHERE v.version_id = $1
       AND (s.metadata::text IS DISTINCT FROM v.metadata::text OR s.tags::text IS DISTINCT FROM v.tags::text
            OR s.filepath <> v.filepath OR s.media_type <> v.media_type OR s.heading IS DISTINCT FROM v.heading
            OR s.location::text IS DISTINCT FROM v.location::text
            OR to_jsonb(s.colors) IS DISTINCT FROM NULLIF(v.array_fields_snapshot->'colors', 'null'))"""
# Changes to one sample, by the column each is in. The last is equal in PostgreSQL's eyes and other in the text.
WRITTEN_OTHERWISE = 'the same number written otherwise'
EDITS = {
    'a value': ('metadata', """metadata || '{"score": 9}'"""),
    'a key added': ('metadata', """metadata || '{"extra": true}'"""),
    'a key removed': ('metadata', "metadata - 'score'"),
    'the tags': ('tags', "ARRAY['b', 'c']"),
    'the order of the tags': ('tags', "ARRAY['b', 'a']"),
    'no tags': ('tags', 'NULL'),
    'the path': ('filepath', "filepath || '.moved'"),
    'the kind': ('media_type', "CASE media_type WHEN 'image' THEN 'video' ELSE 'image' END"),
    'the heading': ('heading', '12.5'),
    'no heading': ('heading', 'NULL'),
    'the place': ('location', 'ST_SetSRID(ST_MakePoint(3, 4), 4326)'),
    'no place': ('location', 'NULL'),
    'a list field': ('colors', "ARRAY['green']"),
    'an empty list': ('colors', "'{}'"),
    'a list never set': ('colors', 'NULL'),
    WRITTEN_OTHERWISE: ('metadata', """metadata || '{"score": 1}'"""),
}


async def samples(database, count, apart=1):
    """Images with a number written 1.0, two tags, a place, a heading and a list; `apart` ids from one to the next."""
    await datasets.create_array_field(1, datasets.CreateArrayFieldRequest(field_name='colors'), user=USER)
    await database.execute(
        """INSERT INTO samples (id, dataset_id, filepath, media_type, metadata, tags, heading, location, colors)
           SELECT g * $2::int, 1, 's3://same/' || g, 'image', '{"score": 1.0, "name": "x"}', ARRAY['a', 'b'], 90,
                  ST_SetSRID(ST_MakePoint(1, 2), 4326), ARRAY['red', 'blue']
             FROM generate_series(1, $1::int) g""",
        count,
        apart,
    )


async def edit(database, name, sample_id):
    column, value = EDITS[name]
    await database.execute(f'UPDATE samples SET {column} = {value} WHERE id = $1', sample_id)


async def saved(name='before'):
    return (await versions.create_version(1, versions.CreateVersionRequest(name=name)))['id']


async def as_stored(database):
    """Where each sample's row lies (a row that is written moves), and its stamp."""
    rows = await database.fetch('SELECT id, ctid::text AS place, last_modified_at, modified_by_user_id FROM samples')
    return {row['id']: (row['place'], (row['last_modified_at'], row['modified_by_user_id'])) for row in rows}


@pytest.mark.parametrize('name', EDITS)
def test_an_edited_sample_is_the_versions_again_and_no_other_is_written(registry_database, name):
    async def scenario(database):
        await samples(database, 3)
        before = await saved()
        await edit(database, name, 2)
        assert [row['id'] for row in await database.fetch(OTHERWISE, before)] == [2]
        was = await as_stored(database)
        answer = await versions.revert_to_version(1, before, user=USER)
        assert await database.fetch(OTHERWISE, before) == []
        there = await versions.diff_current(1, before)
        assert (there['added'], there['removed'], there['modified'], there['unchanged']) == (0, 0, 0, 3)
        status = await versions.version_status(1)
        # The newest version that is the same: tags are compared as a set, so in another order the undo point is one.
        same = answer['auto_snapshot_id'] if name == 'the order of the tags' else before
        assert not status['has_changes'] and status['current_version']['id'] == same
        assert (answer['samples_reverted'], answer['samples_restored'], answer['samples_removed']) == (3, 0, 0)
        now = await as_stored(database)
        assert [one for one in now if now[one][0] != was[one][0]] == [2]
        # A row that holds the same values in another text is not stamped as modified.
        stamped = [one for one in now if now[one][1] != was[one][1]]
        assert stamped == ([] if name == WRITTEN_OTHERWISE else [2])
        assert not stamped or now[2][1][1] == USER['id']

    registry_database(scenario)


def test_each_column_a_revert_sets_has_an_edit_above():
    """The one list the update's SET and its condition are made from: a column put into it needs an edit here."""
    lists = versions._VersionLists({'colors'}, {'colors'}, ['colors'])
    for exact_geo in (True, False):
        assert set(versions._restored_columns(lists, exact_geo)) == {column for column, _ in EDITS.values()}


def test_a_version_that_recorded_no_places_and_kinds_leaves_them(registry_database):
    """One from before they were recorded: its NULL says nothing, so nothing is written for it."""

    async def scenario(database):
        await samples(database, 2)
        before = await saved()
        await database.execute(
            'UPDATE version_snapshots SET media_type = NULL, location = NULL, heading = NULL WHERE version_id = $1',
            before,
        )
        await database.execute('UPDATE dataset_versions SET snapshot_format = 1 WHERE id = $1', before)
        await edit(database, 'the tags', 2)
        kept = 'SELECT media_type, heading, location::text FROM samples ORDER BY id'
        held, was = await database.fetch(kept), await as_stored(database)
        await versions.revert_to_version(1, before, user=USER)
        now = await as_stored(database)
        assert await database.fetch(kept) == held
        assert [one for one in now if now[one] != was[one]] == [2]

    registry_database(scenario)


@pytest.mark.parametrize('seed', range(6))
def test_many_changes_at_once(registry_database, seed):
    async def scenario(database):
        chance = random.Random(seed)
        await samples(database, 60)
        before = await saved()
        edited = set(chance.sample(range(1, 61), 25))
        for sample_id in edited:
            await edit(database, chance.choice(list(EDITS)), sample_id)
        gone = set(chance.sample(range(1, 61), 5))
        await database.execute('DELETE FROM samples WHERE id = ANY($1::int[])', list(gone))
        was = await as_stored(database)
        answer = await versions.revert_to_version(
            1,
            before,
            restore_deleted=True,
            exact_membership=seed % 2 == 1,
            user=USER,
        )
        assert await database.fetch(OTHERWISE, before) == []
        assert (await versions.diff_current(1, before))['unchanged'] == 60
        assert (answer['samples_reverted'], answer['samples_restored']) == (55, 5)
        now = await as_stored(database)
        assert {one for one in was if now[one][0] != was[one][0]} == edited - gone

    registry_database(scenario)


def test_the_followers_log_names_the_samples_that_changed(registry_database):
    """Three samples, each in a block of its own (4,096 ids), one of them edited."""

    async def scenario(database):
        await samples(database, 3, apart=5000)
        await database.execute('UPDATE datasets SET followed = TRUE WHERE id = 1')
        before = await saved()
        await edit(database, 'the tags', 10_000)
        await database.execute('DELETE FROM sample_block_changes')
        await versions.revert_to_version(1, before, user=USER)
        logged = await database.fetch('SELECT DISTINCT block_id FROM sample_block_changes WHERE dataset_id = 1')
        assert [row['block_id'] for row in logged] == [2]

    registry_database(scenario)


# --- A writer that takes no gate (a script, psql) beside a revert ---


@pytest.mark.parametrize('exact', [False, True])
@pytest.mark.parametrize('written', [1, 2], ids=['a row the revert leaves', 'a row the revert writes'])
def test_a_script_that_writes_during_a_revert_ends_as_one_that_writes_after_it(
    registry_database,
    monkeypatch,
    written,
    exact,
):
    """A change to a row the revert leaves ends as one made right after the revert, for the undo as well. One to a row
    it writes makes it run again, and it takes the change back as any from before it."""

    async def scenario(database):
        ends = []
        original = versions._refuse_unindexable
        tries: list[int] = []
        for during in (True, False):
            await database.execute('DELETE FROM dataset_versions')
            await database.execute('DELETE FROM samples')
            await samples(database, 3)
            before = await saved()
            await edit(database, 'the tags', 2)
            tries.clear()
            reached, release = asyncio.Event(), asyncio.Event()

            async def standing(*args):
                """The revert has fixed what it sees: _refuse_unindexable is asked once in each try."""
                tries.append(1)
                if not reached.is_set():
                    reached.set()
                    await release.wait()
                return await original(*args)

            monkeypatch.setattr(versions, '_refuse_unindexable', standing)
            reverting = asyncio.create_task(
                versions.revert_to_version(1, before, exact_membership=exact, user=USER),
            )
            writes = "UPDATE samples SET metadata = metadata || '{\"script\": 1}' WHERE id = $1"
            async with asyncio.timeout(LIMIT):
                await reached.wait()
                if during:
                    await database.execute(writes, written)
                release.set()
                answer = await reverting
                if not during:
                    await database.execute(writes, written)
            assert len(tries) == (2 if during and written == 2 else 1)
            state = 'SELECT id, metadata::text, tags FROM samples ORDER BY id'
            after = [tuple(row) for row in await database.fetch(state)]
            await versions.revert_to_version(1, answer['auto_snapshot_id'], exact_membership=True, user=USER)
            ends.append((after, [tuple(row) for row in await database.fetch(state)]))
        if written == 1:
            assert ends[0] == ends[1]
        else:  # The second try sees the script's write and takes it back; its automatic snapshot has it.
            reverted, undone = ends[0]
            assert '"script"' not in reverted[1][1] and '"script"' in undone[1][1]

    registry_database(scenario)
