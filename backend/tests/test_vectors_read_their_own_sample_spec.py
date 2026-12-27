"""A vector's arrival reads its own sample and no more, whichever writer of the product brings it. Written from the
piece's contract (its rules for the vectors) and from what the code did before it, not from its code.

The writers, each driven through its own door: the ingest with vectors (add_samples), the vector upload, the patch
vector upload, the patch import job (its handler and its publication, on Parquet files in a fake bucket) and a mirror's
sync (the real sync, one database playing both parts, as test_follower_sync does).

Reads are counted, never timed: rows of `samples` fetched, from the server's counters, as in
test_ingest_reads_its_own_rows_spec.py, which also says how the state of the table's statistics is placed. For the
three uploads the whole request is counted, its own check of the ids included. For the import and the sync it is the
statements that write the vectors: what a step reads first (the files' paths matched to samples, the primary's pages)
is not a vector's arrival.

A vector is written for the newest images, so that a look that goes through the dataset shows all it reads. The bound of
six rows a vector is asked of two vectors a request beside a table past 4 MB, and of one a request in a small table
never analysed: there the triggers' own statements scan the table for several vectors at once, before this piece as
after it, until the next ANALYZE."""

import asyncio
import json
import os
import uuid
from unittest.mock import AsyncMock

import asyncpg
import numpy as np
import pytest
from fastapi import HTTPException

from backend import follower_sync, job_queue, patch_import, sample_ingest
from backend.routers import datasets, embeddings, followers
from backend.schema_check import FUNCTIONS_SQL, expected_functions, function_statements, stale_functions
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_follower_sync import publish, setup, sync
from backend.tests.test_ingest_reads_its_own_rows_spec import Upload, images, run
from backend.tests.test_patch_import import PATH, FakeS3, parquet

registry_database = registry_helpers.registry_database
USER = registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)

VALUES = 4  # a vector's length
MOST = 6  # rows of `samples` a vector may cost: its key's check, and its triggers' looks at its sample
# The rows of `samples` the asking connection has read and not yet reported, its open transaction's among them.
READ_HERE = "SELECT seq_tup_read + idx_tup_fetch FROM pg_stat_xact_user_tables WHERE relid = 'samples'::regclass"


def vector(n):
    return [1.0, float(n % 97), 0.0, 0.0]


class Writer:
    """One of the product's writers of vectors, and the dataset it writes to: images without vectors come in bulk
    (`grow`), then the newest get theirs, so many a request (`write`)."""

    pool_size = 1
    dataset_id = 2
    beside = 1  # the dataset that is there before

    def __init__(self, database, monkeypatch):
        self.database = database
        self.monkeypatch = monkeypatch
        self.upload = Upload(database)

    async def begin(self):
        await self.upload.begin()
        self.monkeypatch.setattr(embeddings, 'require_free_space', AsyncMock())

    async def grow(self, count):
        """Until the dataset holds `count` images."""
        held = await self.database.fetchval('SELECT count(*) FROM samples WHERE dataset_id = $1', self.dataset_id)
        assert held < count
        await self.upload.grow(count - held, dataset_id=self.dataset_id)

    async def newest(self, count, dataset_id=None):
        rows = await self.database.fetch(
            'SELECT id, filepath FROM samples WHERE dataset_id = $1 ORDER BY id DESC LIMIT $2',
            dataset_id or self.dataset_id,
            count,
        )
        return [(row['id'], row['filepath']) for row in reversed(rows)]

    async def stored(self) -> int:
        query = 'SELECT count(*) FROM embeddings WHERE dataset_id = $1'
        return await self.database.fetchval(query, self.dataset_id)

    async def request(self, pair):
        """One request: a vector for each of these images."""
        raise NotImplementedError

    async def write(self, count, each=2) -> int:
        """Vectors for the `count` newest images, `each` a request: the rows of `samples` read."""
        newest = await self.newest(count)
        return await self.upload.reads_of(*(self.request(newest[n : n + each]) for n in range(0, count, each)))


