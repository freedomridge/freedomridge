"""The parent key names an object's image by its id alone (0050): what the look-ups by id still answer, what the key no
longer refuses and how that is found, and the migration on a database the release before left. What each statement reads
is in test_object_image_by_id_rows_build.py."""

import asyncio
import inspect
import json
import os
import re
import subprocess
from urllib.parse import urlparse

import asyncpg
import pytest
from fastapi import HTTPException

from backend import follower_sync, index_advisor
from backend.routers import datasets, versions
from backend.tests import test_bulk_jobs, test_upgrade_paths
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_bulk_decided_once_build import ask
from backend.tests.test_upgrade_paths import ROOT

registry_database = registry_helpers.registry_database
database = test_upgrade_paths.database
USER = registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
UPGRADING = ROOT / 'docs/UPGRADING.md'
SHOWCASE = ROOT / 'docs/OPEN_IMAGES_SHOWCASE.md'

# Images 1, 2 and 3 of dataset 1, image 4 of dataset 2, and what an object of dataset 1 says its image is, by the
# object's id, with what its column must then hold.
IMAGES = """INSERT INTO samples (id, dataset_id, filepath, media_type, metadata) VALUES
    (1, 1, 'i1', 'image', '{}'), (2, 1, 'i2', 'image', '{}'),
    (3, 1, 'i3', 'video', '{}'), (4, 2, 'i4', 'image', '{}')"""
NAMED = {
    11: (1, 1),
    12: ('0002', 2),
    13: (3, 3),  # any sample that is no object
    14: (4, None),  # another dataset's
    15: (11, None),  # an object
    16: (99, None),
    17: (0, None),
    18: ('9999999999', None),  # longer than an id gets
    19: ('99999999999', None),
    20: ('abc', None),
    21: (-1, None),
    22: (1.5, None),
    23: (None, None),
    24: ([1], None),
}


async def place(database):
    await database.execute(IMAGES)
    await database.execute(
        """INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
           SELECT id, 1, 'o' || id, 'object', jsonb_build_object('parent_id', named::jsonb)
             FROM unnest($1::int[], $2::text[]) t(id, named)""",
        list(NAMED),
        [json.dumps(named) for named, _ in NAMED.values()],
    )
    await database.execute("INSERT INTO samples (id, dataset_id, filepath, media_type) VALUES (25, 1, 'o25', 'object')")


async def links(database, *sample_ids):
    found = dict(await database.fetch('SELECT id, parent_id FROM samples WHERE id = ANY($1::int[])', sample_ids))
    return [found.get(sample_id, 'gone') for sample_id in sample_ids]


async def past_the_triggers(database, statement, *args):
    async with database.pool.acquire() as connection, connection.transaction():
        await connection.execute('ALTER TABLE samples DISABLE TRIGGER USER')
        await connection.execute(statement, *args)
        await connection.execute('ALTER TABLE samples ENABLE TRIGGER USER')


RIGHT = [image for _, image in NAMED.values()]


@pytest.mark.parametrize('only_unlinked', [True, False])
def test_the_linking_answers_as_the_trigger_does(registry_database, only_unlinked):
    """Every link taken away, and every link pointing elsewhere: an object is linked to the image it names where there
    is one, in its own dataset, and counted. A link to what it does not name stays where its image is not there, as it
    did: the linking takes none away."""

    async def scenario(database):
        await place(database)
        assert await links(database, *NAMED) == RIGHT
        link = 'SELECT link_objects(1, $1)'
        assert await database.fetchval(link, only_unlinked) == 0
        await past_the_triggers(database, 'UPDATE samples SET parent_id = NULL')
        assert await database.fetchval(link, only_unlinked) == 3
        assert await links(database, *NAMED, 25) == [*RIGHT, None]

        await past_the_triggers(database, "UPDATE samples SET parent_id = 2 WHERE media_type = 'object'")
        assert await database.fetchval(link, only_unlinked) == (0 if only_unlinked else 2)
        elsewhere = [image or 2 for image in RIGHT]
        assert await links(database, *NAMED, 25) == ([2] * 15 if only_unlinked else [*elsewhere, 2])

    registry_database(scenario)


