"""An object's arrival in a mirror reads its own image and no more. Written from the piece's contract and from what the
code did before it, not from its code.

A mirror knows its samples by the primary's ids in `mirror_samples`: that is where a sync looks up the image an object
names. What is counted is every row of `mirror_samples` read during a whole sync, from the server's counters, never the
time. The sync is the suite's own (test_follower_sync): the real one, one database playing both parts.

The state is placed by the test: autovacuum is off for `samples` and `mirror_samples` from their first rows, and the
test's own ANALYZE runs before the new mirror is made. With another mirror there, the statistics of `mirror_samples`
know that one's dataset and not the new one: this is where every object read the mirror as far as it had come. In the
first mirror of all, `mirror_samples` has no statistics, and an object cost a few rows before this piece too: the case
a mend must not break.

The size is 1,500 images and 3,000 objects, and not the 10,000 images the contract measured: those take a minute a case.
The bound of 100 rows an object, everything the sync reads counted, still tells the two apart: it was over 1,000 before
this piece, and the sync's own joins, which read the mirror once a step, come to about ten."""

import os

import pytest

from backend import follower_sync
from backend.routers import followers
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_follower_sync import mirror_of, setup, sync
from backend.tests.test_ingest_reads_its_own_rows_spec import run

registry_database = registry_helpers.registry_database
bulk_setup, USER = registry_helpers.bulk_setup, registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)

ALL_FIRST, EACH_WITH_ITS_OBJECTS = 'all images first', 'each image with its objects'
ANOTHER_MIRROR, ANOTHER_DATASET = 'beside another mirror', 'the first mirror, beside another dataset'
BLOCK = followers.BLOCK
SESSIONS = 2  # the pool's
ROWS_READ = "SELECT seq_tup_read + idx_tup_fetch FROM pg_stat_user_tables WHERE relid = 'mirror_samples'::regclass"


def laid_out(first, images, each, order) -> list[tuple[int, int | None]]:
    """A primary's samples by id, from `first` on: (its id, the image it names, None for an image)."""
    if order == ALL_FIRST:
        pictures = range(first, first + images)
        return [
            *((picture, None) for picture in pictures),
            *((first + images + n, pictures[n % images]) for n in range(images * each)),
        ]
    return [
        (picture + n, picture if n else None)
        for picture in range(first, first + images * (each + 1), each + 1)
        for n in range(each + 1)
    ]


async def fill(database, dataset_id, rows):
    async with bulk_setup(database) as connection:
        await connection.execute(
            """INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
               SELECT id, $1, 's3://primary/' || id || '.jpg', CASE WHEN parent IS NULL THEN 'image' ELSE 'object' END,
                      CASE WHEN parent IS NULL THEN '{}' ELSE jsonb_build_object('parent_id', parent) END
                 FROM unnest($2::int[], $3::int[]) AS laid(id, parent) ORDER BY id""",
            dataset_id,
            [sample_id for sample_id, _ in rows],
            [parent for _, parent in rows],
        )


async def analyse(database):
    await database.execute('ANALYZE samples')
    await database.execute('ANALYZE mirror_samples')


async def rows_read(database) -> int:
    """The rows of `mirror_samples` read so far, what each of the pool's sessions has not reported yet included."""
    held = [await database.pool.acquire() for _ in range(SESSIONS)]
    for connection in held:
        await connection.execute('SELECT pg_stat_force_next_flush()')
    for connection in held:
        await database.pool.release(connection)
    return await database.fetchval(ROWS_READ)


async def followed(database, link_id, dataset_id) -> int:
    """This dataset of the primary's copied into a mirror of its own: the mirror's dataset."""
    follower = await database.fetchval('SELECT id FROM followers')
    await followers.follow_dataset(follower, dataset_id, followers.FollowOptions(tags='both'), user=USER)
    result = await sync(database, link_id)
    assert result.result == {'failed': [], 'waiting': 0}
    return (await mirror_of(database))['dataset_id']


@pytest.mark.parametrize('order', [ALL_FIRST, EACH_WITH_ITS_OBJECTS])
@pytest.mark.parametrize('beside', [ANOTHER_MIRROR, ANOTHER_DATASET])
def test_an_object_reads_only_its_image_in_a_new_mirror(registry_database, monkeypatch, order, beside):
    """The primary's samples lie in two blocks of ids and are copied a block a step: with all images first, the second
    step's objects name images the first brought; with each image beside its objects, images of their own step. Every
    object ends linked to the copy of its own image."""
    images, each = 1_500, 2
    objects = images * each
    rows = laid_out(1_000 * BLOCK - (images + objects) // 2, images, each, order)

    async def scenario(database):
        monkeypatch.setattr(follower_sync, 'COPY_BLOCKS', 1)
        for table in ('samples', 'mirror_samples'):
            await database.execute(f'ALTER TABLE {table} SET (autovacuum_enabled = false)')
        _, link_id = await setup(monkeypatch, database)
        await fill(database, 2, laid_out(2_000 * BLOCK, 500, 1, order))
        if beside == ANOTHER_MIRROR:
            await followed(database, link_id, 2)
        await fill(database, 1, rows)
        await analyse(database)
        known = """SELECT count(*) FROM pg_stats WHERE schemaname = current_schema() AND tablename = 'mirror_samples'
                   AND attname = 'dataset_id'"""
        assert await database.fetchval(known) == (1 if beside == ANOTHER_MIRROR else 0)

        before = await rows_read(database)
        mirror = await followed(database, link_id, 1)
        read = await rows_read(database) - before
        print(f'{beside}, {order}: {read} rows of mirror_samples read for {objects} objects, {read / objects:.1f} each')

        assert (await mirror_of(database))['copy_total'] == 2
        await analyse(database)  # for the test's own look at the links
        linked = await database.fetch(
            """SELECT there.origin_id AS sample, image.origin_id AS image
                 FROM mirror_samples there JOIN samples here ON here.id = there.sample_id
                 LEFT JOIN mirror_samples image ON image.sample_id = here.parent_id
                WHERE there.dataset_id = $1 ORDER BY 1""",
            mirror,
        )
        assert [(row['sample'], row['image']) for row in linked] == rows
        assert read < 100 * objects, f'{beside}, {order}: {read / objects:.1f} rows read for each object'

    run(registry_database, scenario, pool_size=SESSIONS)