class Ingest(Writer):
    """Its images are new: they come with their vectors."""

    sent = 0

    async def request(self, pair):
        self.sent += 1
        samples = images(f'with-vectors-{self.sent}', len(pair))
        for n, sample in enumerate(samples):
            sample['embeddings'] = {'clip': vector(n)}
        payload = {'samples': samples, 'on_duplicate': 'skip'}
        return await datasets.add_samples(self.dataset_id, payload, user=USER)


class VectorUpload(Writer):
    async def request(self, pair):
        rows = [embeddings.EmbeddingUpload(sample_id=sample_id, vector=vector(sample_id)) for sample_id, _ in pair]
        return await embeddings.upload_embeddings(self.dataset_id, rows, user=USER)


class PatchUpload(Writer):
    async def request(self, pair):
        rows = [
            embeddings.PatchEmbeddingUpload(sample_id=sample_id, vector=vector(sample_id), patch_scale='1x1')
            for sample_id, _ in pair
        ]
        return await embeddings.upload_patch_embeddings(self.dataset_id, rows, user=USER)


class InATransaction(Writer):
    """A writer whose vectors are written inside a transaction that others open: `around` is called there, with the
    connection and the write itself."""

    def __init__(self, database, monkeypatch):
        super().__init__(database, monkeypatch)
        self.around = self.count
        self.read = 0
        self.sessions: set[int] = set()

    async def count(self, connection, call):
        self.sessions.add(await connection.fetchval('SELECT pg_backend_pid()'))
        before = await connection.fetchval(READ_HERE)
        await call()
        self.read += await connection.fetchval(READ_HERE) - before


class PatchImport(InATransaction):
    """A job for each write: a file a step, each image one tile."""

    jobs = 0

    async def begin(self):
        await super().begin()
        self.monkeypatch.setattr(patch_import, 'require_free_space', AsyncMock())
        self.monkeypatch.setattr(patch_import, 'FILES_PER_STEP', 1)

    async def import_files(self, files):
        self.jobs += 1
        path = f'{PATH}{self.jobs}/'
        info = {'scale': '1x1', 'shape': [1, VALUES], 'dtype': 'float32'}
        objects = {f'{path}{n:03}.parquet': data for n, data in enumerate(files)}
        fake = FakeS3({f'{path}info.json': json.dumps(info).encode(), **objects})
        self.monkeypatch.setattr(patch_import, 's3_client', AsyncMock(return_value=fake))
        request = embeddings.PatchVectorImport(prefix=f's3://patch-bucket/{path}', build_indexes=False)
        answer = await embeddings.import_patch_vectors(self.dataset_id, request, user=USER)
        assert answer.status_code == 202
        kinds = [patch_import.KIND]
        job = await job_queue.claim_job(self.database.pool, 'vectors-spec', kinds=kinds, lease_seconds=600)
        assert job is not None and str(job['id']) == json.loads(answer.body)['job_id']
        step = patch_import.handler(self.database.pool)
        for _ in range(len(files) + 3):
            result = await step(job)
            write = result.publish
            assert write is not None

            async def published(connection, write=write):
                await self.around(connection, lambda: write(connection))

            result.publish = published
            job = await publish(self.database, job, result)
            if result.finished:
                assert (job['state'], job['result']['files']) == ('succeeded', len(files))
                return
        raise AssertionError('The import did not finish')

    def file(self, pair):
        rows = [(path, np.array([vector(sample_id)], dtype=np.float32)) for sample_id, path in pair]
        return parquet(rows, width=VALUES, scale='1x1')

    async def request(self, pair):
        await self.import_files([self.file(pair)])

    async def write(self, count, each=2) -> int:
        newest = await self.newest(count)
        self.read = 0
        everything = await self.upload.reads_of(
            self.import_files([self.file(newest[n : n + each]) for n in range(0, count, each)]),
        )
        # Not a vector's arrival, so said and not judged: the files' paths matched to the dataset's samples.
        print(f'the patch import, outside its writes: {everything - self.read} rows of samples read for {count} images')
        return self.read


