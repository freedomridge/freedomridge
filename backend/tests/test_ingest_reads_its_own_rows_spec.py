"""An upload does not read the whole dataset for each row it adds. Written from the piece's contract and from what the
code did before it, not from its code.

Reads are counted, never timed: rows of `samples` fetched by scans of the table and of its indexes, from the server's
own counters. `samples` is the test's own table (registry_database makes a schema of its own for each test, and drops
it), so nothing else reads it, and it is empty when the test begins.

How the state is placed, so that neither the machine nor autovacuum decides it:
- Autovacuum is off for the table from its first row, so only the test's own ANALYZE gives the planner statistics.
  "Never analysed" is asserted: reltuples is -1.
- One session does everything (a pool of one connection; its backend pid is asserted to stay the same), from the
  table's first rows: 16 images, then each image's two objects in a request of its own, as the importers send them. The
  plans it keeps are made then, on a table of a few pages (asserted).
- Nothing changes the table's definition afterwards: that would discard the plans, and the fault with them.
- The measured requests say `on_duplicate: skip`, the importers' default. With `error` a request also looks its own
  paths up among the stored samples, which is a read of the request and not of its triggers.

Where a session waits for another one, the test holds a row in a transaction of its own and lets it go once the server
shows the other session waiting to write that very row. No test depends on how fast anything runs: the limits only
make a test that hangs fail."""

import asyncio
import json
import os
import re
import time
from typing import Any

import asyncpg
import pytest
from fastapi import HTTPException

from backend import dataset_deletion
from backend.routers import datasets
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_object_parent_column import column

registry_database = registry_helpers.registry_database
bulk_setup, USER = registry_helpers.bulk_setup, registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)

LIMIT = 120  # seconds a test may take, to fail clearly
FIRST_IMAGES = 16
STATEMENT = 500  # the samples add_samples inserts in one statement

NEVER = 'never analysed'
AT_FIRST = 'analysed when it held its first 16 images'
BEFORE_WAITING = 'analysed after the images, before the waiting objects came'
BEFORE_DATASET = 'analysed before the dataset came'
NOW = 'analysed now'

FACTS = """
    SELECT pg_backend_pid() AS session, c.reltuples::bigint AS seen,
           pg_relation_size(c.oid) / current_setting('block_size')::int AS pages,
           (SELECT count(*) FROM samples) AS held,
           (SELECT sum(analyze_count)::int FROM pg_stat_user_tables WHERE schemaname = current_schema()) AS analyses
      FROM pg_class c WHERE c.oid = 'samples'::regclass"""
ROWS_READ = "SELECT seq_tup_read + idx_tup_fetch FROM pg_stat_user_tables WHERE relid = 'samples'::regclass"
# The functions the triggers of `samples` run that know parent_id, as the database holds them.
PARENT_FUNCTIONS = """
    SELECT DISTINCT p.proname::text AS name, p.prosrc AS body FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid
     WHERE t.tgrelid = 'samples'::regclass AND NOT t.tgisinternal AND p.prosrc ~ 'parent_id'"""
# What a statement that analyses, or asks for the planner's statistics, has to name.
STATISTICS = re.compile(r'\b(analyze|reltuples|relpages|pg_stat\w*)\b', re.IGNORECASE)

# Samples as a test writes them itself: with their ids, in the order given, in one statement.
WRITE = """
    INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
    SELECT id, dataset_id, 's3://written/' || id || '.jpg', media_type, metadata
      FROM jsonb_to_recordset($1::jsonb)
           AS sent(position integer, id integer, dataset_id integer, media_type text, metadata jsonb)
     ORDER BY position"""


def run(registry_database, scenario, **options):
    async def bounded(database):
        async with asyncio.timeout(LIMIT):
            await scenario(database)

    registry_database(bounded, **options)


def images(prefix, count):
    return [{'filepath': f's3://{prefix}/{n}.jpg', 'metadata': {'n': n}} for n in range(count)]


def objects(prefix, parents):
    return [
        {'filepath': f's3://{prefix}/{n}.jpg', 'media_type': 'object', 'metadata': {'parent_id': parent}}
        for n, parent in enumerate(parents)
    ]


