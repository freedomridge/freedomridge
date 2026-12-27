"""What a revert to a version, and the comparison of a dataset with a version, read: about the version's rows and the
dataset's, once for each statement, and never the version once for each sample. Written from the piece's contract (its
rule 1, rule 2's own ceiling, and the ceiling on the whole of a revert) and from what the release before reads, not from
the change.

Reads are counted, never timed, by two instruments on the same run:
- THE COUNTERS: rows of `version_snapshots` and of `samples` fetched by scans of the tables and of their indexes, from
  the server's own counters (as in test_object_finds_its_image_rows_spec.py), over the whole of a revert: what its
  triggers, foreign keys and functions read as well. Each session of the pool is told to hand in what it has counted
  before the counters are read (counted), and the database is the test's own, so nobody else reads its tables.
- THE PLANS: what the server says each statement of the revert really did (its auto_explain module, loaded for the
  sessions of the pool alone): the rows each scan read, and the rows each step of a plan went through. It tells one
  statement from another without naming any, and it sees what the counters can't: a join on a guess goes through the
  version for each sample out of its memory as well, having read it once.

THE STATE IS PLACED BY THE TEST. Autovacuum is off for both tables from their first row, so only the test's ANALYZE
gives the planner statistics; which datasets and which versions they know is read back from the catalog before each
measured run. Three states, the ordinary one first:
- THE_VERSION_NOT: the dataset analysed and the version not. Somebody makes a version and undoes within the minute.
- NEITHER: the dataset came after the last ANALYZE, and its version too.
- BOTH: both seen.

WHAT IS IN THE TABLES. A large dataset of 85,000 samples, 5,000 of them objects, with a version of its own, always known
to the statistics, and two measured ones: 4,000 images with 8,000 objects, and twice that. Each has two versions, and
the revert is to the first. So a statement that reads one of the tables from end to end reads many times what it may.
(An exact revert beside a dataset without objects, and beside one of the measured ones' own kind, is in
test_exact_revert_beside_its_neighbours_spec.py.)

Each run is made once and asked by several tests, so that each rule fails by itself. A run whose verdict is known at the
smaller size is not made at the larger: a join on a guess there reads four times as much, and takes minutes."""

import asyncio
import contextlib
import json
import os
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any, NamedTuple, Optional
from unittest.mock import AsyncMock
from urllib.parse import urlparse

import asyncpg
import pytest

from backend.database import PLANNING, Database, init_connection
from backend.request_limits import RequestConnection
from backend.routers import datasets, versions
from backend.tests.test_field_registry_postgres import USER

pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)

SCHEMA = Path(__file__).resolve().parents[1] / 'db/schema.sql'
SMALLER, LARGE, LARGER = 1, 2, 3  # the two measured datasets, and the one beside them
IMAGES = {SMALLER: 4_000, LARGER: 8_000}
EACH = 2  # the objects of each image
FIRST_ID = {SMALLER: 1_000_001, LARGE: 1, LARGER: 3_000_001}
SESSIONS = 3  # the pool's
LIMIT = 600  # seconds one run may take, to fail clearly: on the machine's slowest day a right revert takes a few

VERSIONS, SAMPLES = 'version_snapshots', 'samples'
TABLES = (VERSIONS, SAMPLES)

THE_VERSION_NOT = 'the dataset analysed, the version not'
NEITHER = 'neither analysed'
BOTH = 'both analysed'
# What is analysed again after the measured datasets came.
ANALYSED: dict[str, tuple[str, ...]] = {THE_VERSION_NOT: (SAMPLES,), NEITHER: (), BOTH: (SAMPLES, VERSIONS)}

NOTHING = 'nothing changed'
ONE_OBJECT = 'one object deleted, an exact revert'
EVERY_SAMPLE = 'every sample changed'
EVERY_OBJECT = 'every object deleted, and brought back'
COMPARISON = 'the comparison alone'
LISTS = 'the lists of the comparison'