class MirrorSync(InATransaction):
    """Dataset 1 is the primary's and grows there; the sync brings its images and then their vectors into its mirror
    beside it. A sync for each request's vectors."""

    pool_size = 2
    beside = 2
    primary = 1
    link = 0

    async def begin(self):
        await super().begin()
        _, self.link = await setup(self.monkeypatch, self.database)
        follower = await self.database.fetchval('SELECT id FROM followers')
        await followers.follow_dataset(follower, self.primary, followers.FollowOptions(tags='both'), user=USER)
        write_vectors = follower_sync.write_vectors

        async def written(connection, dataset_id, named, vectors):
            def call():
                return write_vectors(connection, dataset_id, named, vectors)

            await (self.around(connection, call) if vectors else call())

        self.monkeypatch.setattr(follower_sync, 'write_vectors', written)

    async def grow(self, count):
        held = await self.database.fetchval('SELECT count(*) FROM samples WHERE dataset_id = $1', self.primary)
        await self.upload.grow(count - held, dataset_id=self.primary)
        await sync(self.database, self.link)
        self.dataset_id = await self.database.fetchval('SELECT dataset_id FROM mirrors')
        query = 'SELECT count(*) FROM samples WHERE dataset_id = $1'
        assert await self.database.fetchval(query, self.dataset_id) == count

    async def request(self, pair):
        await self.database.execute(
            """INSERT INTO embeddings (dataset_id, sample_id, field_name, vector)
               SELECT $1, id, 'clip', '[1,0,0,0]' FROM unnest($2::int[]) id""",
            self.primary,
            [sample_id for sample_id, _ in pair],
        )
        await sync(self.database, self.link)

    async def write(self, count, each=2) -> int:
        newest = await self.newest(count, self.primary)
        self.read = 0
        for n in range(0, count, each):
            await self.request(newest[n : n + each])
        return self.read


WRITERS: dict[str, type[Writer]] = {
    'the ingest': Ingest,
    'the vector upload': VectorUpload,
    'patch vectors': PatchUpload,
    'the patch import': PatchImport,
    "a mirror's sync": MirrorSync,
}
every_writer = pytest.mark.parametrize('name', list(WRITERS))


async def one_session(writer):
    """The vectors were all written by one session, so a plan it kept was kept from the first to the last."""
    if isinstance(writer, InATransaction):
        assert len(writer.sessions) == 1, writer.sessions
    else:
        assert (await writer.upload.facts())['session'] == writer.upload.session


# --- V1: a vector's arrival reads its own sample and no more ---


@every_writer
def test_a_vector_reads_only_its_own_sample_in_a_new_dataset_beside_a_large_one(registry_database, monkeypatch, name):
    """30,000 samples of another dataset are there and analysed, more than 4 MB of them; then a new dataset comes, which
    the statistics do not know. Its vectors cost the same few rows when it holds 16 images, 1,000 and 3,000; and so they
    do (which shows that the bound can be met at these sizes) once the table is analysed again."""
    each = 10
    read: dict[str, int] = {}

    async def scenario(database):
        writer = WRITERS[name](database, monkeypatch)
        await writer.begin()
        await writer.upload.grow(30_000, dataset_id=writer.beside)
        await writer.upload.analyse()
        assert (await writer.upload.facts())['pages'] * 8192 > 4 * 1024 * 1024
        for size in (16, 1_000, 3_000):
            await writer.grow(size)
            read[f'at {size} images'] = await writer.write(each)
        await writer.grow(3_100)
        await writer.upload.analyse()
        analysed = await writer.write(each)
        assert await writer.stored() == 4 * each
        await one_session(writer)
        print(f'{name}: rows of samples read for {each} vectors: {read}, analysed now: {analysed}')
        assert analysed <= MOST * each
        over = {when: f'{rows / each:.1f} rows a vector' for when, rows in read.items() if rows > MOST * each}
        assert not over, f'{name}, at most {MOST} rows a vector: {over}'

    run(registry_database, scenario, pool_size=WRITERS[name].pool_size)