async def send(samples, dataset_id=1) -> list[int]:
    """One request, all of its samples new: their ids, in order."""
    answer = await datasets.add_samples(dataset_id, {'samples': samples, 'on_duplicate': 'skip'}, user=USER)
    assert len(answer['ids']) == len(samples)
    return answer['ids']


async def write(database, *rows):
    """Samples written in one statement: (id, dataset, media type, metadata) each."""
    names = ('id', 'dataset_id', 'media_type', 'metadata')
    await database.execute(WRITE, [{'position': n, **dict(zip(names, row))} for n, row in enumerate(rows)])


class Upload:
    """The one session of a test that counts reads, and what the test did to the table's statistics."""

    def __init__(self, database):
        self.database = database
        self.session = None
        self.analyses = 0
        self.seen = -1
        self.sent: list[str] = []  # the statements of the requests, without the test's own

    async def begin(self):
        await self.database.execute('ALTER TABLE samples SET (autovacuum_enabled = false)')
        facts = await self.facts()
        assert (facts['held'], facts['seen'], facts['analyses']) == (0, -1, 0)
        self.session = facts['session']

    async def facts(self):
        return dict(await self.database.fetchrow(FACTS))

    async def analyse(self):
        await self.database.execute('ANALYZE samples')
        self.analyses += 1
        self.seen = (await self.facts())['seen']
        assert self.seen > 0

    async def add(self, samples, dataset_id=1) -> list[int]:
        def note(query):
            self.sent.append(query.query)

        async with self.database.pool.acquire() as connection:  # the pool's one: the request's too
            connection.add_query_logger(note)
        ids = await send(samples, dataset_id)
        async with self.database.pool.acquire() as connection:
            connection.remove_query_logger(note)
        return ids

    async def first_rows(self, analysed) -> list[int]:
        """16 images, then each one's two objects in a request of its own. The session's plans are made here."""
        first = await self.add(images('first', FIRST_IMAGES))
        if analysed:
            await self.analyse()
        for n, image in enumerate(first):
            made = await self.add(objects(f'first-objects-{n}', [image, image]))
            assert await column(self.database, *made) == [image, image]
        await self.add(images('second', 4))
        facts = await self.facts()
        assert facts['held'] == 3 * FIRST_IMAGES + 4 and facts['pages'] <= 6, facts
        return first

    async def grow(self, count, dataset_id=1) -> list[int]:
        """Images by the same session, in one statement of the test's own."""
        async with bulk_setup(self.database) as connection:
            held = await connection.fetchval('SELECT count(*)::int FROM samples')
            rows = await connection.fetch(
                """INSERT INTO samples (dataset_id, filepath, media_type, metadata)
                   SELECT $2, 's3://grown/' || $3 + n || '.jpg', 'image', jsonb_build_object('n', n)
                     FROM generate_series(1, $1::int) n RETURNING id""",
                count,
                dataset_id,
                held,
            )
        return [row['id'] for row in rows]

    async def new_session(self):
        """The pool's one connection is closed, and the next statement opens another."""
        await self.database.pool.expire_connections()
        session = (await self.facts())['session']
        assert session != self.session
        self.session = session

    async def rows_read(self) -> int:
        await self.database.execute('SELECT pg_stat_force_next_flush()')
        return await self.database.fetchval(ROWS_READ)

    async def reads_of(self, *writes) -> int:
        """The rows of `samples` read by these writes, made one after another."""
        before = await self.rows_read()
        for made in writes:
            await made
        return await self.rows_read() - before

    async def left_the_statistics_alone(self):
        """Rule 3: only the test analysed anything, and no request asked for statistics. The parent functions neither
        (what they may ask is the size of the table's file)."""
        facts = await self.facts()
        assert facts['session'] == self.session, 'the requests did not share one session'
        assert (facts['analyses'], facts['seen']) == (self.analyses, self.seen), facts
        assert any('INSERT INTO samples' in statement for statement in self.sent)
        assert [statement for statement in self.sent if STATISTICS.search(statement)] == []
        functions = await self.database.fetch(PARENT_FUNCTIONS)
        assert {'samples_set_parent', 'samples_link_new_children'} <= {row['name'] for row in functions}
        bodies = {row['name']: re.sub(r'--[^\n]*', '', row['body']) for row in functions}
        assert [name for name, body in bodies.items() if STATISTICS.search(body)] == []


