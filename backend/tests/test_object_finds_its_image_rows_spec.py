"""An object finds its image, and an image its objects, by the image's id alone: what each statement of the product and
of a script reads follows the rows it touches, not what the dataset holds. Written from the piece's contract (its rule
3, and rule 2b where a statement has the ids) and from what the release before does, not from the change.

Reads are counted, never timed: rows of `samples` fetched by scans of the table and of its indexes, from the server's
own counters (as in test_ingest_reads_its_own_rows_spec.py). `samples` is the test's own table, so nothing else reads
it.

The state is placed by the test. Autovacuum is off for the table from its first row, so only the test's own ANALYZE
gives the planner statistics. One large dataset (30,000 images, 5,000 objects) is there and analysed; the measured
dataset (1,000 images, two objects each) comes after it. Each case runs twice:
- NOT_SEEN: no ANALYZE since. The planner finds the measured dataset nowhere in its statistics, takes any index that
  starts with it for one that finds a single row, and before this piece read the whole dataset for each row.
- SEEN: analysed again. This was right before, and the piece is held to it: no statement may read more than it did.
  A statement that goes by the id may be given a plan that reads the images of every dataset: the large one's 30,000
  are over every bound here.

Every case has two bounds, in rows for each object or image the statement touches. NOT_SEEN's is what a statement that
goes by the id needs, with room above it; before the piece the count was the dataset's rows for each object, tens to
thousands of times the bound. SEEN's is what the release before reads there, and about a quarter more."""

import os
from typing import Awaitable

import pytest

from backend import follower_sync
from backend.routers import datasets, versions
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_ingest_reads_its_own_rows_spec import ROWS_READ, run

registry_database = registry_helpers.registry_database
bulk_setup, USER = registry_helpers.bulk_setup, registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)

NOT_SEEN = 'a dataset the statistics have not seen'
SEEN = 'the same once they have seen it'
states = pytest.mark.parametrize('state', [NOT_SEEN, SEEN])

MEASURED, LARGE = 1, 2  # the two datasets
IMAGES, EACH = 1_000, 2
OBJECTS = IMAGES * EACH
HELD = IMAGES + OBJECTS  # the rows of the measured dataset
FIRST_IMAGE, FIRST_OBJECT = 1_000_001, 2_000_001  # the measured dataset's ids, above the large one's
SESSIONS = 2  # the pool's

LAY_IMAGES = """
    INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
    SELECT id, $1, 's3://laid/' || id || '.jpg', 'image', jsonb_build_object('n', id)
      FROM generate_series($2::int, $2::int + $3::int - 1) id"""
# Object n names image n / each, so that an image's objects lie side by side, as an importer sends them.
LAY_OBJECTS = """
    INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
    SELECT $2::int + n, $1, 's3://laid/' || $2::int + n || '.jpg', 'object',
           jsonb_build_object('parent_id', $4::int + n / $5::int, 'label', 'weed')
      FROM generate_series(0, $3::int - 1) n"""
# The datasets the planner's statistics know.
KNOWN = """
    SELECT most_common_vals::text::int[] FROM pg_stats
     WHERE schemaname = current_schema() AND tablename = 'samples' AND attname = 'dataset_id'"""
# Each object's image, by the rule: the image it was laid for.
WRONG = """
    SELECT count(*) FROM samples WHERE dataset_id = $1 AND media_type = 'object'
       AND parent_id IS DISTINCT FROM (metadata->>'parent_id')::int"""


async def lay(database, dataset_id, images, each, first_image, first_object, *, objects_first=False):
    """`images` images and `each` objects of each, linked by the table's own triggers."""
    async with bulk_setup(database) as connection:
        parts = [
            (LAY_IMAGES, (dataset_id, first_image, images)),
            (LAY_OBJECTS, (dataset_id, first_object, images * each, first_image, each)),
        ]
        for statement, arguments in reversed(parts) if objects_first else parts:
            await connection.execute(statement, *arguments)


async def begin(database, alone=25_000):
    """The large dataset, analysed: 5,000 images with an object each, and `alone` without. From here on only the
    test's own ANALYZE changes what the planner knows."""
    for table in ('samples', 'version_snapshots', 'bulk_job_targets'):
        await database.execute(f'ALTER TABLE {table} SET (autovacuum_enabled = false)')
    await lay(database, LARGE, 5_000, 1, 1, 100_001)
    await database.execute(LAY_IMAGES, LARGE, 200_001, alone)
    await database.execute('ANALYZE samples')
    assert await database.fetchval(KNOWN) == [LARGE]