@every_writer
def test_a_vector_reads_only_its_own_sample_in_a_first_upload_never_analysed(registry_database, monkeypatch, name):
    """The session writes its first vectors when the table holds 16 images, and goes on as the dataset grows to 1,000
    and 3,000, never analysed, one vector a request: a plan that was right for a table of one page is not used on a
    larger one."""
    each = 10
    read: dict[str, int] = {}

    async def scenario(database):
        writer = WRITERS[name](database, monkeypatch)
        await writer.begin()
        await writer.grow(16)
        await writer.write(16, 1)
        for size in (1_000, 3_000):
            await writer.grow(size)
            read[f'at {size} images'] = await writer.write(each, 1)
        assert await writer.stored() == 16 + 2 * each
        await one_session(writer)
        assert (await writer.upload.facts())['seen'] == -1
        print(f'{name}, never analysed: rows of samples read for {each} vectors: {read}')
        over = {when: f'{rows / each:.1f} rows a vector' for when, rows in read.items() if rows > MOST * each}
        assert not over, f'{name}, at most {MOST} rows a vector: {over}'

    run(registry_database, scenario, pool_size=WRITERS[name].pool_size)


@pytest.mark.parametrize('name', ['the vector upload', 'patch vectors'])
def test_the_check_of_the_ids_reads_each_ids_own_row(registry_database, monkeypatch, name):
    """The two uploads look up, before they write, whether the ids belong to the dataset. For a new dataset of some
    1,000 images beside a large analysed one, a request of 32 vectors and one of 100 cost no more a vector than one of
    two does: that look reads a row an id, not the dataset once a request."""

    async def scenario(database):
        writer = WRITERS[name](database, monkeypatch)
        await writer.begin()
        await writer.upload.grow(30_000, dataset_id=writer.beside)
        await writer.upload.analyse()
        read = {}
        for each, size in ((32, 1_000), (100, 1_100)):
            await writer.grow(size)
            read[each] = await writer.write(each, each) / each
        assert await writer.stored() == 132
        await one_session(writer)
        print(f'{name}, beside a large dataset: rows a vector by the vectors a request holds: {read}')
        over = {each: rows for each, rows in read.items() if rows > MOST}
        assert not over, f'{name}, at most {MOST} rows a vector, by the vectors a request holds: {over}'

    run(registry_database, scenario, pool_size=WRITERS[name].pool_size)


@pytest.mark.parametrize('each', [32, 100])
@pytest.mark.parametrize('name', ['the vector upload', 'patch vectors'])
def test_the_check_of_the_ids_reads_a_small_table_at_most_once_a_request(registry_database, monkeypatch, name, each):
    """In a table of 1,000 images never analysed that look read the whole table once a request before this piece, and
    may still, until the next ANALYZE: that much, and four rows a vector beside it, but no more."""

    async def scenario(database):
        writer = WRITERS[name](database, monkeypatch)
        await writer.begin()
        await writer.grow(16)
        await writer.write(16, 1)
        await writer.grow(1_000)
        read = await writer.write(each, each)
        assert await writer.stored() == 16 + each
        await one_session(writer)
        assert (await writer.upload.facts())['seen'] == -1
        print(f'{name}, {each} a request at 1,000 images, never analysed: {read / each:.2f} rows a vector')
        assert read <= 1_000 + 4 * each, f'{name}, {each} a request: {read} rows'

    run(registry_database, scenario, pool_size=WRITERS[name].pool_size)


# --- V2: only the dataset's own partition is locked ---

MORE_DATASETS = """
    SELECT setval(pg_get_serial_sequence('datasets', 'id'), 10);
    INSERT INTO datasets (name) SELECT 'more-' || g FROM generate_series(1, 20) g"""