# --- rule 1: an object's arrival reads its own image and no more ---


@pytest.mark.parametrize('seen', [NEVER, AT_FIRST, NOW])
def test_an_object_reads_only_its_image_however_small_the_table_was_when_its_session_began(registry_database, seen):
    """40 objects in requests of two, at 10,000 samples, by the session that has ingested since the first rows: the
    object's trigger reads its image, and the parent key's check reads it again. Two rows an object. The objects name
    the newest images, as an upload's do: a look that goes through the dataset stops at the image it wants, so an older
    image would show less of what it reads."""
    grown, measured, most = 10_000, 40, 2

    async def scenario(database):
        upload = Upload(database)
        await upload.begin()
        await upload.first_rows(analysed=seen == AT_FIRST)
        parents = (await upload.grow(grown))[-measured:]
        if seen == NOW:
            await upload.analyse()
        made: list[int] = []

        async def two_objects(start):
            made.extend(await upload.add(objects(f'measured-{start}', parents[start : start + 2])))

        read = await upload.reads_of(*(two_objects(start) for start in range(0, measured, 2)))
        held = (await upload.facts())['held']
        print(f'{seen}: {read} rows of samples read for {measured} objects at {held} samples')
        assert await column(database, *made) == parents
        await upload.left_the_statistics_alone()
        assert read <= most * measured, f'{seen}: {read / measured:.1f} rows read for each object at {held} samples'

    run(registry_database, scenario, pool_size=1)


