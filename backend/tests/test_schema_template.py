"""A copy of the schema's template (schema_template.py) is what a run of schema.sql would have made, and there is one
template on a server, whole, whoever asks for it at once and whatever ends its maker."""

import os
import re
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse
from uuid import uuid4

import pytest

from backend.tests import schema_template, test_upgrade_paths

pytestmark = test_upgrade_paths.pytestmark
database = test_upgrade_paths.database

# What schema.sql writes that is not alike in any two databases made from it, and why. A copy has the template's: a time
# in it is as old as the template, which may be as old as the server, and a random value is the same in every copy. So
# a test may not take one of these times for the time it runs at, nor two databases for two installations. A column new
# here: look for a test that would, before adding it.
TIME, RANDOM, NUMBER = 'the time of the run', 'random', 'given out by the server, which counts on'
DIFFERS = {
    'assistant_settings.seal_key': RANDOM,
    'assistant_settings.updated_at': TIME,
    'backup_schedule.timing_changed_at': TIME,
    'compute_launcher.updated_at': TIME,
    'index_observations.database_oid': NUMBER,  # a copy's rows are of the template: to the app, of another database
    'index_observations.first_seen_at': TIME,
    'index_observations.index_oid': NUMBER,
    'index_observations.updated_at': TIME,
    'installation.id': RANDOM,
    'sample_array_columns.created_at': TIME,
    'schema_migrations.applied_at': TIME,
    'schema_version.applied_at': TIME,
    'system_job_schedules.updated_at': TIME,
    'transaction_high_water.transaction_id': NUMBER,
    'users.created_at': TIME,
}
# What it writes that is alike in two databases or not, as it falls: left out of the comparison.
MAY_DIFFER = {
    # The scans the server has counted of each index so far. A session hands its own over about once a second, so a run
    # that takes longer finds some that a quicker one does not.
    'index_observations.last_scans',
}
# What pg_dump leaves to the extensions: their versions, and the rows PostGIS brings.
EXTENSIONS = """SELECT extname, extversion FROM pg_extension ORDER BY extname;
SELECT count(*), md5(string_agg(s::text, '' ORDER BY srid)) FROM spatial_ref_sys s;"""