PARTITION_LOCKS = """
    SELECT DISTINCT c.relname::text AS partition, l.mode FROM pg_locks l JOIN pg_class c ON c.oid = l.relation
      JOIN pg_inherits i ON i.inhrelid = c.oid AND i.inhparent = 'embeddings'::regclass
     WHERE l.pid = pg_backend_pid()"""
# At the end of each statement that inserts vectors, after its own triggers (they fire in the order of their names):
# the dataset it wrote to, and the locks its transaction holds on partitions of embeddings.
NOTE_LOCKS = f"""
    CREATE TABLE locks_seen (dataset_id INTEGER, partition TEXT, mode TEXT);
    CREATE FUNCTION note_locks() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        INSERT INTO locks_seen
        SELECT written.dataset_id, held.partition, held.mode
          FROM (SELECT DISTINCT dataset_id FROM vectors_written) written CROSS JOIN ({PARTITION_LOCKS}) held;
        RETURN NULL;
    END $$;
    CREATE TRIGGER zz_note_locks AFTER INSERT ON embeddings REFERENCING NEW TABLE AS vectors_written
        FOR EACH STATEMENT EXECUTE FUNCTION note_locks();"""


@every_writer
def test_a_writer_of_vectors_locks_only_its_datasets_partition(registry_database, monkeypatch, name):
    """Among 22 partitions and more, over eight requests of one session (past the five after which a statement's plan
    may be kept): its own dataset's partition, in the modes the insert and the pending rows' key check take. The sync
    also reads the vectors its mirror holds."""
    modes = ['RowExclusiveLock', 'RowShareLock']
    if name == "a mirror's sync":
        modes = ['AccessShareLock', *modes]

    async def scenario(database):
        await database.execute(MORE_DATASETS)
        writer = WRITERS[name](database, monkeypatch)
        await writer.begin()
        await database.execute(NOTE_LOCKS)
        await writer.grow(16)
        await writer.write(16)
        rows = await database.fetch(
            'SELECT DISTINCT partition, mode FROM locks_seen WHERE dataset_id = $1 ORDER BY 1, 2',
            writer.dataset_id,
        )
        print(f'{name}: {[tuple(row) for row in rows]}')
        partitions = "SELECT count(*) FROM pg_inherits WHERE inhparent = 'embeddings'::regclass"
        assert await database.fetchval(partitions) >= 22
        assert [tuple(row) for row in rows] == [(f'embeddings_d{writer.dataset_id}', mode) for mode in modes]

    run(registry_database, scenario, pool_size=WRITERS[name].pool_size)


@pytest.mark.parametrize('count', [1, 2])
def test_a_vector_planned_for_any_dataset_still_locks_only_its_own_partition(registry_database, count):
    """A session whose statements are planned for any dataset writes one vector, and two (their pending rows are written
    in two ways). The pending rows' key names embeddings: planned for any dataset too, its check would lock every
    partition."""

    async def scenario(database):
        await database.execute(MORE_DATASETS)
        ids = await Upload(database).grow(count, dataset_id=2)
        async with database.pool.acquire() as connection:
            await connection.execute('SET plan_cache_mode = force_generic_plan')
            async with connection.transaction():
                await connection.execute(
                    """INSERT INTO embeddings (dataset_id, sample_id, field_name, vector)
                       SELECT 2, id, 'clip', '[1,0]' FROM unnest($1::int[]) id""",
                    ids,
                )
                locked = {row['partition'] for row in await connection.fetch(PARTITION_LOCKS)}
            assert await connection.fetchval('SHOW plan_cache_mode') == 'force_generic_plan'
        assert await database.fetchval('SELECT count(*) FROM embedding_projection_pending') == count
        print(f'{count} vector(s) planned for any dataset: {len(locked)} partitions locked')
        assert locked == {'embeddings_d2'}, f'{len(locked)} partitions of embeddings locked'

    run(registry_database, scenario)


