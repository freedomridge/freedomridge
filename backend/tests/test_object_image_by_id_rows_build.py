"""What it reads to find an object's image, an image's objects, and the samples a job has the ids of: each follows the
rows it is about, whether the planner's statistics have seen the dataset or not. Rows of samples read are counted, with
those the triggers and the keys read, and never time.

The state is placed by the test: autovacuum is off on samples, a large dataset is there that an ANALYZE has seen, and
the dataset at work came after it ('not seen') or was there too ('seen'). Each case prints what every statement read
(-s)."""

import inspect
import itertools
import json
import os
import re
from collections import Counter
from contextlib import asynccontextmanager

import pytest

from backend import bulk_jobs, dataset_deletion, follower_sync, job_queue
from backend.routers import datasets, versions
from backend.tests import test_bulk_jobs, test_dataset_deletion
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_bulk_decided_once_build import ask
from backend.tests.test_object_parent_readers import grid

registry_database = registry_helpers.registry_database
USER = registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
LARGE, EACH = 20_000, 2  # the other dataset's images; the objects of an image, there and here
REVERTED = 1000  # images of a revert, few: it still reads version_snapshots once for each sample
NOT_SEEN, SEEN = 'not seen', 'seen'
STATES = [NOT_SEEN, SEEN]
IMAGES = {'field': 'media_type', 'operator': '!=', 'value': 'object'}
CORN = {'field': 'crop', 'operator': '=', 'value': 'corn'}
HAS_X = {'field': 'tags', 'operator': 'in', 'value': ['x']}
# What this connection's transaction has read of samples so far, and how often it went to each of its indexes.
SO_FAR = """
    SELECT 'rows', (seq_tup_read + idx_tup_fetch)::bigint FROM pg_stat_xact_user_tables
     WHERE relid = 'samples'::regclass
    UNION ALL
    SELECT 'the whole table', seq_scan FROM pg_stat_xact_user_tables WHERE relid = 'samples'::regclass
    UNION ALL
    SELECT indexrelid::regclass::text, pg_stat_get_xact_numscans(indexrelid) FROM pg_index
     WHERE indrelid = 'samples'::regclass"""
NEXT = 'the next candidates'  # a unit's walk over the dataset
# Words of a job's, a revert's and a mirror's statements, and what they are called in what is printed.
CALLED = {
    'next_sample_ids': NEXT,
    'SELECT parent_id,id': 'the objects of the candidates',
    'SELECT id,parent_id': 'the filter again, under the locks',
    'FOR UPDATE': 'the samples found and locked',
    'FOR NO KEY UPDATE': 'the samples found and locked',
    'RETURNING id, metadata': 'the write',
    'SELECT id FROM samples': 'the filter',
    'UPDATE samples c': 'the objects that lose an image added since',
    'DELETE FROM samples': 'the delete',
    'link_object': 'the linking',
    'repair_stored_values': 'the repair',
    'INSERT INTO samples (id': 'the insert of what was deleted',
    'INSERT INTO version_snapshots': 'the automatic snapshot',
    'UPDATE samples': 'the write',
}


def called(query):
    if 'parent_id=ANY' in query and 'FOR UPDATE' in query:
        return 'the objects of the images, locked'
    text = ' '.join(query.split())
    return next((name for words, name in CALLED.items() if words in text), text[:70])


class Watched:
    """A connection that notes what each statement of a transaction reads of samples. Its statements may take their
    time: what is checked is how much they read."""

    def __init__(self, connection, told):
        self.connection, self.told = connection, told

    def __getattr__(self, name):
        return getattr(self.connection, name)

    async def _noted(self, send, query, *args, **kwargs):
        query = query.replace("SET LOCAL statement_timeout='5s'", "SET LOCAL statement_timeout='14min'")
        if not self.connection.is_in_transaction():
            return await send(query, *args, **kwargs)
        before = Counter(dict(await self.connection.fetch(SO_FAR)))
        done = await send(query, *args, **kwargs)
        note = self.told.setdefault(called(query), Counter())
        note.update(Counter(dict(await self.connection.fetch(SO_FAR))) - before)
        note['times'] += 1
        return done

    async def execute(self, query, *args, **kwargs):
        return await self._noted(self.connection.execute, query, *args, **kwargs)

    async def fetch(self, query, *args, **kwargs):
        return await self._noted(self.connection.fetch, query, *args, **kwargs)

    async def fetchrow(self, query, *args, **kwargs):
        return await self._noted(self.connection.fetchrow, query, *args, **kwargs)

    async def fetchval(self, query, *args, **kwargs):
        return await self._noted(self.connection.fetchval, query, *args, **kwargs)