def test_the_linking_writes_what_an_object_says_when_its_write_is_done(registry_database):
    """An object another session is changing is written as that session leaves it, or left alone."""

    async def scenario(database):
        await place(database)
        await past_the_triggers(database, 'UPDATE samples SET parent_id = NULL')
        async with database.pool.acquire() as changing, database.pool.acquire() as linking:
            begun = changing.transaction()
            await begun.start()
            await changing.execute("""UPDATE samples SET metadata = '{"parent_id": 3}' WHERE id = 11""")
            await changing.execute("""UPDATE samples SET metadata = '{"parent_id": "x"}' WHERE id = 12""")
            pid = await linking.fetchval('SELECT pg_backend_pid()')
            linked = asyncio.create_task(linking.fetchval('SELECT link_objects(1, TRUE)'))
            async with asyncio.timeout(60):  # only a ceiling: it ends when the linking waits for the object's row
                while not await changing.fetchval('SELECT cardinality(pg_blocking_pids($1)) > 0', pid):
                    assert not linked.done(), linked.result()
                    await asyncio.sleep(0.01)
            await begun.commit()
            assert await linked == 1  # object 13; 11 has the image its own write gave it, 12 names none
        assert await links(database, 11, 12, 13) == [3, None, 3]

    registry_database(scenario)


# --- What the key no longer refuses ---


def documented(path, heading=''):
    """The SQL blocks of a document's section."""
    text = path.read_text()
    if heading:
        text = text[text.index(heading) :].split('\n## ')[0]
    return re.findall(r'```sql\n(.*?)```', text, re.S)


def test_a_link_written_past_the_triggers_may_name_another_dataset_and_is_found_and_mended(registry_database):
    async def scenario(database):
        await place(database)
        find, mend = documented(UPGRADING, "## An object's image by its id alone")
        if SHOWCASE.exists():  # not every copy of the repository has this document; the guide's is what is run
            (in_the_showcase,) = [text for text in documented(SHOWCASE) if 'object.parent_id' in text]
            assert in_the_showcase.split() == find.split()
        assert await database.fetchval(find) == 0
        with pytest.raises(asyncpg.ForeignKeyViolationError):  # an image has to be there, all the same
            await past_the_triggers(database, 'UPDATE samples SET parent_id = 99 WHERE id = 11')
        await past_the_triggers(database, 'UPDATE samples SET parent_id = 4 WHERE id = 11')
        await past_the_triggers(database, 'UPDATE samples SET parent_id = 12 WHERE id = 13')
        await past_the_triggers(database, 'UPDATE samples SET parent_id = 4 WHERE id = 20')
        await past_the_triggers(database, 'UPDATE samples SET parent_id = 1 WHERE id = 3')  # no object itself
        assert await database.fetchval(find) == 4
        assert await database.execute(mend) == 'UPDATE 4'
        assert await database.fetchval(find) == 0
        assert await links(database, *NAMED, 3) == [*RIGHT, None]

        await past_the_triggers(database, 'UPDATE samples SET parent_id = 4 WHERE id IN (3, 11)')
        await database.execute('DELETE FROM samples WHERE id = 4')  # dataset 2's, and with it both of dataset 1's
        assert await links(database, 3, 11, 12) == ['gone', 'gone', 2]

    registry_database(scenario)


def test_an_image_moved_to_another_dataset_goes_and_its_objects_lose_it(registry_database):
    async def scenario(database):
        await place(database)
        await database.execute(
            """INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
               VALUES (31, 2, 'there', 'object', '{"parent_id": 1}')""",
        )
        assert await links(database, 11, 31) == [1, None]
        await database.execute('UPDATE samples SET dataset_id = 2 WHERE id = 1')
        assert await links(database, 11, 12, 31) == [None, 2, 1]
        await database.execute('UPDATE samples SET dataset_id = 1 WHERE id = 1')
        assert await links(database, 11, 12, 31) == [1, 2, None]

    registry_database(scenario)


# --- The two statements written to do without the index on (dataset_id, parent_id) ---


async def undone(connection, statement, *args):
    """What the statement returns, in order, with nothing left of it."""
    transaction = connection.transaction()
    await transaction.start()
    rows = await connection.fetch(statement, *args)
    await transaction.rollback()
    return sorted(tuple(row) for row in rows)


def test_a_revert_takes_the_objects_that_stay_from_the_images_it_deletes(registry_database):
    """By its statement's own text, given the ids of the samples added since the version. Beside the one object that
    stays and has such an image: one added since, which goes itself, and two that only a link written past the triggers
    gives such an image, one no object and one of another dataset. Each of the three is left out by a condition of its
    own, shown by asking without it. The kind is there for that alone: the statement finds the objects by their image,
    and needs no index of a dataset's objects as it did when it named no image."""

    async def scenario(database):
        await place(database)
        await database.execute(
            """INSERT INTO samples (id, dataset_id, filepath, media_type, metadata) VALUES
               (99, 1, 'the image 16 waited for', 'image', '{}'), (98, 1, 'later', 'object', '{"parent_id": 99}'),
               (41, 2, 'theirs', 'object', '{}')""",
        )
        await past_the_triggers(database, 'UPDATE samples SET parent_id = 99 WHERE id IN (3, 41)')
        assert await links(database, 11, 16, 20, 98, 3, 41) == [1, 99, None, 99, 99, 99]
        (statement,) = re.findall(r'"""(UPDATE samples c SET.*?)"""', inspect.getsource(versions), re.S)
        conditions = {
            'c.id <> ALL($1::int[])': 98,
            "(c.media_type = 'object') IS TRUE": 3,
            '(c.dataset_id = $2) IS TRUE': 41,
        }
        async with database.pool.acquire() as connection:
            assert await undone(connection, f'{statement} RETURNING c.id', [98, 99], 1) == [(16,)]
            for condition, taken_too in conditions.items():
                assert statement.count(condition) == 1
                without = statement.replace(condition, '($1::int[], $2::int) IS NOT NULL')
                found = await undone(connection, f'{without} RETURNING c.id', [98, 99], 1)
                assert found == sorted([(16,), (taken_too,)])

    registry_database(scenario)


