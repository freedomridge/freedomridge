"""Migration 0046 on a database the release before left (rule 2.1): planted by SQL with what an older release's writes
stored, upgraded with this checkout's scripts/apply_migrations.sh, and read back. Then the same for a backup of that
database restored onto this release (pg_dump and pg_restore, then the runner), which the ledger repairs too. A followed
dataset's repair is in the feed the follower's sync reads (sample_block_changes, dataset_changes), and a mirror's
primary fields are left to its primary."""

import os
import subprocess
from urllib.parse import urlparse
from uuid import uuid4

from backend.tests import test_upgrade_paths
from backend.tests.test_upgrade_paths import ROOT
from scripts.db_test_safety import require_container

database = test_upgrade_paths.database
pytestmark = test_upgrade_paths.pytestmark
RELEASE_BEFORE = 'v3.0.0'

PLANTED = """
INSERT INTO datasets (id, name) VALUES (1, 'planted'), (2, 'followed'), (3, 'mirrored');
SELECT setval(pg_get_serial_sequence('datasets', 'id'), 3);
INSERT INTO samples (dataset_id, filepath, media_type, metadata) VALUES
    (1, 'a.jpg', 'image', '{"n": 1, "license": 1, "captions": "a dog", "note": "a", "crop": "corn", "code": 1}'),
    (1, 'b.jpg', 'image', '{"n": "4", "license": "CC BY 2.0", "captions": "two cats", "note": ["x"], "code": "07"}'),
    (1, 'c.jpg', 'image', '{"n": "4.50", "license": 2, "crop": 4, "created_at": "whenever"}'),
    (2, 'f.jpg', 'image', '{"n": "4", "license": "N/A"}'),
    (2, 'g.jpg', 'image', '{"n": 5, "license": 3}');
INSERT INTO samples (dataset_id, filepath, media_type, metadata, local_metadata) VALUES
    (3, 'm.jpg', 'image', '{"n": "4"}', '{"weeds": "5"}'),
    (3, 'k.jpg', 'image', '{"n": 6}', '{"weeds": 2}');
INSERT INTO dataset_fields (dataset_id, field_name, field_type, origin, is_promoted) VALUES
    (1, 'n', 'number', 'metadata', FALSE), (1, 'license', 'number', 'metadata', FALSE),
    (1, 'captions', 'list', 'metadata', FALSE), (1, 'note', 'string', 'metadata', FALSE),
    (1, 'crop', 'string', 'metadata', FALSE), (1, 'code', 'number', 'metadata', TRUE),
    (2, 'n', 'number', 'metadata', FALSE), (2, 'license', 'number', 'metadata', FALSE),
    (3, 'n', 'number', 'metadata', FALSE), (3, '@local.weeds', 'number', 'local', FALSE);
CREATE INDEX idx_samples_meta_1_code ON samples (((metadata->>'code')::float)) WHERE dataset_id = 1;
INSERT INTO mirrors (dataset_id, origin_dataset_id, feed_cursor) VALUES (3, 9, 0);
UPDATE datasets SET followed = TRUE WHERE id = 2;
DELETE FROM sample_block_changes;
DELETE FROM dataset_changes;
"""
VALUES = (
    "SELECT string_agg(s.dataset_id || ':' || s.filepath || ':' || e.key || '=' || e.value::text, ' ' "
    'ORDER BY s.dataset_id, s.filepath, e.key) '
    'FROM samples s CROSS JOIN LATERAL jsonb_each(s.metadata || s.local_metadata) e'
)
TYPES = (
    "SELECT string_agg(dataset_id || ':' || field_name || '=' || field_type || CASE WHEN is_promoted THEN '+' "
    "ELSE '' END, ' ' ORDER BY dataset_id, field_name) FROM dataset_fields"
)
REQUESTS = "SELECT string_agg(stats_full_requests::text, ',' ORDER BY id) FROM datasets"
REPAIRED_VALUES = (
    '1:a.jpg:captions="a dog" 1:a.jpg:code=1 1:a.jpg:crop="corn" 1:a.jpg:license=1 1:a.jpg:n=1 1:a.jpg:note="a" '
    '1:b.jpg:captions="two cats" 1:b.jpg:code="07" 1:b.jpg:license="CC BY 2.0" 1:b.jpg:n=4 1:b.jpg:note=["x"] '
    '1:c.jpg:created_at="whenever" 1:c.jpg:crop=4 1:c.jpg:license=2 1:c.jpg:n=4.5 '
    '2:f.jpg:license="N/A" 2:f.jpg:n=4 2:g.jpg:license=3 2:g.jpg:n=5 '
    '3:k.jpg:n=6 3:k.jpg:weeds=2 3:m.jpg:n="4" 3:m.jpg:weeds=5'
)
REPAIRED_TYPES = (
    '1:captions=string 1:code=string 1:crop=string 1:license=string 1:n=number 1:note=string '
    '2:license=string 2:n=number 3:@local.weeds=number 3:n=number'
)