@pytest.mark.parametrize('each', [7, 500])
@pytest.mark.parametrize('before', [400, 10_000])
def test_a_second_dataset_reads_two_rows_an_object_from_its_first_request(registry_database, before, each):
    """A dataset is there and the table analysed, so the statistics know that dataset and no other. A new one is then
    uploaded by the same session as the importers send it: 16 images, then the objects of one image a request. Two rows
    an object in every request, the first included. (A planner that looks at the new dataset's own id finds it nowhere
    in its statistics, and takes an index that reads all of it.)"""
    rounds, with_objects = (6, FIRST_IMAGES) if each == 7 else (1, FIRST_IMAGES // 2)

    async def scenario(database):
        upload = Upload(database)
        await upload.begin()
        await upload.first_rows(analysed=False)
        await upload.grow(before)
        await upload.analyse()
        read: list[int] = []
        for turn in range(rounds):
            arrived = await upload.add(images(f'new-{turn}', FIRST_IMAGES), dataset_id=2)
            for n, image in enumerate(arrived[:with_objects]):
                request = upload.add(objects(f'new-{turn}-{n}', [image] * each), dataset_id=2)
                read.append(await upload.reads_of(request))
        linked = await database.fetchval('SELECT count(parent_id) FROM samples WHERE dataset_id = 2')
        print(f'after {before} analysed, {each} a request: {sum(read)} rows of samples read for {linked} objects')
        assert linked == rounds * with_objects * each
        await upload.left_the_statistics_alone()
        over = {f'request {n}': rows for n, rows in enumerate(read, 1) if rows > 2 * each}
        assert not over, f'at most {2 * each} rows for the {each} objects of a request: {over}'

    run(registry_database, scenario, pool_size=1)


@pytest.mark.parametrize('seen', [BEFORE_DATASET, NEVER])
def test_a_new_sessions_first_objects_read_only_their_image(registry_database, seen):
    """A session adds its first objects to a dataset that others grew to 3,000 images: two rows each, from the first."""

    async def scenario(database):
        upload = Upload(database)
        await upload.begin()
        if seen == BEFORE_DATASET:
            await upload.first_rows(analysed=False)
            await upload.grow(400)
            await upload.analyse()
        parents = (await upload.grow(3_000, dataset_id=2))[-10:]
        await upload.new_session()
        read = []
        for start in range(0, len(parents), 2):
            request = upload.add(objects(f'new-session-{start}', parents[start : start + 2]), dataset_id=2)
            read.append(await upload.reads_of(request))
        print(f'{seen}: rows of samples read by the first five requests of a new session, two objects each: {read}')
        assert await database.fetchval('SELECT count(parent_id) FROM samples WHERE dataset_id = 2') == len(parents)
        await upload.left_the_statistics_alone()
        assert max(read) <= 2 * 2, f'{seen}: at most 4 rows for the two objects of a request: {read}'

    run(registry_database, scenario, pool_size=1)


# --- rule 2: an image's arrival reads the objects waiting for it and no more ---


@pytest.mark.parametrize('seen', [NEVER, AT_FIRST, BEFORE_WAITING, NOW])
def test_images_read_only_the_objects_that_wait_for_them(registry_database, seen):
    """Statements of images on a table where nothing waits; where 3,000 objects wait for other images; where 30 objects
    wait for ten of the images; and one statement for two datasets with objects waiting in both. A statement may read
    four rows for each object it links (the object found, the object written, and its image read by the object's own
    trigger and by the parent key's check) and one a dataset: nothing grows with the objects it does not link."""
    waiting, waiting_elsewhere, awaited = 3_000, 300, 30
    coming = 1_000_000  # the first id of the images the 30 wait for
    most = {
        'nothing waits': 1,
        'all wait for other images': 1,
        'thirty wait for these': awaited * 4 + 1,
        'two datasets': 2,
    }

    async def scenario(database):
        upload = Upload(database)
        await upload.begin()
        await upload.first_rows(analysed=seen == AT_FIRST)
        await upload.grow(2_000)
        if seen in (BEFORE_WAITING, NOW):
            await upload.analyse()
        read = {'nothing waits': await upload.reads_of(upload.add(images('none', STATEMENT)))}

        for start in range(0, waiting, STATEMENT):  # for images that never come
            await upload.add(objects(f'waiting-{start}', range(5_000_000 + start, 5_000_000 + start + STATEMENT)))
        await upload.add(objects('elsewhere', range(6_000_000, 6_000_000 + waiting_elsewhere)), dataset_id=2)
        names = [coming + n % 10 for n in range(awaited)]
        children = await upload.add(objects('awaited', names))
        if seen == NOW:
            await upload.analyse()

        read['all wait for other images'] = await upload.reads_of(upload.add(images('other', STATEMENT)))
        assert await column(database, *children) == [None] * awaited
        await database.execute("SELECT setval('samples_id_seq', $1)", coming - 1)
        read['thirty wait for these'] = await upload.reads_of(upload.add(images('these', STATEMENT)))
        read['two datasets'] = await upload.reads_of(
            database.execute(
                """INSERT INTO samples (dataset_id, filepath, media_type)
                   SELECT 1 + n % 2, 's3://both/' || n || '.jpg', 'image' FROM generate_series(1, 200) n""",
            ),
        )
        held = (await upload.facts())['held']
        print(f'{seen}: rows of samples read by a statement of images, at {held} samples at the end: {read}')

        assert await column(database, *children) == names
        unlinked = "SELECT count(*) FROM samples WHERE media_type = 'object' AND parent_id IS NULL"
        assert await database.fetchval(unlinked) == waiting + waiting_elsewhere
        await upload.left_the_statistics_alone()
        over = {name: f'{read[name]} rows, at most {most[name]}' for name in most if read[name] > most[name]}
        assert not over, f'{seen}: {over}'

    run(registry_database, scenario, pool_size=1)


# --- rule 4: the same links in every order ---

IMAGE, VIDEO, ELSEWHERE, CROP, LATER, LATER_ELSEWHERE = range(1_000_001, 1_000_007)
FIRST_OBJECT = 1_000_101  # the objects' ids, in the order below
# What each object's metadata.parent_id holds (its dataset is 1 unless it says so), and what its column holds then.
NAMED: dict[str, tuple[Any, int | None]] = {
    'an image': (IMAGE, IMAGE),
    'the same image again': (IMAGE, IMAGE),
    'an image, as text': (str(IMAGE), IMAGE),
    'an image, with leading zeros': (f'000{IMAGE}', IMAGE),
    'a video': (VIDEO, VIDEO),
    'an image, in more digits than an id has': (f'00000{IMAGE}', None),
    'an image of another dataset': (ELSEWHERE, None),
    'an image, from another dataset': (IMAGE, None),
    'a sample that is an object': (FIRST_OBJECT, None),
    'a sample that is an object written after it': (FIRST_OBJECT + 40, None),
    'itself': (FIRST_OBJECT + 10, None),
    'nothing there': (77_000_000, None),
    'nothing an id can be': (99_999_999_999, None),
    'null': (None, None),
    'text': ('abc', None),
    'empty text': ('', None),
    'a negative number': (-IMAGE, None),
    'a fraction': (IMAGE + 0.5, None),
    'a plus sign': (f'+{IMAGE}', None),
    'a space': (f' {IMAGE}', None),
    'zero': (0, None),
    'zeros': ('000', None),
    'true': (True, None),
    'a list': ([IMAGE], None),
    'an object': ({'id': IMAGE}, None),
    'an image to come': (LATER, None),
    'an image to come, with leading zeros': (f'00{LATER}', None),
    'an image to come, from another dataset': (LATER, None),
    'an image to come in another dataset': (LATER_ELSEWHERE, None),
}
LINKED_LATER = {'an image to come': LATER, 'an image to come, with leading zeros': LATER}
ORDERS = {
    'images first': lambda parents, children: [parents, children],
    'objects first': lambda parents, children: [children, parents],
    'one statement, images first': lambda parents, children: [[*parents, *children]],
    'one statement, objects first': lambda parents, children: [[*children, *parents]],
}


@pytest.mark.parametrize('order', list(ORDERS))
def test_the_links_are_the_same_in_every_order(registry_database, order):
    """Whatever an object names, and whichever is written first, no write fails and its column ends the same. An object
    whose image is not there keeps waiting, and is linked when it comes."""
    ids = {name: FIRST_OBJECT + n for n, name in enumerate(NAMED)}
    assert ids['itself'] == NAMED['itself'][0]

    async def scenario(database):
        async def links():
            by_id = dict(await database.fetch("SELECT id, parent_id FROM samples WHERE media_type = 'object'"))
            return {name: by_id[sample_id] for name, sample_id in ids.items()}

        parents = [
            (IMAGE, 1, 'image', {}),
            (VIDEO, 1, 'video', {}),
            (ELSEWHERE, 2, 'image', {}),
            (CROP, 1, 'image', {'parent_id': IMAGE}),  # a crop made of an image: an image, never linked
        ]
        children = [
            (ids[name], 2 if 'from another dataset' in name else 1, 'object', {'parent_id': value})
            for name, (value, _) in NAMED.items()
        ]
        children.append((FIRST_OBJECT + 40, 1, 'object', {'label': 'names nothing'}))
        for statement in ORDERS[order](parents, children):
            await write(database, *statement)
        expected = {name: parent for name, (_, parent) in NAMED.items()}
        assert await links() == expected

        await write(database, (LATER, 1, 'image', {}), (LATER_ELSEWHERE, 2, 'image', {}))
        assert await links() == {**expected, **LINKED_LATER}
        assert await column(database, CROP, FIRST_OBJECT + 40) == [None, None]

    run(registry_database, scenario)


@pytest.mark.parametrize('other', ['being deleted', 'open'])
def test_an_object_of_another_dataset_that_names_the_new_id_is_never_written(registry_database, other):
    """An image arrives in one dataset under the id that waiting objects of two datasets name: its own dataset's are
    linked, and the other dataset's object is not touched. With that dataset being deleted, as the product seals it,
    a write to its row would be refused and the upload with it: that the upload succeeds is what the first case rests
    on. The second rests on the row's version, which any write changes. The upload's own dataset has objects waiting,
    so the linking has work to do."""
    coming, own, others = 2_000_001, [1_000_101, 1_000_102], 1_000_201

    async def scenario(database):
        await write(
            database,
            (own[0], 1, 'object', {'parent_id': coming}),
            (own[1], 1, 'object', {'parent_id': f'00{coming}'}),
            (others, 2, 'object', {'parent_id': str(coming)}),
        )
        if other == 'being deleted':
            await dataset_deletion.submit(database.pool, 2, USER['id'])
            with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError, match='being deleted'):
                await database.execute('UPDATE samples SET heading = 90 WHERE id = $1', others)
        row = 'SELECT xmin::text, ctid::text, parent_id, metadata FROM samples WHERE id = $1'
        before = await database.fetchrow(row, others)
        await database.execute("SELECT setval('samples_id_seq', $1)", coming - 1)
        assert await send(images('coming', 1)) == [coming]
        assert await column(database, *own) == [coming, coming]
        assert await database.fetchrow(row, others) == before
        assert (before['parent_id'], before['metadata']) == (None, {'parent_id': str(coming)})

    run(registry_database, scenario)