class Watching:
    """The pool, each of whose connections is watched."""

    def __init__(self, pool, told):
        self.pool, self.told = pool, told

    def __getattr__(self, name):
        return getattr(self.pool, name)

    @asynccontextmanager
    async def _acquired(self, *args, **kwargs):
        async with self.pool.acquire(*args, **kwargs) as connection:
            await connection.execute("SET statement_timeout = '14min'")
            yield Watched(connection, self.told)

    def acquire(self, *args, **kwargs):
        return self._acquired(*args, **kwargs)


@asynccontextmanager
async def watched(database):
    """What each statement inside it reads, by what it is called."""
    pool = database.pool
    told: dict[str, Counter] = {}
    database.pool = Watching(pool, told)
    try:
        yield told
    finally:
        database.pool = pool


def tell(what, told):
    """Prints what was read and gives it back, all together."""
    every = sum(note['rows'] for note in told.values())
    print(f'\nROWS {what} | in all | {every:,}')
    for name, note in sorted(told.items(), key=lambda one: -one[1]['rows']):
        if note['rows'] >= 100:
            went = {index: times for index, times in note.items() if index not in ('rows', 'times') and times}
            print(f'ROWS {what} | {name} | {note["rows"]:,} in {note["times"]} | {went}')
    return every


async def fill(database, dataset_id, images, each=EACH, linked=True):
    """Images and then their objects, written past the triggers with the links the triggers would make. Returns the
    first image's id: an image's is that and its number, the first being 0."""
    async with registry_helpers.bulk_setup(database) as connection:
        first = await connection.fetchval('SELECT COALESCE(max(id), 0) + 1 FROM samples')
        await connection.execute('ALTER TABLE samples DISABLE TRIGGER USER')
        await connection.execute('SET LOCAL plan_cache_mode = force_generic_plan')
        await connection.execute(
            f"""INSERT INTO samples (id, dataset_id, filepath, media_type, tags, metadata)
                SELECT {first} + g, {dataset_id}, 's3://{first}/' || g, 'image', '{{x}}', '{{"crop": "corn", "n": 1}}'
                  FROM generate_series(0, {images} - 1) g""",
        )
        await connection.execute(
            f"""INSERT INTO samples (id, dataset_id, filepath, media_type, tags, metadata, parent_id)
                SELECT {first} + {images} + g * {each} + k, {dataset_id}, 's3://{first}/' || g || '-' || k, 'object',
                       '{{x}}', jsonb_build_object('parent_id', {first} + g, 'label', 'weed', 'score', '1.5'),
                       {f'{first} + g' if linked else 'NULL'}
                  FROM generate_series(0, {images} - 1) g, generate_series(0, {each} - 1) k""",
        )
        await connection.execute('ALTER TABLE samples ENABLE TRIGGER USER')
        await connection.execute("SELECT setval('samples_id_seq', (SELECT max(id) FROM samples))")
    return first


async def placed(database, images, state=NOT_SEEN, each=EACH, linked=True, beside=None):
    """Dataset 1 with so many images and their objects, beside the large one. Returns its first image's id."""
    await database.execute('ALTER TABLE samples SET (autovacuum_enabled = false)')
    await database.execute(
        """INSERT INTO dataset_fields (dataset_id, field_name, field_type)
           SELECT d, name, type FROM generate_series(1, 2) d,
                  unnest(ARRAY['crop', 'label', 'n', 'parent_id'], ARRAY['string', 'string', 'number', 'number'])
                  t(name, type)""",
    )
    await fill(database, 2, beside or LARGE)
    await database.execute('ANALYZE samples')
    first = await fill(database, 1, images, each, linked)
    if state == SEEN:
        await database.execute('ANALYZE samples')
    return first


async def past_the_triggers(database, statement, *args):
    async with registry_helpers.bulk_setup(database) as connection:
        await connection.execute('ALTER TABLE samples DISABLE TRIGGER USER')
        await connection.execute(statement, *args)
        await connection.execute('ALTER TABLE samples ENABLE TRIGGER USER')