# --- A database of the test's own ---


def dsn_of(name: str) -> str:
    return urlparse(os.environ['FRIDGE_TEST_POSTGRES_DSN'])._replace(path=f'/{name}').geturl()


@contextlib.asynccontextmanager
async def new_database(template: Optional[str] = None) -> AsyncIterator[str]:
    """The name of a new database, a copy of `template` with its rows and its statistics, dropped afterwards."""
    name = f'revert_spec_{uuid.uuid4().hex[:12]}'
    server = await asyncpg.connect(os.environ['FRIDGE_TEST_POSTGRES_DSN'])
    try:
        await server.execute(f'CREATE DATABASE {name}' + (f' TEMPLATE {template}' if template else ''))
        try:
            yield name
        finally:
            await server.execute(f'DROP DATABASE IF EXISTS {name} WITH (FORCE)')
    finally:
        await server.close()


@contextlib.asynccontextmanager
async def app_on(name: str, patched: pytest.MonkeyPatch, **settings: str) -> AsyncIterator[Database]:
    """The app's own functions of datasets and versions on the database `name`, through a pool planned as the app's."""
    database = Database()
    database.pool = await asyncpg.create_pool(
        dsn_of(name),
        min_size=1,
        max_size=SESSIONS,
        init=init_connection,
        connection_class=RequestConnection,
        server_settings={'statement_timeout': f'{LIMIT}s', **PLANNING, **settings},
    )
    for module in (datasets, versions):
        patched.setattr(module, 'db', database)
    patched.setattr(datasets, '_array_columns_cache', None)
    patched.setattr(versions, 'require_free_space', AsyncMock())
    patched.setattr(versions, 'estimate_snapshot_bytes', AsyncMock(return_value=0))
    try:
        yield database
    finally:
        await database.pool.close()


@contextlib.asynccontextmanager
async def set_up(database: Database) -> AsyncIterator[Any]:
    """A session for the test's own bulk writes: the triggers off (the rows it writes hold what they would give), and
    no parallel workers, as the tests' server has little shared memory."""
    async with database.pool.acquire() as connection, connection.transaction():
        await connection.execute('SET LOCAL session_replication_role = replica')
        await connection.execute('SET LOCAL max_parallel_workers_per_gather = 0')
        yield connection


# --- What is laid, once for the file ---

LAY_IMAGES = """
    INSERT INTO samples (id, dataset_id, filepath, media_type, tags, metadata, location, heading, lon, lat)
    SELECT id, $1, 's3://laid/' || id || '.jpg', 'image', '{laid}',
           jsonb_build_object('n', id, 'score', 1.5, 'crop', 'corn'),
           ST_SetSRID(ST_MakePoint(id % 170, id % 80), 4326), id % 360, id % 170, id % 80
      FROM generate_series($2::int, $2::int + $3::int - 1) id"""
# Object n is of image n / each: an image's objects lie side by side, as an importer sends them.
LAY_OBJECTS = """
    INSERT INTO samples (id, dataset_id, filepath, media_type, tags, metadata, parent_id)
    SELECT id, $1, 's3://laid/' || id || '.jpg', 'object', '{laid}',
           jsonb_build_object('parent_id', image, 'score', 1.5, 'label', 'weed'), image
      FROM (SELECT $4::int + n AS id, $2::int + n / $5::int AS image
              FROM generate_series(0, $3::int * $5::int - 1) n) laid"""
LAY_FIELDS = """
    INSERT INTO dataset_fields (dataset_id, field_name, field_type)
    SELECT $1, name, type FROM unnest('{n,score,crop,parent_id,label}'::text[],
                                      '{number,number,string,number,string}'::text[]) AS f(name, type)"""