# --- rule 5: what the linking writes, and another session in between ---


def test_the_linking_itself_writes_the_id_of_the_image(registry_database):
    """With the objects' own trigger off, which derives the column again on every write of it, the column holds what
    the linking wrote: the id of the image each object names, also where it names it with leading zeros."""

    async def scenario(database):
        first, second, other = 2_000_001, 2_000_002, 2_000_009
        named = [first, str(first), f'00{first}', second, other]
        ids = list(range(1_000_101, 1_000_101 + len(named)))
        await write(database, *((sample_id, 1, 'object', {'parent_id': name}) for sample_id, name in zip(ids, named)))
        await database.execute('ALTER TABLE samples DISABLE TRIGGER trg_samples_parent_update')
        await write(database, (first, 1, 'image', {}), (second, 1, 'image', {}))
        assert await column(database, *ids) == [first, first, first, second, None]

    run(registry_database, scenario)


THERE, COMING = 1_000_001, 2_000_001  # an image that is there, and the id the upload's image gets
HELD, BESIDE = 1_000_101, 1_000_102  # two objects that wait for the upload's image
# A session waiting to write the row of `samples` with this id ($2), which the session $1 holds: it has the row's own
# lock and waits for that session's transaction to end.
WAITS_TO_WRITE = """
    SELECT count(*) > 0 FROM pg_locks held JOIN pg_locks awaited ON awaited.pid = held.pid
     WHERE held.locktype = 'tuple' AND held.relation = 'samples'::regclass AND held.granted
       AND format('(%s,%s)', held.page, held.tuple) = (SELECT ctid::text FROM samples WHERE id = $2)
       AND awaited.locktype = 'transactionid' AND NOT awaited.granted AND $1 = ANY(pg_blocking_pids(awaited.pid))"""