@asynccontextmanager
async def transaction(database):
    """One of the app's own, on the watched pool: planned as its connections plan."""
    async with database.pool.acquire() as connection, connection.transaction():
        yield connection


async def count(database, condition='TRUE'):
    return await database.fetchval(f'SELECT count(*) FROM samples WHERE dataset_id = 1 AND {condition}')


# --- An object that arrives, an image that arrives ---


@pytest.mark.parametrize('state', STATES)
def test_an_object_and_an_awaited_image_read_their_own_rows_from_any_session(registry_database, state):
    """Written by plain statements, as a script or psql writes them, so without what the app does around its uploads. An
    object reads its image twice, for its own trigger and for the key. An image that objects wait for reads each of
    them twice, found and written, and each of those its image twice; an insert reads one row more, to know that some
    wait."""

    async def scenario(database):
        first = await placed(database, 3000, state)
        images = [first + 2000 + n for n in range(1000)]
        async with watched(database) as told, transaction(database) as connection:
            await connection.execute(
                """INSERT INTO samples (dataset_id, filepath, media_type, metadata)
                   SELECT 1, 's3://more/' || i, 'object', jsonb_build_object('parent_id', i)
                     FROM unnest($1::int[]) i""",
                images,
            )
        assert tell(f'1,000 objects written; {state}', told) <= 2 * 1000
        assert await count(database, f'parent_id >= {images[0]}') == 1000 * (EACH + 1)

        coming = await database.fetchval('SELECT last_value FROM samples_id_seq') + 10_000
        await database.execute(
            """INSERT INTO samples (dataset_id, filepath, media_type, metadata)
               SELECT 1, 's3://early/' || i, 'object', jsonb_build_object('parent_id', i)
                 FROM generate_series($1::int, $1::int + 999) i""",
            coming,
        )
        if state == SEEN:
            await database.execute('ANALYZE samples')
        async with watched(database) as told, transaction(database) as connection:
            await connection.execute(
                """INSERT INTO samples (id, dataset_id, filepath, media_type)
                   SELECT i, 1, 's3://late/' || i, 'image' FROM generate_series($1::int, $1::int + 999) i""",
                coming,
            )
        assert tell(f'1,000 images written that 1,000 objects wait for; {state}', told) <= 4 * 1000 + 1
        assert await count(database, f'parent_id >= {coming}') == 1000

    registry_database(scenario)


# --- A bulk job, by the units the job itself makes, and a dataset's deletion ---


async def worked(database, job, kind=bulk_jobs):
    """The claimed job's units, each in a transaction as the runner publishes one, and nothing timed. Its result."""
    async with watched(database) as told:
        while True:
            outcome = await kind.handler(database.pool)(job)
            if outcome.publish is not None:
                async with transaction(database) as connection:
                    await outcome.publish(connection)
            job = {**job, 'checkpoint': outcome.checkpoint}
            if outcome.finished:
                return outcome.result, told


@pytest.fixture
def patient(monkeypatch):
    """A job's reading may take its time as well."""
    monkeypatch.setattr(job_queue, 'QUEUE_TRANSACTION_SECONDS', 900)


JOBS: dict[str, tuple[str, dict, str]] = {
    'delete all': ('delete', {'filters': {}}, 'images and objects'),
    'delete the images': ('delete', {'filters': IMAGES}, 'images and objects'),
    'tag all': ('tag', {'filters': {}}, 'images and objects'),
    'tag the images': ('tag', {'filters': IMAGES}, 'images'),
    'tag by a field': ('tag', {'filters': CORN}, 'images'),
    'tag by a tag': ('tag', {'filters': HAS_X}, 'images and objects'),
    'set all': ('set', {'filters': {}}, 'images and objects'),
}


@pytest.mark.parametrize('images', [4000, 8000])
@pytest.mark.parametrize('state', STATES)
@pytest.mark.parametrize('name', JOBS)
def test_a_bulk_job_reads_by_its_samples_and_not_by_the_dataset_for_each_unit(
    registry_database,
    patient,
    name,
    state,
    images,
):
    operation, target, of = JOBS[name]
    rows = images * (1 + EACH) if of == 'images and objects' else images

    async def scenario(database):
        await placed(database, images, state)
        await ask(operation, **target)
        result, told = await worked(database, await test_bulk_jobs.claim(database))
        every = tell(f'{name}, {images:,} images and {images * EACH:,} objects; {state}', told)
        if operation == 'delete':
            assert sum(result.values()) == rows and await count(database) == 0
        else:
            assert result['updated_count'] == rows
        assert await database.fetchval('SELECT count(*) FROM samples WHERE dataset_id = 2') == LARGE * (1 + EACH)
        # The candidates are read once, whatever of them the filter leaves out, and in a delete those that didn't fit in
        # the unit again. An edit reads its rows three times more, a delete each image and object some six times.
        candidates, times = images * (1 + EACH), 8 if operation == 'delete' else 5
        assert told[NEXT]['rows'] <= (2 if operation == 'delete' else 1) * candidates
        assert every <= times * candidates, f'{every:,} rows for {candidates:,} candidates'

    registry_database(scenario)


