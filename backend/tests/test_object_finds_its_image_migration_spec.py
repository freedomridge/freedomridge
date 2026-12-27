"""The upgrade to "an object finds its image by the image's id alone": its migration on a database of the release
before, with data in it. Written from the piece's contract (its section 3 and rule 1), not from the change.

How a database comes here: it is made from the schema.sql of the newest release that lacks the migration, brought by the
migrations before it to the schema it meets, given its rows by SQL, and upgraded by scripts/apply_migrations.sh, as an
install is. The migration is found and not named: the first file of backend/db/migrations that names the key
`samples_parent_fkey` outside its comments. (That an upgraded schema equals a new one's is test_upgrade_paths.py's.)
Each test writes the release it took into the log, and none runs on a checkout that lacks the newest release's tag.

How it is broken off: by event triggers of the test, which raise as soon as the migration has made its index, or its
key; by a trigger on the ledger, which refuses the migration's own line, the last thing it writes; and by a session of
the test that has read `samples` in a transaction still open, so that the migration's lock waits until its limit. No
test times anything: the limits only make a test that hangs fail."""

import asyncio
import os
import re
import subprocess
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlparse

import asyncpg
import pytest

from backend.tests import test_regions_spec, test_upgrade_paths
from backend.tests.changelog_helpers import CHANGELOG, release_heading

ROOT = test_upgrade_paths.ROOT
MIGRATIONS = ROOT / 'backend/db/migrations'
database = test_upgrade_paths.database
pytestmark = pytest.mark.skipif(
    not (os.getenv('FRIDGE_TEST_POSTGRES_DSN') and os.getenv('FRIDGE_TEST_POSTGRES_CONTAINER')),
    reason='Requires disposable PostgreSQL',
)

KEY = 'samples_parent_fkey'
BY_ID_ALONE = f'{KEY}: FOREIGN KEY (parent_id) REFERENCES samples(id) ON DELETE CASCADE'
WAIT = 120  # seconds a migration may stand behind the test's lock before the test lets it go and fails

# Dataset 1: images 1 to 40, two objects of each of the first 20 (one of the two names it with zeros in front).
# Dataset 2: images 101 to 120, an object of each of the first ten. Objects without an image, 9001 to 9005: two wait for
# image 8001, one names the other dataset's image, one an object, one nothing.
ROWS = """
    INSERT INTO datasets (id, name, followed) VALUES (1, 'field', TRUE), (2, 'orchard', FALSE);
    INSERT INTO samples (id, dataset_id, filepath, media_type)
    SELECT id, 1 + (id > 100)::int, 's3://upgrade/' || id || '.jpg', 'image' FROM generate_series(1, 120) id
     WHERE id <= 40 OR id > 100;
    INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
    SELECT 1000 + image, 1, 's3://upgrade/a' || image, 'object', jsonb_build_object('parent_id', image)
      FROM generate_series(1, 20) image
    UNION ALL
    SELECT 2000 + image, 1, 's3://upgrade/b' || image, 'object', jsonb_build_object('parent_id', '00' || image)
      FROM generate_series(1, 20) image
    UNION ALL
    SELECT 3000 + image, 2, 's3://upgrade/c' || image, 'object', jsonb_build_object('parent_id', image)
      FROM generate_series(101, 110) image;
    INSERT INTO samples (id, dataset_id, filepath, media_type, metadata) VALUES
        (9001, 1, 's3://upgrade/waits-1', 'object', '{"parent_id": 8001}'),
        (9002, 1, 's3://upgrade/waits-2', 'object', '{"parent_id": "8001"}'),
        (9003, 1, 's3://upgrade/elsewhere', 'object', '{"parent_id": 101}'),
        (9004, 1, 's3://upgrade/of-an-object', 'object', '{"parent_id": 1001}'),
        (9005, 1, 's3://upgrade/of-nothing', 'object', '{"label": "weed"}');
    SELECT setval('samples_id_seq', 20000);
"""
IMAGES = {
    **{1000 + image: image for image in range(1, 21)},
    **{2000 + image: image for image in range(1, 21)},
    **{3000 + image: image for image in range(101, 111)},
    **dict.fromkeys(range(9001, 9006)),
}
KEYS = f"""
    SELECT conname || ': ' || pg_get_constraintdef(c.oid) || CASE WHEN convalidated THEN '' ELSE ' (not checked)' END
      FROM pg_constraint c JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
     WHERE c.conrelid = 'samples'::regclass AND c.contype = 'f' AND (a.attname = 'parent_id' OR conname = '{KEY}')
     GROUP BY c.oid, conname, convalidated ORDER BY 1"""