# --- V3: the session's planning is put back ---

# How the session planned before (None: nothing was set in it, so the connection's default), and what it says of it.
PLANNINGS = {None: 'force_custom_plan', 'auto': 'auto', 'force_generic_plan': 'force_generic_plan'}
# The later of a request's two images is refused where the table `refusing` says, and in the dataset it says: as its
# vector is inserted, or as the trigger's pending row for it is.
REFUSE = """
    CREATE TABLE refusing (place TEXT, dataset_id INTEGER);
    CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF EXISTS (SELECT 1 FROM refusing r WHERE r.place = TG_ARGV[0] AND r.dataset_id = NEW.dataset_id)
           AND NEW.sample_id = (SELECT max(id) FROM samples WHERE dataset_id = NEW.dataset_id) THEN
            RAISE EXCEPTION 'refused in %', TG_ARGV[0];
        END IF;
        RETURN NEW;
    END $$;
    CREATE TRIGGER refuse BEFORE INSERT ON embeddings FOR EACH ROW EXECUTE FUNCTION refuse('the insert');
    CREATE TRIGGER refuse BEFORE INSERT ON embedding_projection_pending
        FOR EACH ROW EXECUTE FUNCTION refuse('its trigger');"""


class _Lent:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, *error):
        return None


class OneSession:
    """A database that lends one connection, always the same, and does not reset it between: what a request leaves set
    in its session stays there to be seen."""

    def __init__(self, connection):
        self.connection = connection
        self.pool = self

    def acquire(self, **_):
        return _Lent(self.connection)

    def __getattr__(self, name):
        return getattr(self.connection, name)


async def plan_as(connection, planning):
    setting = f"SET plan_cache_mode = '{planning}'" if planning else 'RESET plan_cache_mode'
    await connection.execute(setting)


async def planning_after(writer, planning) -> tuple[str, str | None]:
    """One request of two vectors in a session that plans as `planning`: how the session plans after it, and the error
    it ended with. The import's and the sync's are asked in their transaction, right after the write (an error rolls
    back to a savepoint of the test's there), the uploads' after the request."""
    pair = await writer.newest(2, getattr(writer, 'primary', None))
    seen: list[tuple[str, str | None]] = []
    if isinstance(writer, InATransaction):

        async def around(connection, call):
            await plan_as(connection, planning)
            error = None
            try:
                async with connection.transaction():
                    await call()
            except asyncpg.PostgresError as refused:
                error = str(refused)
            seen.append((await connection.fetchval('SHOW plan_cache_mode'), error))
            await plan_as(connection, None)

        writer.around = around
        await writer.request(pair)
        refusals = [found for found in seen if found[1]]
        assert len(refusals) == 1 or len(set(seen)) == 1, seen  # a job's last step may write no vector
        return (refusals or seen)[0]
    async with writer.database.pool.acquire() as connection:
        with pytest.MonkeyPatch.context() as patch:
            for module in (datasets, embeddings):
                patch.setattr(module, 'db', OneSession(connection))
            await plan_as(connection, planning)
            error = None
            try:
                await writer.request(pair)
            except HTTPException as refused:
                error = str(refused.detail)
            except asyncpg.PostgresError as refused:
                error = str(refused)
            return await connection.fetchval('SHOW plan_cache_mode'), error


@every_writer
def test_a_writer_of_vectors_puts_the_sessions_planning_back(registry_database, monkeypatch, name):
    async def scenario(database):
        writer = WRITERS[name](database, monkeypatch)
        await writer.begin()
        after = {}
        for turn, planning in enumerate(PLANNINGS, 1):
            await writer.grow(16 * turn)
            after[planning] = await planning_after(writer, planning)
            assert await writer.stored() == 2 * turn
        assert after == {planning: (shown, None) for planning, shown in PLANNINGS.items()}

    run(registry_database, scenario, pool_size=2)