LAY_OTHERS = (
    "INSERT INTO datasets (id, name) SELECT 10000 + n, 'other ' || n FROM generate_series(1, $1::int) n",
    """INSERT INTO dataset_versions (dataset_id, name, sample_count, snapshot_format, dataset_snapshot, saved_views)
       SELECT 10000 + n, 'empty', 0, 3, '{"field_registry_version": 1, "fields": []}', '[]'
         FROM generate_series(1, $1::int) n""",
    """INSERT INTO dataset_fields (dataset_id, field_name, field_type)
       SELECT 10000 + n, name, 'number' FROM generate_series(1, $1::int) n, unnest('{n,score}'::text[]) name""",
)


def first_object(dataset_id: int) -> int:
    return FIRST_ID[dataset_id] + 500_000


async def lay(database: Database, dataset_id: int, images: int, each: int, alone: int = 0) -> None:
    """`images` images with `each` objects each, and `alone` images without."""
    await database.execute(LAY_FIELDS, dataset_id)
    async with set_up(database) as connection:
        first = FIRST_ID[dataset_id]
        await connection.execute(LAY_IMAGES, dataset_id, first, images + alone)
        await connection.execute(LAY_OBJECTS, dataset_id, first, images, first_object(dataset_id), each)


async def version(dataset_id: int, name: str) -> int:
    return (await versions.create_version(dataset_id, versions.CreateVersionRequest(name=name)))['id']


@contextlib.asynccontextmanager
async def laid_out(
    images: dict[int, int],
    others: int = 0,
    large: tuple[int, int, int] = (5_000, 1, 75_000),
) -> AsyncIterator[str]:
    """A database with the large dataset and its version, both analysed, and after them the measured datasets, `images`
    of each, with their two versions, which the statistics have not seen. `others`: so many datasets more, empty, each
    with fields and a version, as an installation of some age has. `large`: the images of the large dataset that have
    objects, how many each, and its images without."""
    async with new_database() as name:
        with pytest.MonkeyPatch.context() as patched:
            async with app_on(name, patched, max_parallel_workers_per_gather='0') as database:
                await database.execute(SCHEMA.read_text())
                for table in TABLES:
                    await database.execute(f'ALTER TABLE {table} SET (autovacuum_enabled = false)')
                await database.execute(
                    """INSERT INTO datasets (id, name, is_global, everyone_level)
                       SELECT id, 'laid ' || id, TRUE, 3 FROM generate_series(1, 3) id""",
                )
                async with set_up(database) as connection:
                    for statement in LAY_OTHERS:
                        await connection.execute(statement, others)
                await lay(database, LARGE, *large)
                await version(LARGE, 'the large one')
                for table in (*TABLES, 'datasets', 'dataset_versions', 'dataset_fields'):
                    await database.execute(f'ANALYZE {table}')
                for dataset_id, count in images.items():
                    await lay(database, dataset_id, count, EACH)
                    await version(dataset_id, 'ours')
                    await version(dataset_id, 'a second')
        yield name


@pytest.fixture(scope='module')
def laid() -> Iterator[str]:
    """The name of the database every run copies."""
    with asyncio.Runner() as runner:
        there = laid_out(IMAGES)
        yield runner.run(there.__aenter__())
        runner.run(there.__aexit__(None, None, None))


# --- The state ---

# The datasets or versions the planner's statistics know.
KNOWN = """
    SELECT most_common_vals::text::int[] FROM pg_stats
     WHERE schemaname = current_schema() AND tablename = $1 AND attname = $2"""


async def place(database: Database, state: str) -> None:
    for table in ANALYSED[state]:
        await database.execute(f'ANALYZE {table}')


async def require_state(database: Database, state: str) -> None:
    """The statistics know what the state says and nothing more, asked of the catalog."""
    laid_versions = "SELECT id, dataset_id FROM dataset_versions WHERE name NOT LIKE 'auto-%'"
    owners = {row['id']: row['dataset_id'] for row in await database.fetch(laid_versions)}
    known = {
        SAMPLES: set(await database.fetchval(KNOWN, SAMPLES, 'dataset_id')),
        VERSIONS: set(await database.fetchval(KNOWN, VERSIONS, 'version_id')),
    }
    seen = ANALYSED[state]
    assert known == {
        SAMPLES: set(owners.values()) if SAMPLES in seen else {LARGE},
        VERSIONS: {number for number, owner in owners.items() if VERSIONS in seen or owner == LARGE},
    }