def release_before_schema():
    return subprocess.run(
        ['git', '-C', str(ROOT), 'show', f'{RELEASE_BEFORE}:backend/db/schema.sql'],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def assert_repaired(psql, name, result, requests_before):
    assert result.returncode == 0, f'apply_migrations.sh failed\n{result.stdout}\n{result.stderr}'
    assert psql(name, VALUES) == REPAIRED_VALUES
    assert psql(name, TYPES) == REPAIRED_TYPES
    assert psql(name, "SELECT count(*) FROM pg_indexes WHERE indexname = 'idx_samples_meta_1_code'") == '0'
    said = result.stdout
    for line in (
        'dataset 1 (planted), field n: stays number; values converted: 2',
        'dataset 1 (planted), field license: number becomes string, no value converted',
        'dataset 1 (planted), field captions: list becomes string, no value converted',
        'dataset 1 (planted), field code: number becomes string, no value converted, its index removed',
        'dataset 1 (planted), field note: left as string (no one type takes its values), holds list 1, string 1',
        'dataset 3 (mirrored), field @local.weeds: stays number; values converted: 1',
        'datasets read: 3; fields repaired: 7 (rows rewritten: 4); fields left as they are: 1',
    ):
        assert f'  {line}\n' in said, (line, said)
    # A followed dataset's repair is in its followers' feed; a mirror's own field is no change its primary reads.
    assert psql(name, 'SELECT count(*) > 0 FROM sample_block_changes WHERE dataset_id = 2') == 't'
    assert psql(name, "SELECT count(*) > 0 FROM dataset_changes WHERE dataset_id = 2 AND kind = 'fields'") == 't'
    assert psql(name, REQUESTS) == ','.join(str(int(count) + 1) for count in requests_before.split(','))


def test_the_upgrade_repairs_a_database_the_release_before_left_and_a_second_run_changes_nothing(database):
    make, psql, _, migrate = database
    name = make(release_before_schema() + PLANTED)
    before = psql(name, REQUESTS)
    assert_repaired(psql, name, migrate(name), before)
    requests = psql(name, REQUESTS)
    again = psql(name, "SELECT string_agg(repair_stored_values(id, TRUE)::text, ' ' ORDER BY id) FROM datasets")
    assert again.count('"repaired": []') == 3 and again.count('"rows": 0') == 3
    assert psql(name, VALUES) == REPAIRED_VALUES and psql(name, TYPES) == REPAIRED_TYPES
    assert psql(name, REQUESTS) == requests
    rerun = migrate(name)
    assert rerun.returncode == 0 and 'Applying 0046' not in rerun.stdout
    # The file itself applied a second time (its ledger row deleted): it makes its functions again and changes nothing.
    psql(name, "DELETE FROM schema_migrations WHERE filename = '0046_stored_values_fit.sql'")
    indexes = 'SELECT string_agg(indexname, \',\' ORDER BY indexname) FROM pg_indexes WHERE tablename = \'samples\''
    before = psql(name, indexes)
    again = migrate(name)
    assert again.returncode == 0, again.stderr
    assert 'Applying 0046' in again.stdout
    assert '  datasets read: 3; fields repaired: 0 (rows rewritten: 0); fields left as they are: 1\n' in again.stdout
    assert (psql(name, VALUES), psql(name, TYPES), psql(name, REQUESTS)) == (REPAIRED_VALUES, REPAIRED_TYPES, requests)
    assert psql(name, indexes) == before


def test_a_backup_of_the_release_before_restored_onto_this_release_is_repaired(database):
    make, psql, _, migrate = database
    source = make(release_before_schema() + PLANTED)
    container = require_container(os.environ['FRIDGE_TEST_POSTGRES_CONTAINER'])
    user = urlparse(os.environ['FRIDGE_TEST_POSTGRES_DSN']).username or 'freedomridge'
    dump = f'/tmp/_g15b_{uuid4().hex[:12]}.dump'
    try:
        subprocess.run(
            ['docker', 'exec', container, 'pg_dump', '-U', user, '-Fc', '-d', source, '-f', dump],
            check=True,
        )
        restored = make('SELECT 1;')
        # pg_restore says so where an object is there already (the public schema): what counts is what it restored.
        subprocess.run(['docker', 'exec', container, 'pg_restore', '-U', user, '--no-owner', '-d', restored, dump])
    finally:
        subprocess.run(['docker', 'exec', container, 'rm', '-f', dump], check=False)
    assert psql(restored, 'SELECT count(*) FROM samples') == '7'
    assert '0046_stored_values_fit.sql' not in psql(
        restored,
        'SELECT string_agg(filename, \',\') FROM schema_migrations',
    )
    before = psql(restored, REQUESTS)
    assert_repaired(psql, restored, migrate(restored), before)


def upgrading_queries():
    """The two read-only queries of docs/UPGRADING.md's section on migration 0046, as the page prints them."""
    text = (ROOT / 'docs/UPGRADING.md').read_text()
    section = text[text.index('## Stored values made to fit their types (migration 0046)') :]
    section = section[: section.index('\n## ', 1)]
    blocks = section.split('```sql\n')[1:]
    return [block[: block.index('```')] for block in blocks]


def test_the_upgrade_pages_queries_say_what_the_repair_will_do_and_where_the_strays_are(database):
    make, psql, _, migrate = database
    will_do, strays = upgrading_queries()
    name = make(release_before_schema() + PLANTED)
    assert psql(name, will_do).splitlines() == [
        '1|captions|list|becomes string|0|{string}',
        '1|code|number|becomes string|0|{number,string}',
        '1|license|number|becomes string|0|{number,string}',
        '1|n|number|stays number|2|{number,string}',
        '1|note|string|left as it is|0|{list,string}',
        '2|license|number|becomes string|0|{number,string}',
        '2|n|number|stays number|1|{number,string}',
        '3|@local.weeds|number|stays number|1|{number,string}',
    ]
    found = psql(name, strays.replace('\\set dataset 3', '\\set dataset 1')).splitlines()
    assert len(found) == 1 and found[0].endswith('|b.jpg|"CC BY 2.0"'), found
    # A mirror's own field, by its @local. name: the text the repair will convert.
    own = strays.replace("\\set field 'license'", "\\set field '@local.weeds'")
    found = psql(name, own).splitlines()
    assert len(found) == 1 and found[0].endswith('|m.jpg|"5"'), found
    assert migrate(name).returncode == 0
    assert psql(name, will_do) == '1|note|string|left as it is|0|{list,string}'
    left = (
        strays.replace('\\set dataset 3', '\\set dataset 1')
        .replace("\\set field 'license'", "\\set field 'note'")
        .replace("\\set sort 'number'", "\\set sort 'string'")
    )
    found = psql(name, left).splitlines()
    assert len(found) == 1 and found[0].endswith('|b.jpg|["x"]'), found
    assert psql(name, own) == '', 'converted by the repair'


def test_the_migration_makes_every_function_it_calls_as_schema_sql_has_it_and_the_launcher_runs_the_same_runner():
    """The runner applies functions.sql only after the migrations, so coming from 3.0.0 the functions 0046 calls exist
    only if it makes them, with schema.sql's bodies. A released migration's file is not rewritten, but a later one may
    define a function anew, as 0050 does the repair: that function has schema.sql's body in the last migration that
    defines it, and the others in 0046. The launcher migrates with the same runner, in the same order."""
    from backend.schema_check import expected_functions, migration_files

    migrations = ROOT / 'backend/db/migrations'
    made = expected_functions((migrations / '0046_stored_values_fit.sql').read_text())
    assert set(made) == {
        'repair_stored_values',
        'stored_value_converted',
        'stored_value_converts',
        'stored_value_fits',
        'stored_value_kind',
        'stored_value_power',
        'stored_value_shortest',
        'stored_value_skipped_keys',
    }
    last: dict[str, str] = {}
    for file in migration_files():
        last.update(expected_functions((migrations / file).read_text()))
    schema = expected_functions()
    assert {name: schema[name] for name in made} == {**made, 'repair_stored_values': last['repair_stored_values']}
    launcher = (ROOT / 'launcher/bin/freedomridge.js').read_text()
    assert "'bash', 'scripts/apply_migrations.sh', '--database-url-env'" in launcher