async def upload_while(database, statement, *arguments) -> str:
    """The image COMING added by a request, while another session has changed HELD with `statement` and not committed:
    the request's linking reads HELD as it was, still waiting, and stops at its row to write it. The change is
    committed then, and the request goes on. The version of the row that the change left (its xmin)."""
    await database.execute("SELECT setval('samples_id_seq', $1)", COMING - 1)
    async with database.pool.acquire() as second:
        transaction = second.transaction()
        await transaction.start()
        await second.execute(statement, *arguments)
        version = await second.fetchval('SELECT xmin::text FROM samples WHERE id = $1', HELD)
        session = await second.fetchval('SELECT pg_backend_pid()')
        request = asyncio.create_task(send(images('coming', 1)))
        try:
            deadline = time.monotonic() + LIMIT / 2
            while not await database.fetchval(WAITS_TO_WRITE, session, HELD):
                assert not request.done(), 'the request ended without waiting to write the held object'
                assert time.monotonic() < deadline, 'the request neither ended nor waited to write the held object'
                await asyncio.sleep(0.01)
        finally:
            await transaction.commit()
            (answer,) = await asyncio.gather(request, return_exceptions=True)
    assert answer == [COMING], f'the request failed: {answer!r}'
    return version


# What the other session leaves in HELD's metadata (None: it deletes the object), and the column then.
CHANGES: dict[str, tuple[dict[str, Any] | None, int | None]] = {
    'a text that names nothing': ({'parent_id': 'abc', 'label': 'weed'}, None),
    'no parent_id any more': ({'label': 'weed'}, None),
    'an image that has not come': ({'parent_id': 77_000_000, 'label': 'weed'}, None),
    'an image that is there': ({'parent_id': THERE, 'label': 'weed'}, THERE),
    'the same image, another label': ({'parent_id': COMING, 'label': 'maize'}, COMING),
    'deleted': (None, None),
}