# The dataset at work, by its images (two objects each), and the other dataset's samples, half before and half after.
SHAPES = {
    'nearly all of the table': (40_000, 2000),
    'all of the table': (8000, 0),
    'small beside a large one': (300, 60_000),
    'beside a larger one': (8000, 60_000),
}


@pytest.mark.parametrize('shape', SHAPES)
def test_the_next_candidates_are_read_and_no_others(registry_database, shape):
    """A unit's thousand, and the 50,000 of a window of a job that first finds its samples: from the dataset's start,
    from its middle and past its end, seen or not, at the server's own cost of a page and at the one our settings give.
    In a dataset that is nearly all of its table, seen, a statement that leaves the way to the planner's costs read the
    whole dataset for each of them."""
    images, others = SHAPES[shape]

    async def scenario(database):
        await database.execute('ALTER TABLE samples SET (autovacuum_enabled = false)')
        await fill(database, 2, others // 2, each=0)
        await database.execute('ANALYZE samples')
        first = await fill(database, 1, images)
        await fill(database, 2, others // 2, each=0)
        last = first + images * (1 + EACH) - 10  # the job's: a few came after it was asked for
        job = {'dataset_id': 1, 'args': {'explicit': False}, 'checkpoint': {}, 'barrier': {'max_id': last}}
        for state in STATES:
            if state == SEEN:
                await database.execute('ANALYZE samples')
            for cost, limit in itertools.product(('4', '1.1'), (bulk_jobs.BATCH_SIZE, bulk_jobs.DECIDE_BATCH_SIZE)):
                for after in (0, first + images, last):
                    async with watched(database) as told, transaction(database) as connection:
                        await connection.execute(f'SET LOCAL random_page_cost = {cost}')
                        found = [row['id'] for row in await bulk_jobs._candidates(connection, job, after, limit)]
                    begin = max(first, after + 1)
                    assert found == list(range(begin, min(begin + limit, last + 1)))
                    where = f'{shape}, {state}, page {cost}: the next {limit:,} after {max(after - first, 0):,}'
                    assert tell(where, told) == len(found), where

    registry_database(scenario)


@pytest.mark.parametrize('state', STATES)
@pytest.mark.parametrize('operation', ['rename', 'clear'])
def test_a_bulk_field_operation_reads_by_its_samples(registry_database, patient, operation, state):
    """Its write reads each sample of the job once, 12,000, and no more."""

    async def scenario(database):
        await placed(database, 4000, state)
        if operation == 'rename':
            request = datasets.FieldRenameRequest(new_name='plant', background=True)
            await datasets.rename_field(1, 'crop', request, user=USER)
        else:
            await datasets.clear_field(1, 'crop', user=USER, background=True)
        result, told = await worked(database, await test_bulk_jobs.claim(database))
        every = tell(f'{operation} a field of 4,000 images and 8,000 objects; {state}', told)
        assert result['updated_count'] == 4000 and await count(database, "metadata ? 'crop'") == 0
        assert every <= 6 * 12_000, f'{every:,} rows read'
        # Until 0050 a rename's write of a dataset the statistics had seen read 4,000 at this page cost, PostgreSQL's
        # default: the metadata index left out the samples without the field. At 1.1, which the compose files set, it
        # read 12,000 as well; now it does at both. Asked through that index, the write of a dataset they had not seen
        # read more in each unit than its own samples, so the field is asked for where no index answers.
        assert told['the write']['rows'] == 12_000, told['the write']

    registry_database(scenario)


@pytest.mark.parametrize('images', [2000, 4000])
@pytest.mark.parametrize('state', STATES)
def test_what_a_datasets_deletion_deletes_reads_no_other_sample(registry_database, patient, state, images):
    """Its deletes, by the ids it has. How it finds those is not looked at here."""

    async def scenario(database):
        await placed(database, images, state)
        await datasets.delete_dataset(1, USER)
        _, told = await worked(database, await test_dataset_deletion.claim(database), dataset_deletion)
        rows = images * (1 + EACH)
        tell(f'the deletion of a dataset of {images:,} images and {images * EACH:,} objects; {state}', told)
        assert await count(database) == 0
        assert told['the delete']['rows'] <= 2 * rows

    registry_database(scenario)


# --- One sample's delete ---


@pytest.mark.parametrize('state', STATES)
def test_a_single_delete_reads_the_image_and_its_objects(registry_database, state):
    async def scenario(database):
        first = await placed(database, 3000, state)
        async with watched(database) as told:
            for image in range(first + 2900, first + 3000):
                assert (await datasets.delete_sample(1, image, USER))['objects_deleted'] == EACH
        tell(f'100 images deleted one by one, with 200 objects; {state}', told)
        assert told['the delete']['rows'] <= 2 * 300  # the rest is asked of the fields its samples had

    registry_database(scenario)


# --- The finder of objects without an image, and the linking of a whole dataset ---


@pytest.mark.parametrize('images', [2000, 4000])
@pytest.mark.parametrize('state', STATES)
@pytest.mark.parametrize('column', ['no link', 'every link right', 'every link another image'])
def test_linking_a_datasets_objects_reads_each_and_its_image(registry_database, column, state, images):
    """Those with no image are found by an index of their own, and each reads its image; a link that says what the
    object names reads no image. A link that is written reads the image twice more, for the object's trigger and for the
    key."""
    objects = images * EACH

    async def scenario(database):
        first = await placed(database, images, state, linked=column != 'no link')
        if column == 'every link another image':
            await past_the_triggers(database, 'UPDATE samples SET parent_id = $1 WHERE parent_id > $1', first)
        if state == SEEN:
            await database.execute('ANALYZE samples')
        async with watched(database) as told, transaction(database) as connection:
            only_unlinked = column == 'no link'
            linked = await connection.fetchval('SELECT link_objects(1, $1)', only_unlinked)
        every = tell(f'linking {objects:,} objects, {column}; {state}', told)
        assert linked == {'no link': objects, 'every link right': 0}.get(column, objects - EACH)
        assert await count(database, "parent_id::text = metadata->>'parent_id'") == objects
        assert every <= {'no link': 4 * objects, 'every link right': images * (1 + EACH)}.get(
            column,
            4 * objects + images,
        )

    registry_database(scenario)


# --- The repair ---

# stored_value_converted with each of its calls counted.
COUNTED = """
CREATE SEQUENCE conversions;
ALTER FUNCTION stored_value_converted(TEXT, JSONB) RENAME TO stored_value_converted_itself;
CREATE FUNCTION stored_value_converted(field_type TEXT, value JSONB) RETURNS JSONB LANGUAGE plpgsql AS $$
BEGIN
    PERFORM nextval('conversions');
    RETURN stored_value_converted_itself(field_type, value);
END $$"""


@pytest.mark.parametrize('images', [2000, 4000])
@pytest.mark.parametrize('state', STATES)
@pytest.mark.parametrize('field', ['parent_id', 'score'])
def test_the_repair_reads_the_dataset_and_not_once_for_each_row_it_converts(registry_database, field, state, images):
    """Two reads of the dataset: what its values are, and the rewriting of those that convert, each converted once. An
    object whose parent_id is rewritten reads its image for its trigger."""
    objects = images * EACH

    async def scenario(database):
        await database.execute(COUNTED)
        await placed(database, images, state)
        if field == 'parent_id':
            text = "UPDATE samples SET metadata = metadata || jsonb_build_object('parent_id', parent_id::text)"
            await past_the_triggers(database, f'{text} WHERE dataset_id = 1 AND parent_id IS NOT NULL')
        else:
            await database.execute(
                "INSERT INTO dataset_fields (dataset_id, field_name, field_type) VALUES (1, 'score', 'number')",
            )
        if state == SEEN:
            await database.execute('ANALYZE samples')
        async with watched(database) as told, transaction(database) as connection:
            answer = await connection.fetchval('SELECT repair_stored_values(1, TRUE, FALSE)')
        every = tell(f'the repair of {field} of {objects:,} objects; {state}', told)
        assert await database.fetchval('SELECT last_value FROM conversions') == objects
        assert (answer['rows'], [one['field'] for one in answer['repaired']]) == (objects, [field])
        assert await count(database, f"jsonb_typeof(metadata->'{field}') = 'number'") == objects
        assert every <= 2 * images * (1 + EACH) + 2 * objects

    registry_database(scenario)


# --- An exact revert, but for what it reads of version_snapshots ---


@pytest.mark.parametrize('state', STATES)
def test_an_exact_reverts_delete_reads_what_it_deletes(registry_database, state):
    images = REVERTED

    async def scenario(database):
        await placed(database, images, state)
        async with watched(database):  # for its patience
            made = await versions.create_version(1, versions.CreateVersionRequest(name='before'))
        await fill(database, 1, images)
        if state == SEEN:
            await database.execute('ANALYZE samples')
            await database.execute('ANALYZE version_snapshots')
        async with watched(database) as told:
            answer = await versions.revert_to_version(1, made['id'], user=USER, exact_membership=True)
        rows = images * (1 + EACH)
        every = tell(f'an exact revert that deletes {rows:,} and keeps {rows:,}; {state}', told)
        assert (answer['samples_removed'], await count(database)) == (rows, rows)
        assert told['the delete']['rows'] <= 3 * rows
        # Seen, it looks for what was deleted since in one read of the table.
        assert every - told['the insert of what was deleted']['rows'] <= 12 * rows

    registry_database(scenario)


# --- A sample that becomes an object, and an image again ---


@pytest.mark.parametrize('state', STATES)
def test_a_sample_that_changes_its_kind_reads_its_objects(registry_database, state):
    async def scenario(database):
        first = await placed(database, 3000, state)
        images = [first + 2500 + n for n in range(200)]
        for kind in ('object', 'image'):
            async with watched(database) as told, transaction(database) as connection:
                await connection.execute('UPDATE samples SET media_type = $2 WHERE id = ANY($1::int[])', images, kind)
            assert tell(f'200 images with 400 objects become {kind}s; {state}', told) <= 200 + 4 * 400 + 200
            unlinked = await count(database, "parent_id IS NULL AND metadata ? 'parent_id'")
            assert unlinked == (400 if kind == 'object' else 0)

    registry_database(scenario)


# --- A mirror whose primary no longer has some images ---


@pytest.mark.parametrize('state', STATES)
def test_a_mirrors_delete_reads_what_goes_and_the_objects_it_lets_go(registry_database, state):
    async def scenario(database):
        first = await placed(database, 6000, state)
        await database.execute('INSERT INTO mirrors (dataset_id, origin_dataset_id, feed_cursor) VALUES (1, 9, 0)')
        await database.execute(
            """INSERT INTO mirror_samples (dataset_id, origin_id, sample_id)
               SELECT 1, id - $1, id FROM samples WHERE dataset_id = 1""",
            first,
        )
        async with watched(database) as told, transaction(database) as connection:
            await follower_sync.begin_mirror_write(connection, 1)
            await follower_sync.write_samples(connection, 1, [0], {'array_fields': [], 'samples': []})
        went = follower_sync.BLOCK
        every = tell(f'{went:,} images gone from a mirror, their {went * EACH:,} objects kept; {state}', told)
        assert await count(database) == 6000 * (1 + EACH) - went
        assert await count(database, "media_type = 'object' AND parent_id IS NULL") == went * EACH
        assert every <= 4 * went * (1 + EACH)

    registry_database(scenario)


# --- The statements that ask for a dataset's objects by their images and have no image's id ---


def compiled(node):
    args: list = []
    where, _ = datasets.parse_filter_node(node, args, 1, None, None, 1, array_columns=set())
    return f'SELECT count(*) FROM samples WHERE dataset_id = 1 AND {where}', args


def has(node):
    return {'field': '_cg', 'operator': 'has_matching_object', 'value': node}


WEED = {'field': 'label', 'operator': '=', 'value': 'weed'}


def the_linked_objects_a_revert_asks_for():
    """By the conditions of its statement that names no image."""
    asked = re.search(
        r'UPDATE samples c SET .*? (c\.dataset_id = \$2 .*?)\s+AND EXISTS',
        inspect.getsource(versions),
        re.S,
    )
    assert asked and 'c.parent_id IS NOT NULL' in asked[1]
    return f'SELECT count(*) FROM samples c WHERE {asked[1]}'.replace('$2', '$1'), [1]


def crop_of_the_images_with(*labels):
    """The sidebar's crop, under objects with a label or with nothing filtered."""
    node = grid('object', *({'field': 'label', 'operator': '=', 'value': label} for label in labels))
    if not labels:  # the page then sends its kind alone
        node['filters'] = node['filters'][:1]
    view = datasets._value_view(node)
    assert view is not None and (view.base is None) == (not labels)
    args: list = [1]
    source, _ = datasets.field_value_source(
        view,
        node,
        'crop',
        1,
        args,
        2,
        value="metadata->>'crop'",
        present="metadata ? 'crop'",
        numeric_indexed_fields=set(),
        array_columns=set(),
    )
    assert 'IN (SELECT parent_id' in source
    return f'SELECT val, count(*) FROM ({source}) v GROUP BY 1 ORDER BY 1', args


@pytest.mark.parametrize('cost', ['4', '1.1'])
@pytest.mark.parametrize('state', STATES)
def test_nothing_reads_less_with_the_index_the_migration_dropped(registry_database, state, cost):
    """What has no image's id, or not only that, read as it is and once more with (dataset_id, parent_id) indexed, as
    it was until 0050: the same rows or fewer without it, at the page cost PostgreSQL has and at the one the compose
    files set. The images' field by all objects is the same here and reads more in other datasets: how much is said at
    the statement (datasets.field_value_source)."""
    images = 3000

    async def scenario(database):
        first = await placed(database, images, state)
        objects = [first + images + n * EACH for n in range(500)]
        listed = [first + n for n in range(500)]
        queries = {
            "a dataset's deletion, its objects first": (
                'SELECT id FROM samples t WHERE t.dataset_id=$1 AND t.parent_id IS NOT NULL ORDER BY t.id LIMIT $2',
                [1, dataset_deletion.BATCH_SIZE],
            ),
            "a revert, the dataset's linked objects": the_linked_objects_a_revert_asks_for(),
            'the images of the objects that match': compiled(has(WEED)),
            'the images of listed objects': compiled(has({'field': 'id', 'operator': 'in', 'value': objects})),
            "the images' field, by their objects": crop_of_the_images_with('weed'),
            "the images' field, by objects of a label none has": crop_of_the_images_with('none'),
            "the images' field, by all objects": crop_of_the_images_with(),
            'the objects of listed images': (
                'SELECT count(*) FROM samples WHERE dataset_id = $1 AND parent_id = ANY($2::int[])',
                [1, listed],
            ),
        }
        await database.execute('CREATE INDEX as_before ON samples (dataset_id, parent_id)')
        if state == SEEN:
            await database.execute('ANALYZE samples')
        read: dict = {}
        for beside in ('with it', 'without it'):
            async with watched(database) as told, database.pool.acquire() as connection:
                undone = connection.transaction()
                await undone.start()
                await connection.connection.execute(f'SET LOCAL random_page_cost = {cost}')
                if beside == 'without it':
                    await connection.connection.execute('DROP INDEX as_before')
                for name, (query, args) in queries.items():
                    told.clear()
                    answer = await connection.fetch(query, *args)
                    read[name, beside] = tell(f'{name}; {beside}; {state}; page {cost}', told), answer
                await undone.rollback()
        for name in queries:
            (with_it, before), (without_it, now) = read[name, 'with it'], read[name, 'without it']
            assert without_it <= with_it and now == before, (name, read)

    registry_database(scenario)


def test_the_images_values_by_all_objects_read_no_more_than_the_links_of_every_dataset(registry_database):
    """The one statement that can read more without the index 0050 dropped (datasets.field_value_source), in a shape in
    which it does, at the page cost the compose files set and without parallel workers: the planner goes along the links
    in the order of the images. The index of the links knows no dataset, so the ROWS OF OTHER DATASETS' OBJECTS are read
    with the dataset's own: here all 160,000, beside its 60,000. The ceilings, in rows and in blocks, are a little above
    what it read when this was written, 220,000 and 162,140; what it reads now is printed (-s), beside what it reads
    with the old index, 60,000 and 1,703 then."""
    images, neighbours = 20_000, 80_000
    of_others = neighbours * EACH

    async def scenario(database):
        await placed(database, images, SEEN, each=1, beside=neighbours)
        async with database.pool.acquire() as connection:
            await connection.execute("SET statement_timeout = '5min'")
            await connection.execute('CREATE INDEX as_before ON samples (dataset_id, parent_id)')
            await connection.execute('VACUUM ANALYZE samples')
        query, args = crop_of_the_images_with()
        for beside in ('with the old index', 'without it'):
            async with watched(database) as told, transaction(database) as connection:
                plain = connection.connection
                await plain.execute('SET LOCAL random_page_cost = 1.1; SET LOCAL max_parallel_workers_per_gather = 0')
                if beside == 'without it':
                    await plain.execute('DROP INDEX as_before')
                answer = await connection.fetch(query, *args)
                explained = await plain.fetchval(f'EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {query}', *args)
            rows = tell(f"the images' field, by all objects, beside {of_others:,} of others; {beside}", told)
            plan = (json.loads(explained) if isinstance(explained, str) else explained)[0]['Plan']
            blocks = plan['Shared Hit Blocks'] + plan['Shared Read Blocks']
            print(f'BLOCKS {beside} | {blocks:,}')
            assert [tuple(row) for row in answer] == [('corn', images)]
        assert rows <= 1.05 * (60_000 + of_others), f"{rows:,} rows read, with others' {of_others:,} objects"
        assert blocks <= 170_000, f'{blocks:,} blocks read'

    registry_database(scenario)


# --- Which index each lookup of the key goes to ---


async def an_analyzed_empty_table(database):
    await database.execute('ANALYZE samples')


async def beside_thousands_of_small_ones(database):
    """Without their partitions of embeddings, which nothing here reads: 3,000 take more locks than there are."""
    async with registry_helpers.bulk_setup(database) as connection:
        await connection.execute('ALTER TABLE datasets DISABLE TRIGGER USER')
        await connection.execute(
            "INSERT INTO datasets (id, name) SELECT g, 'small-' || g FROM generate_series(11, 3010) g",
        )
        await connection.execute('ALTER TABLE datasets ENABLE TRIGGER USER')
    await past_the_triggers(
        database,
        """INSERT INTO samples (dataset_id, filepath, media_type, metadata)
           SELECT d, 's3://small/' || d || '/' || g, 'image', '{}'
             FROM generate_series(11, 3010) d, generate_series(1, 6) g""",
    )
    await database.execute('ANALYZE samples')


async def beside_a_large_one(database):
    await fill(database, 2, LARGE)
    await database.execute('ANALYZE samples')


async def beside_a_large_one_without_objects(database):
    await fill(database, 2, LARGE * 3, each=0)
    await database.execute('ANALYZE samples')


@pytest.mark.parametrize('planned', ['force_custom_plan', 'force_generic_plan'])
@pytest.mark.parametrize(
    'installation',
    [
        an_analyzed_empty_table,
        beside_thousands_of_small_ones,
        beside_a_large_one,
        beside_a_large_one_without_objects,
    ],
)
def test_each_lookup_of_the_key_goes_to_one_index(registry_database, installation, planned):
    """The image of an object by the primary key, an image's objects by idx_samples_image_objects: an object written and
    an image deleted, however the session plans. A plan for any values is made while the dataset is there: one made of
    an empty table is the session's own matter."""

    async def scenario(database):
        await database.execute('ALTER TABLE samples SET (autovacuum_enabled = false)')
        await installation(database)
        first = await fill(database, 1, 3000)
        async with watched(database) as told, transaction(database) as connection:
            await connection.execute(f'SET LOCAL plan_cache_mode = {planned}')
            await connection.execute('DISCARD PLANS')
            await connection.execute(
                """INSERT INTO samples (dataset_id, filepath, media_type, metadata)
                   SELECT 1, 's3://more/' || i, 'object', jsonb_build_object('parent_id', i)
                     FROM generate_series($1::int, $1::int + 99) i""",
                first + 2000,
            )
            gone = [first + 2900 + n for n in range(100)]
            await connection.execute('DELETE FROM samples WHERE id = ANY($1::int[])', gone)
        tell(f'{installation.__name__}, {planned}', told)
        deleted, (wrote,) = told['the delete'], [note for name, note in told.items() if 'INSERT' in name]
        assert wrote['rows'] == 200 and wrote['samples_pkey'] >= 200
        assert deleted['idx_samples_image_objects'] >= 100
        assert deleted['rows'] <= 500

    registry_database(scenario)