def dump(name):
    """The whole of a database, its own settings included: its statements, without its name, and its rows by table and
    column. (pg_dump 18's restrict key is made for each dump.)"""
    container, user = os.environ['FRIDGE_TEST_POSTGRES_CONTAINER'], owner()
    text = subprocess.run(
        ['docker', 'exec', container, 'pg_dump', '--create', '-U', user, '-d', name],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.replace(name, '<name>')
    statements: list[str] = []
    tables: dict[str, list[dict[str, str]]] = {}
    lines = iter(text.splitlines())
    for line in lines:
        if copied := re.fullmatch(r'COPY public\.(\w+) \((.*)\) FROM stdin;', line):
            columns = [f'{copied[1]}.{column}' for column in copied[2].split(', ')]
            rows = iter(lines.__next__, '\\.')
            tables[copied[1]] = [dict(zip(columns, row.split('\t'), strict=True)) for row in rows]
        elif not re.match(r'\\(un)?restrict ', line):
            statements.append(line)
    return statements, tables


def owner():
    return urlparse(os.environ['FRIDGE_TEST_POSTGRES_DSN']).username or 'freedomridge'


class Apart(schema_template.Server):
    """The tests' server, its templates under names of their own, and so a lock of their own: neither the suite's
    template nor another run on this server meets them."""

    def __init__(self) -> None:
        super().__init__(os.environ['FRIDGE_TEST_POSTGRES_CONTAINER'], owner())
        self.copies: list[str] = []

    def new(self) -> str:
        self.copies.append(f'_template_copy_{uuid4().hex[:12]}')
        return self.copies[-1]

    def templates(self) -> list[str]:
        """The whole one and what there is of half-made ones."""
        prefix = schema_template.PREFIX
        return self.psql(
            'postgres',
            f"SELECT datname FROM pg_database WHERE starts_with(datname, '{prefix}')",
        ).split()


@pytest.fixture
def apart(database, monkeypatch):
    """An Apart; its templates and the copies it named are dropped afterwards."""
    monkeypatch.setattr(schema_template, 'PREFIX', f'_template_test_{uuid4().hex[:8]}_')
    server = Apart()
    try:
        yield server
    finally:
        for name in [*server.copies, *server.templates()]:
            server.psql('postgres', f'DROP DATABASE IF EXISTS {name} WITH (FORCE)')


def test_a_copy_is_what_the_text_makes(database, apart):
    """Whole dumps of what `make` hands out: every statement, sequence and setting is the same, and every row but in the
    columns of DIFFERS, each of which does differ, and of MAY_DIFFER. Two copies are the same in those as well."""
    make, psql, _, _ = database
    text = schema_template.SCHEMA.read_text()
    run = make('')  # an empty one, and the text run into it as schema_template runs it into the template
    psql(run, text)
    copy, other = make(text), make(text)
    (run_statements, run_tables), (statements, tables) = dump(run), dump(copy)
    assert statements == run_statements
    assert sum('plan_cache_mode' in line and line.startswith('ALTER DATABASE') for line in statements) == 1
    assert dump(other) == (statements, tables)
    assert psql(copy, EXTENSIONS) == psql(run, EXTENSIONS)
    assert tables.keys() == run_tables.keys()
    assert MAY_DIFFER <= {column for rows in tables.values() for row in rows for column in row}
    found = set()
    for table in tables:
        pair = [
            sorted(
                ({k: v for k, v in row.items() if k not in MAY_DIFFER} for row in dumped[table]),
                key=lambda row: [v for k, v in row.items() if k not in DIFFERS],
            )
            for dumped in (tables, run_tables)
        ]
        assert len(pair[0]) == len(pair[1]), table
        found |= {k for one, two in zip(*pair, strict=True) for k in one if one[k] != two[k]}
    assert found == DIFFERS.keys()


def test_what_is_done_to_a_copy_reaches_neither_the_template_nor_another_copy(database, apart):
    make, psql, _, _ = database
    text = schema_template.SCHEMA.read_text()
    copy, other = make(text), make(text)
    before = dump(other)
    psql(
        copy,
        f"""INSERT INTO datasets (name) VALUES ('left behind'); CREATE TABLE left_behind (id INTEGER);
            DELETE FROM schema_migrations; DROP TABLE samples CASCADE;
            ALTER DATABASE {copy} SET plan_cache_mode = auto;""",
    )
    assert dump(copy) != before
    assert dump(other) == before
    assert dump(make(text)) == before


# --- The making, of texts that wait or say who made them ---


def test_many_at_once_get_copies_of_one_template_and_an_older_one_goes(apart):
    apart.copy(apart.new(), 'CREATE TABLE older ();')
    (older,) = apart.templates()
    text = 'CREATE TABLE made AS SELECT gen_random_uuid() AS id;'
    names = [apart.new() for _ in range(8)]
    with ThreadPoolExecutor(len(names)) as pool:
        list(pool.map(lambda name: apart.copy(name, text), names))
    assert len({apart.psql(name, 'SELECT id FROM made') for name in names}) == 1
    (template,) = apart.templates()
    assert template != older
    with pytest.raises(AssertionError, match='not currently accepting connections'):
        apart.psql(template, 'SELECT 1')


def test_after_a_maker_killed_in_the_middle_the_next_one_makes_the_template_whole(apart):
    """The maker is a process of its own, killed while the text runs; the text waits there for as long as a database
    named in it exists."""
    hold = apart.new()
    apart.psql('postgres', f'CREATE DATABASE {hold}')
    text = f"""CREATE TABLE first (); SELECT pg_sleep(120) FROM pg_database WHERE datname = '{hold}';
               CREATE TABLE last ();"""
    maker = subprocess.Popen(
        [
            sys.executable,
            '-c',
            'import sys; from backend.tests import schema_template as made\n'
            'container, user, made.PREFIX, name, text = sys.argv[1:]\n'
            'made.Server(container, user).copy(name, text)',
            apart.container,
            apart.user,
            schema_template.PREFIX,
            apart.new(),
            text,
        ],
        cwd=test_upgrade_paths.ROOT,
    )
    try:
        in_the_middle = (
            'SELECT datname FROM pg_stat_activity '
            f"WHERE starts_with(datname, '{schema_template.PREFIX}') AND wait_event = 'PgSleep'"
        )
        deadline = time.monotonic() + 60
        while not (half := apart.psql('postgres', in_the_middle)):
            assert maker.poll() is None and time.monotonic() < deadline, (
                'the maker never came to the middle of its text'
            )
        maker.send_signal(signal.SIGKILL)
    finally:
        maker.kill()
        maker.wait()
    assert apart.templates() == [half]
    apart.psql('postgres', f'DROP DATABASE {hold}')
    copy = apart.new()
    apart.copy(copy, text)
    assert apart.psql(copy, "SELECT to_regclass('first'), to_regclass('last')") == 'first|last'
    assert len(apart.templates()) == 1 and half not in apart.templates()


def test_a_server_that_refuses_fails_the_test_with_its_words(apart):
    """A user who may not create a database, before there is a template and after."""
    role = f'template_test_{uuid4().hex[:8]}'
    apart.psql('postgres', f'CREATE ROLE {role} LOGIN')
    try:
        refused = schema_template.Server(apart.container, role)
        for _ in range(2):
            name = apart.new()
            with pytest.raises(AssertionError, match='permission denied to create database'):
                refused.copy(name, 'SELECT 1;')
            with pytest.raises(AssertionError, match='does not exist'):
                apart.psql(name, 'SELECT 1')
            apart.copy(apart.new(), 'SELECT 1;')
    finally:
        apart.psql('postgres', f'DROP ROLE {role}')


def test_a_lock_that_is_never_let_go_fails_the_test_and_does_not_hang_it(apart, monkeypatch):
    monkeypatch.setattr(schema_template, 'WAIT', '100ms')
    with schema_template.Session(apart) as session:
        session.run(f"SELECT pg_advisory_lock(hashtextextended('{schema_template.PREFIX}', 0));")
        with pytest.raises(AssertionError, match='(?s)waiting at most 100ms for who makes it.*lock timeout'):
            apart.copy(apart.new(), 'SELECT 1;')