@pytest.mark.parametrize('change', list(CHANGES))
def test_a_waiting_object_changed_while_its_image_arrives_fails_nothing(registry_database, change):
    """The upload succeeds, the object ends as the change says, and the one beside it is linked. An object the other
    session linked to an image that is there is not written again: its row is the version that session left."""
    metadata, parent = CHANGES[change]

    async def scenario(database):
        await write(database, (THERE, 1, 'image', {}))
        waiting = {'parent_id': COMING, 'label': 'weed'}
        await write(database, (HELD, 1, 'object', waiting), (BESIDE, 1, 'object', waiting))
        if metadata is None:
            version = await upload_while(database, 'DELETE FROM samples WHERE id = $1', HELD)
        else:
            version = await upload_while(
                database,
                'UPDATE samples SET metadata = $2::jsonb WHERE id = $1',
                HELD,
                metadata,
            )
        assert await column(database, BESIDE) == [COMING]
        row = await database.fetchrow('SELECT metadata, parent_id, xmin::text FROM samples WHERE id = $1', HELD)
        if metadata is None:
            assert row is None
        else:
            assert (row['metadata'], row['parent_id']) == (metadata, parent)
        if parent == THERE:
            assert row['xmin'] == version, 'an object another session had linked was written again'

    run(registry_database, scenario)


def test_an_object_linked_by_another_session_meanwhile_is_not_written_again(registry_database):
    """The writing asks again whether the object still waits, and not only whether it still names the image."""

    async def scenario(database):
        await write(database, (THERE, 1, 'image', {}))
        waiting = {'parent_id': COMING}
        await write(database, (HELD, 1, 'object', waiting), (BESIDE, 1, 'object', waiting))
        # Why the objects' own trigger is off: with it on, another session links an object only by changing the image
        # it names (it cannot link it to the upload's image, which is not committed), and then "still names the image"
        # alone would keep the row from being written: the test above. Off, the object can be linked while its
        # metadata still names the upload's image, so only "still waits" is left to keep it as it is.
        await database.execute('ALTER TABLE samples DISABLE TRIGGER trg_samples_parent_update')
        version = await upload_while(database, 'UPDATE samples SET parent_id = $2 WHERE id = $1', HELD, THERE)
        row = await database.fetchrow('SELECT parent_id, xmin::text FROM samples WHERE id = $1', HELD)
        assert (row['parent_id'], row['xmin']) == (THERE, version)
        assert await column(database, BESIDE) == [COMING]

    run(registry_database, scenario)


# --- rule 11: nothing else changes ---