# --- A look-up by an id gives no row of another dataset ---


def test_a_job_with_ids_of_another_dataset_on_its_list_leaves_them(registry_database):
    """Put on the list by the test: a request that names such ids is refused."""

    async def scenario(database):
        await place(database)
        theirs = 'SELECT to_jsonb(s) FROM samples s WHERE id = 4'
        before = await database.fetchval(theirs)
        for operation, counted in (('tag', 'updated_count'), ('set', 'updated_count'), ('delete', 'deleted_count')):
            await ask(operation, sample_ids=[16, 22])
            await database.execute('UPDATE bulk_job_targets SET sample_id = 4 WHERE sample_id = 22')
            assert (await test_bulk_jobs.finish(database))['result'][counted] == 1
        assert await links(database, 16) == ['gone']
        with pytest.raises(HTTPException) as refused:
            await datasets.delete_sample(1, 4, USER)
        assert refused.value.status_code == 404
        assert await database.fetchval(theirs) == before

    registry_database(scenario)


def test_an_object_of_another_dataset_is_never_one_of_an_images_objects(registry_database):
    """Its link written past the triggers: a unit counts it neither among the objects of its images nor among those it
    deleted, and a mirror does not let it go. (The key takes it with its image, as said above.)"""

    async def scenario(database):
        await place(database)
        await database.execute(
            "INSERT INTO samples (id, dataset_id, filepath, media_type) VALUES (41, 2, 'theirs', 'object')",
        )
        await past_the_triggers(database, 'UPDATE samples SET parent_id = 1 WHERE id = 41')
        async with database.pool.acquire() as connection:
            await follower_sync.detach_children(connection, 1, [2])
            kept = connection.transaction()
            await kept.start()
            await follower_sync.detach_children(connection, 1, [1])
            assert await connection.fetchval('SELECT parent_id FROM samples WHERE id = 41') == 1
            assert await connection.fetchval('SELECT parent_id FROM samples WHERE id = 11') is None
            await kept.rollback()
        assert (await datasets.delete_sample(1, 1, USER))['objects_deleted'] == 1

    registry_database(scenario)


def test_the_index_advisor_counts_the_new_index_as_the_keys(registry_database):
    """It leaves out only rows without an image, which the key never looks for."""

    async def scenario(database):
        snapshot = await index_advisor.collect(database.pool, None)
        review, _ = index_advisor.build_review(snapshot, None)
        needed = {item['name']: item['needed'] for item in review['needed']}
        assert any('samples_parent_fkey' in reason for reason in needed['idx_samples_image_objects'])

    registry_database(scenario)


# --- The migration, on a database the release before left ---

RELEASE_BEFORE = 'v3.4.0'
MIGRATION = ROOT / 'backend/db/migrations/0050_object_image_by_id.sql'
PLANTED = """
INSERT INTO datasets (id, name, followed) VALUES (1, 'one', TRUE), (2, 'two', FALSE);
INSERT INTO samples (id, dataset_id, filepath, media_type, metadata) VALUES
    (1, 1, 'i1', 'image', '{}'), (2, 1, 'i2', 'image', '{}'), (3, 2, 'i3', 'image', '{}'),
    (11, 1, 'o1', 'object', '{"parent_id": 1}'), (12, 1, 'o2', 'object', '{"parent_id": "002"}'),
    (13, 1, 'o3', 'object', '{"parent_id": 3}'), (14, 2, 'o4', 'object', '{"parent_id": 3}'),
    (15, 2, 'o5', 'object', '{"parent_id": 77}');
INSERT INTO embeddings (dataset_id, sample_id, field_name, vector) VALUES (1, 11, 'clip', '[1,0]');
"""
LINKS = (
    "SELECT string_agg(id || '>' || COALESCE(parent_id::text, '-'), ' ' ORDER BY id) FROM samples "
    'WHERE id BETWEEN 11 AND 15'
)
ROWS = "SELECT md5(string_agg(s::text || s.ctid::text || s.xmin::text, ' ' ORDER BY id)) FROM samples s"
FOLLOWERS_TOLD = "SELECT md5(string_agg(c::text, ' ' ORDER BY c::text)) FROM sample_block_changes c"
INDEXES = (
    "SELECT string_agg(indexname, ' ' ORDER BY indexname) FROM pg_indexes "
    "WHERE indexname IN ('idx_samples_dataset_parent', 'idx_samples_image_objects')"
)
KEY = "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'samples_parent_fkey'"
LEDGER = "SELECT count(*) FROM schema_migrations WHERE filename = '0050_object_image_by_id.sql'"
NEW_KEY = 'FOREIGN KEY (parent_id) REFERENCES samples(id) ON DELETE CASCADE'
OLD_KEY = 'FOREIGN KEY (dataset_id, parent_id) REFERENCES samples(dataset_id, id) ON DELETE CASCADE'
LINKED = '11>1 12>2 13>- 14>3 15>-'