async def place(database, state, *measured):
    """The statistics know the measured datasets, or they do not: placed by the test, and asked of the catalog."""
    if state == SEEN:
        await database.execute('ANALYZE samples')
    known = set(await database.fetchval(KNOWN))
    assert known == ({LARGE, *(measured or [MEASURED])} if state == SEEN else {LARGE})


async def rows_read(database) -> int:
    """The rows of `samples` read so far, what each of the pool's sessions has not reported yet included."""
    held = [await database.pool.acquire() for _ in range(database.pool.get_max_size())]
    for connection in held:
        await connection.execute('SELECT pg_stat_force_next_flush()')
    for connection in held:
        await database.pool.release(connection)
    return await database.fetchval(ROWS_READ)


async def reads_of(database, work: Awaitable) -> int:
    before = await rows_read(database)
    await work
    return await rows_read(database) - before


def require(state, read, touched, what, *, not_seen, seen):
    """At most so many rows read for each of the rows touched: a bound for each state."""
    most = {NOT_SEEN: not_seen, SEEN: seen}[state]
    said = f'{state}: {read:,} rows of samples read for {touched:,} {what}, {read / touched:.1f} each (at most {most})'
    print(said)
    assert read <= most * touched, said


# --- a) writing objects and images, by any statement ---


@states
def test_3a_an_object_written_by_any_statement_reads_its_image_and_no_more(registry_database, state):
    """2,000 objects written by one plain INSERT, as a script or psql writes them, with nothing said to the planner.
    An object's trigger reads its image, and the key's check reads it once more: two rows an object. At most four."""

    async def scenario(database):
        await begin(database)
        await database.execute(LAY_IMAGES, MEASURED, FIRST_IMAGE, IMAGES)
        await place(database, state)
        write = database.execute(LAY_OBJECTS, MEASURED, FIRST_OBJECT, OBJECTS, FIRST_IMAGE, EACH)
        read = await reads_of(database, write)
        assert await database.fetchval(WRONG, MEASURED) == 0
        require(state, read, OBJECTS, 'objects written', not_seen=4, seen=2.5)

    run(registry_database, scenario, pool_size=SESSIONS)


@states
def test_3a_images_written_by_any_statement_read_the_objects_that_wait_for_them_and_no_more(registry_database, state):
    """1,000 images written by one plain INSERT where two objects wait for each. An object linked is found, written, and
    its image read by its own trigger and by the key's check: four rows an object, and one for the dataset. At most
    six."""

    async def scenario(database):
        await begin(database)
        await database.execute(LAY_OBJECTS, MEASURED, FIRST_OBJECT, OBJECTS, FIRST_IMAGE, EACH)
        assert await database.fetchval('SELECT count(parent_id) FROM samples WHERE dataset_id = $1', MEASURED) == 0
        await place(database, state)
        read = await reads_of(database, database.execute(LAY_IMAGES, MEASURED, FIRST_IMAGE, IMAGES))
        assert await database.fetchval(WRONG, MEASURED) == 0
        require(state, read, OBJECTS, 'objects linked', not_seen=6, seen=5)

    run(registry_database, scenario, pool_size=SESSIONS)


# --- b) deleting images with their objects (the bulk jobs: test_object_finds_its_image_bulk_rows_spec.py) ---


@states
def test_3b_images_deleted_by_any_statement_read_their_objects_and_no_more(registry_database, state):
    """All 1,000 images deleted by one plain DELETE, as psql sends it: the key asks for each image's objects. An image
    is found and deleted, and each of its objects found and deleted: about a row for each row deleted. At most three."""

    async def scenario(database):
        await begin(database)
        await lay(database, MEASURED, IMAGES, EACH, FIRST_IMAGE, FIRST_OBJECT)
        await place(database, state)
        delete = "DELETE FROM samples WHERE id = ANY(ARRAY(SELECT generate_series($1::int, $1::int + $2::int - 1)))"
        read = await reads_of(database, database.execute(delete, FIRST_IMAGE, IMAGES))
        assert await database.fetchval('SELECT count(*) FROM samples WHERE dataset_id = $1', MEASURED) == 0
        require(state, read, HELD, 'images and objects deleted', not_seen=3, seen=1.5)

    run(registry_database, scenario, pool_size=SESSIONS)


# --- c) link_objects, both forms ---