# The indexes that begin with parent_id and hold every object that has an image.
INDEXES = """
    SELECT i.indexrelid::regclass FROM pg_index i
      JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
     WHERE i.indrelid = 'samples'::regclass AND a.attname = 'parent_id' AND i.indisvalid
       AND COALESCE(pg_get_expr(i.indpred, i.indrelid), '(parent_id IS NOT NULL)') = '(parent_id IS NOT NULL)'"""


def without_comments(sql: str) -> str:
    return re.sub(r'--[^\n]*', '', sql)


def found() -> Path | None:
    """The migration: the first file that names the key."""
    for path in sorted(MIGRATIONS.glob('*.sql'), key=lambda path: path.name.encode()):
        if KEY in without_comments(path.read_text()):
            return path
    return None


def migration() -> Path:
    path = found()
    if path is None:
        pytest.fail(f'no file of backend/db/migrations names {KEY}: there is no migration of the key')
    return path


def release_before(path: Path | None) -> str:
    """The newest release that does not hold the migration, from before the first that does."""
    tags = test_upgrade_paths.release_tags()
    before: str | None = None
    for tag in tags:
        file = f'{tag}:backend/db/migrations/{path.name if path else "none"}'
        if subprocess.run(['git', '-C', str(ROOT), 'cat-file', '-e', file], capture_output=True).returncode == 0:
            break
        before = tag
    else:
        require_the_newest_tag(tags)  # no release holds it yet: the newest one is the one before it
    if before is None:
        pytest.fail(
            'The release before the migration has no tag in this checkout: run `git fetch origin --tags` (CI checks '
            'out with fetch-depth 0).',
        )
    return before


def require_the_newest_tag(tags: list[str]) -> None:
    """Without its tag the newest release is not seen, and an older one would be taken for it without a word. The
    newest release is VERSION's, once CHANGELOG.md names it. While that release is being cut it is named and has no tag
    yet, in the very runs that decide on the tag; the changelog has no `## Unreleased` section then, and nothing is
    asked."""
    version, changelog = (ROOT / 'VERSION').read_text().strip(), CHANGELOG.read_text()
    named = release_heading(version, changelog) != '## Unreleased'
    being_cut = '## Unreleased' not in changelog.splitlines()
    if named and not being_cut and f'v{version}' not in tags:
        pytest.fail(
            f'CHANGELOG.md names release {version}, and this checkout has no tag v{version} (its newest is '
            f'{tags[-1] if tags else "none"}): run `git fetch origin --tags` (CI checks out with fetch-depth 0). '
            'Without it this test would upgrade from an older release.',
        )