def test_a_small_mixed_request_writes_and_answers_as_before(registry_database):
    """Images and objects in one request, an object before its image: the answer, the samples, their fields and values,
    the vector, its pending row and the hash."""

    async def scenario(database):
        first = await database.fetchval("SELECT setval('samples_id_seq', last_value + 100) + 1 FROM samples_id_seq")
        weed, photo, video, maize, loose = range(first, first + 5)
        samples: list[dict[str, Any]] = [
            {
                'filepath': 's3://mixed/weed.jpg',
                'media_type': 'object',
                'metadata': {'parent_id': photo, 'label': 'weed', 'area': 2.5},
            },
            {
                'filepath': 's3://mixed/photo.jpg',
                'created_at': '2001-06-01T12:00:00',
                'tags': ['checked'],
                'metadata': {'crop': 'corn'},
                'location': {'type': 'Point', 'coordinates': [-89.5, 40.25]},
                'heading': 90,
                'embeddings': {'clip': [1.0, 0.0]},
                'hashes': {'phash': 'ff00ff00ff00ff00'},
            },
            {'filepath': 's3://mixed/run.mp4', 'metadata': {'crop': 'soy'}},
            {
                'filepath': 's3://mixed/maize.jpg',
                'media_type': 'object',
                'metadata': {'parent_id': video, 'label': 'maize'},
            },
            {'filepath': 's3://mixed/loose.jpg', 'media_type': 'object', 'metadata': {'label': 'weed'}},
        ]
        answer = await datasets.add_samples(1, {'samples': samples}, user=USER)
        assert answer == {'message': 'Added 5 samples', 'ids': [weed, photo, video, maize, loose]}

        rows = await database.fetch(
            """SELECT id, filepath, media_type, parent_id, tags, heading, lon, lat, metadata,
                      created_at = '2001-06-01T12:00:00Z' AS as_dated
                 FROM samples WHERE dataset_id = 1 ORDER BY id""",
        )
        assert [tuple(row) for row in rows] == [
            (weed, 's3://mixed/weed.jpg', 'object', photo, [], None, None, None, samples[0]['metadata'], False),
            (photo, 's3://mixed/photo.jpg', 'image', None, ['checked'], 90.0, -89.5, 40.25, {'crop': 'corn'}, True),
            (video, 's3://mixed/run.mp4', 'video', None, [], None, None, None, {'crop': 'soy'}, False),
            (maize, 's3://mixed/maize.jpg', 'object', video, [], None, None, None, samples[3]['metadata'], False),
            (loose, 's3://mixed/loose.jpg', 'object', None, [], None, None, None, {'label': 'weed'}, False),
        ]
        fields = await database.fetch(
            """SELECT field_name, f.field_type, sample_count, min_value, max_value,
                      ARRAY(SELECT unnest(unique_values) ORDER BY 1) AS listed, values_complete
                 FROM dataset_fields f JOIN dataset_field_stats s USING (dataset_id, field_name)
                WHERE dataset_id = 1 AND origin = 'metadata' ORDER BY field_name""",
        )
        assert [tuple(row) for row in fields] == [
            ('area', 'number', 1, 2.5, 2.5, ['2.5'], True),
            ('crop', 'string', 2, None, None, ['corn', 'soy'], True),
            ('label', 'string', 3, None, None, ['maize', 'weed'], True),
            ('parent_id', 'number', 2, photo, video, [str(photo), str(video)], True),
        ]
        vectors = await database.fetch('SELECT dataset_id, sample_id, field_name, vector::text FROM embeddings')
        assert [tuple(row) for row in vectors] == [(1, photo, 'clip', '[1,0]')]
        pending = await database.fetch('SELECT dataset_id, sample_id, field_name FROM embedding_projection_pending')
        assert [tuple(row) for row in pending] == [(1, photo, 'clip')]
        hashes = await database.fetch('SELECT sample_id, field_name, hash_hex FROM sample_hashes')
        assert [tuple(row) for row in hashes] == [(photo, 'phash', 'ff00ff00ff00ff00')]

    run(registry_database, scenario)


def test_requests_that_send_samples_again_answer_and_link_as_before(registry_database):
    """The same object sent again in each mode (error, skip, update), beside a new one, and a request refused for a
    value of the wrong type, which writes nothing."""

    async def scenario(database):
        first, second = await send(images('image', 2))
        (known,) = await send(objects('known', [first]))
        again = objects('known', [second])

        answer = await datasets.add_samples(1, {'samples': [*again, *objects('new-a', [first])]}, user=USER)
        assert answer.status_code == 409
        (made,) = json.loads(answer.body)['ids']
        assert json.loads(answer.body) == {
            'message': '1 duplicate filepath(s)',
            'ids': [made],
            'existing': {'s3://known/0.jpg': known},
        }
        assert await column(database, known, made) == [first, first]

        payload = {'samples': [*again, *objects('new-b', [second])], 'on_duplicate': 'skip'}
        answer = await datasets.add_samples(1, payload, user=USER)
        (made,) = answer['ids']
        assert answer == {'message': 'Added 1 samples', 'ids': [made], 'skipped': 1}
        assert await column(database, known, made) == [first, second]

        payload = {'samples': [*again, *objects('new-c', [first])], 'on_duplicate': 'update'}
        answer = await datasets.add_samples(1, payload, user=USER)
        made = answer['ids'][1]
        assert answer == {'message': 'Added 2 samples', 'ids': [known, made]}
        assert await column(database, known, made) == [second, first]

        with pytest.raises(HTTPException) as refused:
            await send([*images('refused', 1), *objects('refused-object', ['junk'])])
        assert refused.value.status_code == 422
        assert await database.fetchval('SELECT count(*) FROM samples') == 6

    run(registry_database, scenario)