@states
def test_3c_the_finder_links_the_objects_that_wait_and_reads_no_more(registry_database, state):
    """2,000 objects without an image although it is there (as rows written with the triggers off are), and the
    finder's request, which links them first. An object is found, its image is found by the linking, by the object's own
    trigger and by the key's check, and the object may be read once more to be written: five rows. At most eight."""

    async def scenario(database):
        await begin(database)
        await lay(database, MEASURED, IMAGES, EACH, FIRST_IMAGE, FIRST_OBJECT)
        async with bulk_setup(database) as connection:
            await connection.execute('ALTER TABLE samples DISABLE TRIGGER USER')
            await connection.execute('UPDATE samples SET parent_id = NULL WHERE dataset_id = $1', MEASURED)
            await connection.execute('ALTER TABLE samples ENABLE TRIGGER USER')
        await place(database, state)
        found: dict = {}

        async def find():
            found.update(await datasets.find_unlinked_objects(MEASURED, USER))

        read = await reads_of(database, find())
        assert (found['linked'], found['total'], found['linkable']) == (OBJECTS, 0, 0)
        assert await database.fetchval(WRONG, MEASURED) == 0
        require(state, read, OBJECTS, 'objects linked', not_seen=8, seen=5.5)

    run(registry_database, scenario, pool_size=SESSIONS)


@states
def test_3c_the_relink_after_a_revert_reads_each_object_and_its_image_once(registry_database, state):
    """The statement a revert ends its writing with: every object of the dataset beside its image, none to change. The
    dataset is read once and an image once for each object: under three rows an object. At most four."""

    async def scenario(database):
        await begin(database)
        await lay(database, MEASURED, IMAGES, EACH, FIRST_IMAGE, FIRST_OBJECT)
        await place(database, state)
        read = await reads_of(database, database.fetchval('SELECT link_object_parents($1)', MEASURED))
        assert await database.fetchval(WRONG, MEASURED) == 0
        require(state, read, OBJECTS, 'objects compared with their images', not_seen=4, seen=3)

    run(registry_database, scenario, pool_size=SESSIONS)


# --- d) the repair ---


@states
@pytest.mark.parametrize('field', ['parent_id', 'area'])
def test_3d_the_repair_reads_and_converts_a_few_times_and_not_once_a_row(registry_database, state, field):
    """The objects hold a number field's values as texts, and the repair converts them. It reads the dataset to judge
    the values and once more to convert them, then each row it writes, and for `parent_id` the object's trigger reads
    the image: three to four rows for each row of the dataset. At most ten (the contract measured about eight).

    Rows read do not show all of it. The repair joins the values it converted to the rows it writes by dataset and id;
    not knowing the dataset, the planner takes both sides for one row and goes through all the converted values again
    for each row, out of its memory, and converts each value anew: before the piece 400 conversions a value here. So
    the conversions are counted too: a value is converted once. At most three times. (Because of them the dataset is
    smaller here than in the other cases, 200 images and 400 objects: with those the repair ran out of its time.)"""
    images, objects = 200, 200 * EACH
    conversions = "SELECT calls FROM pg_stat_xact_user_functions WHERE funcname = 'stored_value_converted'"

    async def scenario(database):
        await begin(database)
        await lay(database, MEASURED, images, EACH, FIRST_IMAGE, FIRST_OBJECT)
        async with bulk_setup(database) as connection:
            await connection.execute('ALTER TABLE samples DISABLE TRIGGER USER')
            await connection.execute(
                """UPDATE samples SET metadata = metadata || jsonb_build_object($2::text, metadata->>'parent_id')
                    WHERE dataset_id = $1 AND media_type = 'object'""",
                MEASURED,
                field,
            )
            await connection.execute('ALTER TABLE samples ENABLE TRIGGER USER')
            await connection.execute(
                """INSERT INTO dataset_fields (dataset_id, field_name, field_type) VALUES ($1, $2, 'number')
                   ON CONFLICT (dataset_id, field_name) DO UPDATE SET field_type = 'number'""",
                MEASURED,
                field,
            )
        await place(database, state)
        report: dict = {}

        async def repair():
            async with database.pool.acquire() as connection, connection.transaction():
                await connection.execute("SET LOCAL track_functions = 'pl'")
                report.update(await connection.fetchval('SELECT repair_stored_values($1, TRUE, FALSE)', MEASURED))
                report['conversions'] = await connection.fetchval(conversions) or 0

        read = await reads_of(database, repair())
        assert report['rows'] == objects, report
        assert [(entry['field'], entry['converted']) for entry in report['repaired']] == [(field, objects)]
        assert await database.fetchval(WRONG, MEASURED) == 0
        each = report['conversions'] / objects
        print(f'{state}: {report["conversions"]:,} conversions of {objects} values, {each:.1f} each (at most 3)')
        require(state, read, images + objects, f'samples of the dataset, {objects} converted', not_seen=10, seen=4)
        assert each <= 3, f'{state}: {report["conversions"]:,} conversions of the {objects} values of {field}'

    run(registry_database, scenario, pool_size=SESSIONS)


# --- e) an exact revert ---

ALL_ANEW = 'every sample deleted and as many added'
OBJECTS_GONE = 'every object deleted'