@pytest.fixture
def before(database):
    """A database of the release before with samples in it: its name, and the helpers of test_upgrade_paths."""
    make, psql, schema, migrate = database
    old = subprocess.run(
        ['git', '-C', str(ROOT), 'show', f'{RELEASE_BEFORE}:backend/db/schema.sql'],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    name = make(old + PLANTED)
    assert (psql(name, LINKS), psql(name, KEY)) == (LINKED, OLD_KEY)
    assert psql(name, INDEXES) == 'idx_samples_dataset_parent'
    return name, psql, schema, migrate


def test_the_migration_changes_the_key_and_no_row(before):
    name, psql, _, migrate = before
    rows, told = psql(name, ROWS), psql(name, FOLLOWERS_TOLD)
    first = migrate(name)
    assert first.returncode == 0, first.stderr
    assert 'Applying 0050_object_image_by_id.sql' in first.stdout
    assert (psql(name, KEY), psql(name, INDEXES)) == (NEW_KEY, 'idx_samples_image_objects')
    assert psql(name, LEDGER) == '1'
    assert (psql(name, ROWS), psql(name, FOLLOWERS_TOLD), psql(name, LINKS)) == (rows, told, LINKED)

    second = migrate(name)
    assert second.returncode == 0 and 'Applying 00' not in second.stdout, second.stdout
    psql(name, 'DELETE FROM samples WHERE id = 1')
    psql(name, "INSERT INTO samples (id, dataset_id, filepath, media_type) VALUES (77, 2, 'late', 'image')")
    assert psql(name, LINKS) == '12>2 13>- 14>3 15>77'
    assert psql(name, 'SELECT count(*) FROM embeddings') == '0'


def test_the_migration_broken_off_leaves_nothing_and_run_again_does_the_whole(before):
    name, psql, schema, migrate = before
    left = schema(name), psql(name, ROWS), psql(name, LEDGER)
    psql(name, f'BEGIN;\n{MIGRATION.read_text()}\nSELECT 1;')  # the session ends without its COMMIT
    assert (schema(name), psql(name, ROWS), psql(name, LEDGER)) == left
    assert migrate(name).returncode == 0
    made = schema(name)
    assert psql(name, KEY) == NEW_KEY
    psql(name, f'BEGIN;\n{MIGRATION.read_text()}\nCOMMIT;')  # by hand, on a database that has it
    assert schema(name) == made and psql(name, LINKS) == LINKED


def test_the_migration_gives_up_when_the_table_is_held_and_has_changed_nothing(before):
    """The strongest lock is what it asks for first, so one reader is enough, and nothing was built by then."""
    name, psql, schema, migrate = before
    left = schema(name), psql(name, LEDGER)
    statements = [line for line in MIGRATION.read_text().splitlines() if line and not line.startswith('--')]
    assert statements[1] == 'LOCK TABLE samples IN ACCESS EXCLUSIVE MODE;'

    async def held():
        dsn = urlparse(os.environ['FRIDGE_TEST_POSTGRES_DSN'])._replace(path=f'/{name}').geturl()
        reader = await asyncpg.connect(dsn)
        try:
            async with reader.transaction():
                await reader.fetchval('SELECT count(*) FROM samples')
                return await asyncio.to_thread(migrate, name)
        finally:
            await reader.close()

    refused = asyncio.run(held())
    assert refused.returncode == 1 and 'lock timeout' in refused.stderr, refused.stderr
    assert (schema(name), psql(name, LEDGER)) == left
    assert migrate(name).returncode == 0 and psql(name, KEY) == NEW_KEY