# --- The two instruments ---

# Every statement's plan with what it did, told to the client that sent it: rows, not times.
EXPLAINING = {
    'session_preload_libraries': 'auto_explain',
    'auto_explain.log_min_duration': '0',
    'auto_explain.log_analyze': 'on',
    'auto_explain.log_timing': 'off',
    'auto_explain.log_format': 'json',
    'auto_explain.log_parameter_max_length': '0',
    'client_min_messages': 'log',
}
COUNTERS = """
    SELECT relname, seq_tup_read + idx_tup_fetch AS read, n_tup_ins + n_tup_upd AS written FROM pg_stat_user_tables
     WHERE schemaname = current_schema() AND relname = ANY($1::text[])"""


class Statement(NamedTuple):
    query: str
    read: dict[str, int]  # by table, the rows its scans read
    widest: int  # the most rows a step of its plan went through

    def looks(self, table: str) -> int:
        """How many times its text names the table to read it, or to find what it changes there."""
        return len(re.findall(rf'\b(?:FROM|JOIN|UPDATE)\s+{table}\b', self.query, re.IGNORECASE))

    def __str__(self) -> str:
        return ' '.join(self.query.split())[:110]


def steps(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield plan
    for below in plan.get('Plans', []):
        yield from steps(below)


def went_through(step: dict[str, Any]) -> int:
    """The rows a step gave and those it looked at and left out, in all of its runs (the server says them for one)."""
    left_out = sum(value for name, value in step.items() if name.startswith('Rows Removed by'))
    return round((step.get('Actual Rows', 0) + left_out) * step.get('Actual Loops', 0))


def said(plan: dict[str, Any]) -> Statement:
    every = list(steps(plan['Plan']))
    read = {
        table: sum(
            went_through(step)
            for step in every
            if step.get('Relation Name') == table and step['Node Type'].endswith('Scan')
        )
        for table in TABLES
    }
    return Statement(plan['Query Text'], read, max(went_through(step) for step in every))


class Listening:
    """The app's pool, whose sessions hand on the plan the server says of each statement."""

    def __init__(self, pool: Any):
        self.pool = pool
        self.statements: list[Statement] = []

    def heard(self, _: Any, message: Any) -> None:
        _, found, plan = message.message.partition('plan:\n')
        if found:
            self.statements.append(said(json.loads(plan)))

    @contextlib.asynccontextmanager
    async def acquire(self, **options: Any) -> AsyncIterator[Any]:
        async with self.pool.acquire(**options) as connection:
            connection.add_log_listener(self.heard)
            try:
                yield connection
            finally:
                connection.remove_log_listener(self.heard)


async def counted(pool: Any) -> dict[str, tuple[int, int]]:
    """By table, the rows read and written so far, what each of the pool's sessions has not handed in yet included."""
    held = [await pool.acquire() for _ in range(pool.get_max_size())]
    try:
        for connection in held:
            await connection.execute('SELECT pg_stat_force_next_flush()')
        rows = await held[0].fetch(COUNTERS, list(TABLES))
    finally:
        for connection in held:
            await pool.release(connection)
    return {row['relname']: (row['read'], row['written']) for row in rows}


class Run(NamedTuple):
    held: int  # the version's rows
    there: int  # the dataset's, or the version's where it has more
    read: dict[str, int]  # by table, over the whole of it
    written: int  # rows of samples
    statements: list[Statement]
    answer: Any

    def __str__(self) -> str:
        whole = ', '.join(f'{read:,} of {table} ({read / self.held:.2f} a row)' for table, read in self.read.items())
        lines = [f'{self.held:,} rows in the version; read {whole}; {self.written:,} rows of samples written']
        for statement in self.statements:
            if max(statement.widest, *statement.read.values()) >= self.held / 2:
                reads = ' '.join(f'{table}={statement.read[table]:,}' for table in TABLES)
                lines.append(f'    {reads} widest step={statement.widest:,}  {statement}')
        return '\n'.join(lines)


async def run(database: Database, held: int, work: Callable[[], Awaitable[Any]], there: int = 0) -> Run:
    pool = database.pool
    before = await counted(pool)
    listening: Any = Listening(pool)
    database.pool = listening
    try:
        answer = await work()
        await asyncio.sleep(0)  # what the server said last is handed on in the loop's next turn
    finally:
        database.pool = pool
    after = await counted(pool)
    assert listening.statements, 'the server said nothing of what the statements did'
    return Run(
        held,
        max(held, there),
        {table: after[table][0] - before[table][0] for table in TABLES},
        after[SAMPLES][1] - before[SAMPLES][1],
        listening.statements,
        answer,
    )


# --- The kinds of revert, each made at both sizes in the three states ---


class Kind(NamedTuple):
    since: Optional[str]  # what happened to the dataset ($1) since the version
    ask: Callable[[int, int], Awaitable[Any]]
    written: Callable[[int], int]  # the rows of samples that differ from the version, of so many images


def revert(**choices: bool) -> Callable[[int, int], Awaitable[Any]]:
    return lambda dataset_id, version_id: versions.revert_to_version(dataset_id, version_id, user=USER, **choices)


async def lists(dataset_id: int, version_id: int) -> list[int]:
    """How many samples were added, removed and changed, as the page lists them."""
    kinds = ('added', 'removed', 'modified')
    answers = [await versions.diff_current_samples(dataset_id, version_id, kind) for kind in kinds]
    return [len(answer['sample_ids']) for answer in answers]


GONE = "DELETE FROM samples WHERE id = (SELECT max(id) FROM samples WHERE dataset_id = $1 AND media_type = 'object')"
KINDS = {
    NOTHING: Kind(None, revert(), lambda images: 0),
    # The first harm the timed runs showed, in the state NEITHER: a revert after one object was deleted.
    ONE_OBJECT: Kind(GONE, revert(exact_membership=True), lambda images: 1),
    EVERY_SAMPLE: Kind(
        """UPDATE samples SET metadata = metadata || '{"score": 2.5}' WHERE dataset_id = $1""",
        revert(),
        lambda images: images * (1 + EACH),
    ),
    EVERY_OBJECT: Kind(
        "DELETE FROM samples WHERE dataset_id = $1 AND media_type = 'object'",
        revert(restore_deleted=True),
        lambda images: images * EACH,
    ),
    # The comparison's counts, and the samples behind them, by the same conditions: what a page shows of each count.
    COMPARISON: Kind(GONE, versions.diff_current, lambda images: 0),
    LISTS: Kind(GONE, lists, lambda images: 0),
}
REVERTS = (NOTHING, ONE_OBJECT, EVERY_SAMPLE, EVERY_OBJECT)

# A run at the smaller size that read more than this for each row of the version has told what it is.
TOLD = 100


async def made(template: str, state: str, kind: str) -> dict[int, Run]:
    """The runs of one kind in one state, by dataset."""
    since, ask, _ = KINDS[kind]
    runs: dict[int, Run] = {}
    with pytest.MonkeyPatch.context() as patched:
        async with (
            asyncio.timeout(LIMIT),
            new_database(template) as name,
            app_on(name, patched, **EXPLAINING) as database,
        ):
            for dataset_id in IMAGES if since else ():
                async with set_up(database) as connection:
                    await connection.execute(since, dataset_id)
            await place(database, state)
            for dataset_id, images in IMAGES.items():
                if told(runs):
                    break
                await require_state(database, state)
                ours = await database.fetchval(
                    "SELECT id FROM dataset_versions WHERE dataset_id = $1 AND name = 'ours'",
                    dataset_id,
                )
                held = images * (1 + EACH)
                runs[dataset_id] = await run(database, held, lambda: ask(dataset_id, ours))
                print(f'{state}; {kind}: {runs[dataset_id]}')
    return runs


Measured = Callable[[str, str], dict[int, Run]]


@pytest.fixture(scope='module')
def measured(laid) -> Measured:
    """measured(state, kind): the runs, made once."""
    done: dict[tuple[str, str], Any] = {}

    def runs_of(state: str, kind: str) -> dict[int, Run]:
        if (state, kind) not in done:
            try:
                done[state, kind] = asyncio.run(made(laid, state, kind))
            except Exception as error:
                done[state, kind] = error
        found = done[state, kind]
        if isinstance(found, Exception):
            raise AssertionError(f'the run was not made: {type(found).__name__}: {found}') from found
        return found

    return runs_of


states = pytest.mark.parametrize('state', list(ANALYSED))
kinds = pytest.mark.parametrize('kind', list(KINDS))


# --- Rule 1: no statement joins the version on a guess ---

# What each statement may read of a table each time it names it, in the rows of the version or of the dataset (they are
# the same in this file, but for the one object): once, by a scan or by a look-up for each row.
ONCE = 1.1
# What any step of a plan may go through, in the same rows: a sample's few keys and tags are rows of a step as well.
FEW = 20


def told(runs: dict[int, Run]) -> bool:
    """A run at the smaller size has shown what it is: the larger is not made."""
    return any(max(done.read.values()) > TOLD * done.held for done in runs.values())


def over(runs: dict[int, Run], fault: Callable[[Run, Statement], Optional[str]]) -> list[str]:
    """What `fault` finds in the statements of the runs, each with the size of its version."""
    found = []
    for done in runs.values():
        for statement in done.statements:
            what = fault(done, statement)
            if what:
                found.append(f'a version of {done.held:,} rows: {what}: {statement}')
    return found


def reads_the_version_too_often(done: Run, statement: Statement) -> Optional[str]:
    read, looks = statement.read[VERSIONS], statement.looks(VERSIONS)
    most = ONCE * max(looks, 1) * done.held
    return f'{read:,} rows of {VERSIONS} read, named {looks} times (at most {most:,.0f})' if read > most else None


def goes_through_too_much(done: Run, statement: Statement) -> Optional[str]:
    most = FEW * done.held
    return f'a step goes through {statement.widest:,} rows (at most {most:,})' if statement.widest > most else None


def reads_samples_too_often(done: Run, statement: Statement) -> Optional[str]:
    if not statement.looks(VERSIONS):
        return None
    read, looks = statement.read[SAMPLES], statement.looks(SAMPLES)
    most = ONCE * max(looks, 1) * done.there
    return f'{read:,} rows of {SAMPLES} read, named {looks} times (at most {most:,.0f})' if read > most else None


@states
@kinds
def test_1_each_statement_reads_the_version_once_each_time_it_names_it(measured, state, kind):
    """The table holds other versions: a statement that ends the join on a guess by reading the table from end to end
    is over the ceiling as well. The finding of the rows that differ and the count for the answer are such statements
    too (rule 2's own ceiling, and rule 4's)."""
    assert not over(measured(state, kind), reads_the_version_too_often)


@states
@kinds
def test_1_no_statement_goes_through_the_version_for_each_sample(measured, state, kind):
    """In the table or out of its memory: no step of any plan goes through more than a few times the version's rows.
    (Once for each sample is 12,000 times, and 24,000.)"""
    assert not over(measured(state, kind), goes_through_too_much)


@states
@kinds
def test_1_a_statement_that_reads_the_version_reads_the_datasets_samples_once(measured, state, kind):
    """`samples` holds other datasets as the other table holds other versions (the contract's 3c, should 1): a statement
    that looks for the version's samples reads its dataset's, or looks each up, and never everybody's."""
    assert not over(measured(state, kind), reads_samples_too_often)


@states
@kinds
def test_1_twice_the_objects_read_about_twice_as_much(measured, state, kind):
    runs = measured(state, kind)
    assert list(runs) == list(IMAGES), f'known at the smaller size already: {runs[SMALLER]}'
    for table in TABLES:
        smaller, larger = (runs[dataset_id].read[table] for dataset_id in IMAGES)
        assert larger <= 2.5 * smaller, f'{larger:,} rows of {table} read for {smaller:,} at half the size'


# --- The whole of a revert (the contract's 3c, should 3) ---

# What the release before reads once the statistics have seen both, by kind and dataset: rows of version_snapshots and
# of samples. (Where samples come back, and in the lists, it reads the samples of every dataset for a statement or two:
# that is for test_1_a_statement_that_reads_the_version_reads_the_datasets_samples_once to refuse. For the objects that
# lose an image an exact revert names the version twice. It reads it twice, or once and looks some up, 4 or 8 of the 24
# thousand rows fewer, as the neighbour and the lot will have it: the figure here is with the version read twice.)
MAIN_READS = {
    NOTHING: {SMALLER: (36_000, 60_004), LARGER: (72_000, 120_004)},
    ONE_OBJECT: {SMALLER: (72_000, 218_002), LARGER: (144_000, 286_004)},
    EVERY_SAMPLE: {SMALLER: (36_000, 60_004), LARGER: (72_000, 120_004)},
    EVERY_OBJECT: {SMALLER: (36_000, 145_002), LARGER: (72_000, 201_002)},
    COMPARISON: {SMALLER: (48_000, 60_003), LARGER: (96_000, 120_003)},
    LISTS: {SMALLER: (36_000, 36_003), LARGER: (72_000, 169_002)},
}
# How many times the version's rows may come on top, in each table, for what the finding of the rows that differ and the
# count for the answer bring: the count may be a statement of its own.
MORE = {VERSIONS: 1, SAMPLES: 1}
# ANALYZE looks at rows drawn by lot, so a plan, and with it a count, may differ a little from run to run.
BY_LOT = 1.05


@states
@kinds
def test_3c_the_whole_reads_no_more_than_it_did_analysed_and_once_the_version(measured, state, kind):
    for dataset_id, done in measured(state, kind).items():
        for table, before in zip(TABLES, MAIN_READS[kind][dataset_id]):
            most = BY_LOT * before + MORE[table] * done.held
            assert done.read[table] <= most, (
                f'{IMAGES[dataset_id] * EACH:,} objects: {done.read[table]:,} rows of {table} read, at most {most:,.0f}'
            )


# --- Rule 2 at these sizes: only the rows that differ are written ---


@states
@pytest.mark.parametrize('kind', REVERTS)
def test_2_a_revert_writes_as_many_rows_as_differ(measured, state, kind):
    """None, one, every sample, or every object, which comes back (its image is there, so it is written once). Which
    rows they are, and which columns can make them differ: test_revert_writes_what_differs_spec.py."""
    for dataset_id, done in measured(state, kind).items():
        differ = KINDS[kind].written(IMAGES[dataset_id])
        assert done.written == differ, f'{done.written:,} rows of samples written, where {differ:,} differ'


@states
@pytest.mark.parametrize('kind', REVERTS)
def test_4_at_these_sizes_the_answer_counts_the_versions_rows_that_were_still_there(measured, state, kind):
    for dataset_id, done in measured(state, kind).items():
        came = {ONE_OBJECT: 1, EVERY_OBJECT: IMAGES[dataset_id] * EACH}.get(kind, 0)
        counts = tuple(done.answer[f'samples_{what}'] for what in ('reverted', 'restored', 'removed'))
        assert counts == (done.held - came, came, 0)