@states
@pytest.mark.parametrize('since', [ALL_ANEW, OBJECTS_GONE])
def test_3e_an_exact_revert_reads_each_sample_a_few_times(registry_database, state, since):
    """Only the reads of `samples` are bounded: what the revert reads of its snapshots is not this piece's. It copies
    the dataset, looks at each sample for each of its steps (what goes, what stays, what comes back), brings back what
    was deleted, and relinks the whole: seven rows a sample. At most fifteen (the contract measured about ten)."""

    async def scenario(database):
        await begin(database)
        await lay(database, MEASURED, IMAGES, EACH, FIRST_IMAGE, FIRST_OBJECT)
        version = await versions.create_version(MEASURED, versions.CreateVersionRequest(name='before'))
        async with bulk_setup(database) as connection:
            gone = '' if since == ALL_ANEW else " AND media_type = 'object'"
            await connection.execute(f'DELETE FROM samples WHERE dataset_id = $1{gone}', MEASURED)
        if since == ALL_ANEW:
            await lay(database, MEASURED, IMAGES, EACH, FIRST_IMAGE + 500_000, FIRST_OBJECT + 500_000)
        await place(database, state)
        done: dict = {}

        async def revert():
            done.update(await versions._restore_version(MEASURED, version['id'], True, USER, True))

        read = await reads_of(database, revert())
        come = HELD if since == ALL_ANEW else OBJECTS
        assert (done['samples_restored'], done['samples_removed']) == (come, HELD if since == ALL_ANEW else 0)
        assert await database.fetchval('SELECT count(*) FROM samples WHERE dataset_id = $1', MEASURED) == HELD
        assert await database.fetchval(WRONG, MEASURED) == 0
        require(state, read, HELD, f'samples of the dataset ({since})', not_seen=15, seen=7.5)

    run(registry_database, scenario, pool_size=SESSIONS)


# --- rule 2b: whoever has the ids of images asks by them ---


@states
def test_2b_a_sample_that_stops_or_starts_being_an_image_reads_its_objects_and_no_more(registry_database, state):
    """100 images become objects, a statement each, and images again. An image that stops being one loses its two
    objects, each found, written and asked for its image again; one that starts gains them, and the key asks for the
    image too. Five rows for each image that stops and seven for each that starts. At most ten."""
    changed = 100

    async def scenario(database):
        await begin(database)
        await lay(database, MEASURED, IMAGES, EACH, FIRST_IMAGE, FIRST_OBJECT)
        await place(database, state)

        async def become(kind):
            for image in range(FIRST_IMAGE, FIRST_IMAGE + changed):
                await database.execute('UPDATE samples SET media_type = $2 WHERE id = $1', image, kind)

        linked = 'SELECT count(parent_id) FROM samples WHERE dataset_id = $1'
        stopped = await reads_of(database, become('object'))
        assert await database.fetchval(linked, MEASURED) == OBJECTS - changed * EACH
        started = await reads_of(database, become('image'))
        assert await database.fetchval(linked, MEASURED) == OBJECTS
        assert await database.fetchval(WRONG, MEASURED) == 0
        print(f'{state}: {stopped:,} rows read as {changed} stop being images, {started:,} as they start again')
        require(state, stopped, changed, 'images that became objects', not_seen=10, seen=6)
        require(state, started, changed, 'objects that became images', not_seen=10, seen=8.5)

    run(registry_database, scenario, pool_size=SESSIONS)


@states
def test_2b_a_mirror_that_lets_images_go_reads_their_objects_and_no_more(registry_database, state):
    """Before a mirror deletes images, the objects it keeps lose them (follower_sync.detach_children): 100 steps of ten
    images with two objects each. An object is found and written: a row an object. At most three."""

    async def scenario(database):
        await begin(database)
        await lay(database, MEASURED, IMAGES, EACH, FIRST_IMAGE, FIRST_OBJECT)
        await place(database, state)

        async def let_go():
            for first in range(FIRST_IMAGE, FIRST_IMAGE + IMAGES, 10):
                async with database.pool.acquire() as connection, connection.transaction():
                    await follower_sync.detach_children(connection, MEASURED, list(range(first, first + 10)))

        read = await reads_of(database, let_go())
        rows = await database.fetch(
            """SELECT parent_id, metadata->'parent_id' AS named, count(*) FROM samples
                WHERE dataset_id = $1 AND media_type = 'object' GROUP BY 1, 2""",
            MEASURED,
        )
        assert [tuple(row) for row in rows] == [(None, None, OBJECTS)]
        require(state, read, OBJECTS, 'objects let go', not_seen=3, seen=1.5)

    run(registry_database, scenario, pool_size=SESSIONS)