def schema_of(tag: str) -> str:
    return subprocess.run(
        ['git', '-C', str(ROOT), 'show', f'{tag}:backend/db/schema.sql'],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


class State(NamedTuple):
    """All that a migration broken off must leave as it was, and what one that ran must not have written."""

    schema: list[str]
    ledger: str
    samples: str  # every row, and the version of it (its xmin), which any write changes
    told: str  # what followers and statistics were told of the rows


@pytest.fixture
def upgrade(database, capsys):
    """A database of the release before with its rows in it: (its name, psql, migrate, state)."""
    make, psql, schema, migrate = database
    path = found()
    release = release_before(path)
    with capsys.disabled():  # into the log of a test that passes too
        lacks = path.name if path else f'a migration that names {KEY} (this checkout has none either)'
        print(f'\nupgrading from {release}, the newest release that does not have {lacks}')
    name = make(schema_of(release))
    if path is not None:
        test_regions_spec.apply_before(psql, name, path.name)
    psql(name, ROWS)

    def state() -> State:
        return State(
            schema(name),
            psql(name, "SELECT string_agg(filename, ',' ORDER BY filename) FROM schema_migrations"),
            psql(name, 'SELECT xmin, id, dataset_id, media_type, parent_id, metadata FROM samples ORDER BY id'),
            psql(name, 'SELECT * FROM sample_block_changes ORDER BY 1, 2, 3')
            + psql(name, 'SELECT dataset_id, block_id FROM dataset_stats_pending ORDER BY 1, 2'),
        )

    assert images(psql, name) == IMAGES
    return name, psql, migrate, state


def images(psql, name) -> dict[int, int | None]:
    """Each object's image."""
    rows = psql(name, "SELECT id, parent_id FROM samples WHERE media_type = 'object'").splitlines()
    pairs = (row.split('|') for row in rows)
    return {int(sample): int(image) if image else None for sample, image in pairs}


def require_done(psql, name, before: State, after: State):
    """The whole of it is there, and no row was written for it."""
    assert psql(name, KEYS).splitlines() == [BY_ID_ALONE]
    assert psql(name, INDEXES), 'no index of samples begins with parent_id'
    assert images(psql, name) == IMAGES
    assert after.samples == before.samples, 'the upgrade wrote rows of samples'
    assert after.told == before.told, 'followers or statistics were told of a change'


def test_after_the_upgrade_every_object_has_its_image_and_the_key_asks_by_the_id_alone(upgrade):
    """The key goes by the id alone and an index begins with it; the ledger has the migration's line; every object has
    the image it had, and no row was written. A second run changes nothing. And the links go on: a new object, an image
    that objects wait for, an image deleted."""
    name, psql, migrate, state = upgrade
    before = state()
    result = migrate(name)
    assert result.returncode == 0, result.stdout + result.stderr
    after = state()
    require_done(psql, name, before, after)
    assert migration().name in after.ledger.split(',')

    result = migrate(name)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'Applying 0' not in result.stdout
    assert state() == after

    psql(
        name,
        """INSERT INTO samples (id, dataset_id, filepath, media_type, metadata) VALUES
               (9101, 1, 's3://upgrade/new-1', 'object', '{"parent_id": 30}'),
               (9102, 1, 's3://upgrade/new-2', 'object', '{"parent_id": 102}');
           INSERT INTO samples (id, dataset_id, filepath, media_type) VALUES (8001, 1, 's3://upgrade/late', 'image');
           DELETE FROM samples WHERE id IN (1, 101)""",
    )
    gone = {1001, 2001, 3101}
    linked = {**IMAGES, 9101: 30, 9102: None, 9001: 8001, 9002: 8001}
    assert images(psql, name) == {sample: image for sample, image in linked.items() if sample not in gone}


BREAKS = {
    'when it has made its index': 'CREATE INDEX',
    'when it has made its key': 'ALTER TABLE',
    'at its line in the ledger': None,
}


@pytest.mark.parametrize('when', list(BREAKS))
def test_broken_off_it_leaves_nothing_and_run_again_it_does_the_whole(upgrade, when):
    name, psql, migrate, state = upgrade
    path, tag = migration(), BREAKS[when]
    kind = 'event_trigger' if tag else 'trigger'
    psql(
        name,
        f"""CREATE FUNCTION break_off() RETURNS {kind} LANGUAGE plpgsql AS
            $$ BEGIN RAISE EXCEPTION 'broken off by the test'; END $$;""",
    )
    if tag:
        psql(
            name,
            f"CREATE EVENT TRIGGER breaks ON ddl_command_end WHEN TAG IN ('{tag}') EXECUTE FUNCTION break_off()",
        )
    else:
        psql(
            name,
            f"""CREATE TRIGGER breaks BEFORE INSERT ON schema_migrations FOR EACH ROW
                WHEN (NEW.filename = '{path.name}') EXECUTE FUNCTION break_off()""",
        )
    before = state()
    result = migrate(name)
    assert result.returncode != 0 and 'broken off by the test' in result.stderr, result.stdout + result.stderr
    assert path.name in result.stderr
    assert state() == before, 'the migration broken off left something'

    psql(name, 'DROP EVENT TRIGGER breaks' if tag else 'DROP TRIGGER breaks ON schema_migrations')
    psql(name, 'DROP FUNCTION break_off()')
    result = migrate(name)
    assert result.returncode == 0, result.stdout + result.stderr
    after = state()
    require_done(psql, name, before, after)
    assert path.name in after.ledger.split(',')


def test_behind_a_session_that_holds_the_table_it_gives_up_and_leaves_nothing(upgrade):
    """Another session has read `samples` and its transaction is open. The migration waits for its lock until its limit
    and gives up. The session gone, it does the whole."""
    name, psql, migrate, state = upgrade
    path = migration()
    before = state()

    async def behind_a_reader():
        url = urlparse(os.environ['FRIDGE_TEST_POSTGRES_DSN'])._replace(path=f'/{name}').geturl()
        reader = await asyncpg.connect(url)
        gave_up = True
        try:
            transaction = reader.transaction()
            await transaction.start()
            await reader.fetchval('SELECT count(*) FROM samples')
            running = asyncio.create_task(asyncio.to_thread(migrate, name))
            done, _ = await asyncio.wait({running}, timeout=WAIT)
            gave_up = bool(done)
            await transaction.rollback()  # whatever still waits goes on now, so that nothing is left running
            return gave_up, await running
        finally:
            await reader.close()

    gave_up, result = asyncio.run(behind_a_reader())
    assert gave_up, f'the migration still waited for its lock after {WAIT} seconds'
    assert result.returncode != 0 and 'lock timeout' in result.stderr, result.stdout + result.stderr
    assert path.name in result.stderr
    assert state() == before, 'the migration that gave up left something'

    result = migrate(name)
    assert result.returncode == 0, result.stdout + result.stderr
    require_done(psql, name, before, state())


def test_it_asks_for_its_lock_once_before_it_changes_anything(upgrade):
    """The strongest lock of `samples` is held when the first command of the migration begins, asked for under a limit
    of 2 s, so that no later step waits for a stronger one while others wait for it. The index is there before the key,
    and the old key goes and the new one comes in one ALTER TABLE."""
    name, psql, migrate, _ = upgrade
    path = migration()
    psql(
        name,
        """CREATE TABLE noted (n SERIAL, transaction TEXT, command TEXT, locked BOOLEAN, lock_limit TEXT);
           CREATE FUNCTION note() RETURNS event_trigger LANGUAGE plpgsql AS $$ BEGIN
               INSERT INTO noted (transaction, command, locked, lock_limit)
               SELECT pg_current_xact_id()::text, TG_TAG,
                      EXISTS (SELECT 1 FROM pg_locks WHERE pid = pg_backend_pid() AND granted
                                 AND relation = 'samples'::regclass AND mode = 'AccessExclusiveLock'),
                      current_setting('lock_timeout');
           END $$;
           CREATE EVENT TRIGGER notes ON ddl_command_start EXECUTE FUNCTION note();""",
    )
    result = migrate(name)
    assert result.returncode == 0, result.stdout + result.stderr
    rows = psql(
        name,
        f"""SELECT command, locked, lock_limit FROM noted
             WHERE transaction = (SELECT xmin::text FROM schema_migrations WHERE filename = '{path.name}')
             ORDER BY n""",
    ).splitlines()
    noted = [tuple(row.split('|')) for row in rows]
    commands = [command for command, _, _ in noted]
    assert commands.count('ALTER TABLE') == 1, f'the old key and the new one in one ALTER TABLE: {commands}'
    assert 'CREATE INDEX' in commands[: commands.index('ALTER TABLE')], f'the index before the key: {commands}'
    assert {(locked, limit) for _, locked, limit in noted} == {('t', '2s')}, noted