@pytest.mark.parametrize('place', ['the insert', 'its trigger'])
@every_writer
def test_a_failed_write_of_vectors_puts_the_planning_back_and_stores_nothing(
    registry_database,
    monkeypatch,
    name,
    place,
):
    """The second of a request's two vectors is refused, by the insert or by its trigger's own write: the error is the
    one that refused it, the session plans as before, and the first is not stored either."""

    async def scenario(database):
        writer = WRITERS[name](database, monkeypatch)
        await writer.begin()
        await database.execute(REFUSE)
        after = {}
        for turn, planning in enumerate(PLANNINGS, 1):
            await writer.grow(16 * turn)
            held = await database.fetchval('SELECT count(*) FROM samples')
            await database.execute('INSERT INTO refusing VALUES ($1, $2)', place, writer.dataset_id)
            shown, error = await planning_after(writer, planning)
            await database.execute('DELETE FROM refusing')
            after[planning] = (shown, f'refused in {place}' in (error or ''))
            assert await writer.stored() == 0
            pending = 'SELECT count(*) FROM embedding_projection_pending WHERE dataset_id = $1'
            assert await database.fetchval(pending, writer.dataset_id) == 0
            assert await database.fetchval('SELECT count(*) FROM samples') == held
        assert after == {planning: (shown, True) for planning, shown in PLANNINGS.items()}

    run(registry_database, scenario, pool_size=2)


@pytest.mark.parametrize('planning', list(PLANNINGS))
def test_the_ingest_puts_the_planning_back_for_the_rest_of_its_transaction(registry_database, monkeypatch, planning):
    """After the samples and their vectors are written, and before the request commits: what follows in the transaction
    is planned as the session was planning before it."""
    seen = []

    async def scenario(database):
        insert_samples = sample_ingest.insert_samples

        async def noted(connection, *arguments, **options):
            answer = await insert_samples(connection, *arguments, **options)
            seen.append(await connection.fetchval('SHOW plan_cache_mode'))
            return answer

        monkeypatch.setattr(datasets, 'insert_samples', noted)
        writer = Ingest(database, monkeypatch)
        await writer.begin()
        await writer.grow(16)
        assert await planning_after(writer, planning) == (PLANNINGS[planning], None)
        assert await writer.stored() == 2
        assert seen == [PLANNINGS[planning]]

    run(registry_database, scenario, pool_size=2)


# --- V5: the health check knows the function that writes the pending rows ---


def test_the_health_check_names_a_wrong_embeddings_queue_projection_and_nothing_when_it_is_right():
    """In a database of the test's own: the check looks a function up by its name in every schema, so the right one in
    the test database's own tables would hide a wrong one beside it."""
    name = f'_health_{uuid.uuid4().hex[:12]}'
    function = 'embeddings_queue_projection'
    (right,) = [statement for statement in function_statements() if function in expected_functions(statement)]

    async def scenario():
        admin = await asyncpg.connect(os.environ['FRIDGE_TEST_POSTGRES_DSN'])
        try:
            await admin.execute(f'CREATE DATABASE {name}')
            connection = await asyncpg.connect(os.environ['FRIDGE_TEST_POSTGRES_DSN'], database=name)
            try:
                await connection.execute((FUNCTIONS_SQL.parent / 'schema.sql').read_text())
                assert await stale_functions(connection) == []
                await connection.execute(
                    f'CREATE OR REPLACE FUNCTION {function}() RETURNS trigger LANGUAGE plpgsql AS '
                    '$$ BEGIN RETURN NULL; END $$',
                )
                assert await stale_functions(connection) == [f'{function} (body differs from schema.sql)']
                await connection.execute(right)
                assert await stale_functions(connection) == []
            finally:
                await connection.close()
        finally:
            await admin.execute(f'DROP DATABASE IF EXISTS {name} WITH (FORCE)')
            await admin.close()

    asyncio.run(asyncio.wait_for(scenario(), 120))
