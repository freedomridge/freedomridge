"""An object finds its image by the image's id alone, and is given it only when the two are of one dataset. Written from
the piece's contract (its rules 1, 2, 2b, 4 and 5) and from what the release before does, not from the change.

Rules 2, 2b and 4 are what must stay as it was, so those tests pass before the piece too: which image each writer of
`samples.parent_id` gives an object, whatever `metadata.parent_id` names; that a request which names another dataset's
ids never touches that dataset; and that an image's delete takes its objects, whatever deletes it.

Rules 1 and 5 are what changes. The key asks only that the image exists; that it is of the object's dataset is the
triggers' to say. So with the user triggers switched off by hand a `parent_id` that names another dataset's sample is
accepted, and an image with objects may move to another dataset, where the key refused both. (Rows read are in
test_object_finds_its_image_rows_spec.py, the upgrade in test_object_finds_its_image_migration_spec.py.)"""

import os
from typing import Any

import asyncpg
import pytest
from fastapi import HTTPException

from backend import follower_sync, main
from backend.routers import datasets, versions
from backend.tests import test_bulk_jobs, test_dataset_deletion
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_ingest_reads_its_own_rows_spec import run, write
from backend.tests.test_object_parent_column import column

registry_database = registry_helpers.registry_database
USER = registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)

HERE, THERE = 1, 2  # the two datasets
KEY = 'samples_parent_fkey'
IMAGE, OTHER_IMAGE, VIDEO, ELSEWHERE = 1_001, 1_002, 1_003, 1_004  # ELSEWHERE is an image of the other dataset
LINKED = 1_005  # an object of IMAGE
MISSING = 77_000_000  # an id no sample has
FIRST = 2_001  # the ids of the objects a test writes, in order

PARENTS = [
    (IMAGE, HERE, 'image', {}),
    (OTHER_IMAGE, HERE, 'image', {}),
    (VIDEO, HERE, 'video', {}),
    (ELSEWHERE, THERE, 'image', {}),
    (LINKED, HERE, 'object', {'parent_id': IMAGE}),
]
# What an object's metadata.parent_id holds, and the image it has then.
NAMED: dict[str, tuple[Any, int | None]] = {
    'an image': (IMAGE, IMAGE),
    'an image, as text': (str(IMAGE), IMAGE),
    'an image, with leading zeros': (f'00{IMAGE}', IMAGE),
    'a video': (VIDEO, VIDEO),
    'an image of another dataset': (ELSEWHERE, None),
    'an image of another dataset, as text': (str(ELSEWHERE), None),
    'an object': (LINKED, None),
    'itself': (FIRST + 7, None),
    'nothing there': (MISSING, None),
    'nothing an id can be': (9_999_999_999, None),
    'more digits than an id has': (99_999_999_999, None),
    'a text': ('abc', None),
    'a negative number': (-IMAGE, None),
    'null': (None, None),
}
IDS = {name: FIRST + n for n, name in enumerate(NAMED)}
IMAGE_OF = {name: image for name, (_, image) in NAMED.items()}


async def links(database, ids: dict[str, int] = IDS) -> dict[str, int | None]:
    return dict(zip(ids, await column(database, *ids.values())))


async def without_triggers(database, statement, *arguments):
    """A script's statement with the user triggers switched off, in a transaction of its own that puts them back."""
    async with database.pool.acquire() as connection, connection.transaction():
        await connection.execute('ALTER TABLE samples DISABLE TRIGGER USER')
        await connection.execute(statement, *arguments)
        await connection.execute('ALTER TABLE samples ENABLE TRIGGER USER')


async def rows_of(database, dataset_id) -> dict[int, dict]:
    """Every sample of the dataset, with the version of its row (its xmin), which any write changes."""
    rows = await database.fetch('SELECT xmin::text AS version, * FROM samples WHERE dataset_id = $1', dataset_id)
    return {row['id']: dict(row) for row in rows}


# --- rule 1: the key ---


def test_1_the_key_asks_for_the_image_by_its_id_alone_and_an_index_finds_an_images_objects(registry_database):
    """A new database: one key on parent_id, under its name, to the sample's id alone, and an index that begins with
    parent_id. A second key over the same column would ask by the dataset beside it again."""

    async def scenario(database):
        keys = await database.fetch(
            """SELECT conname::text AS name, pg_get_constraintdef(c.oid) AS said, convalidated AS checked
                 FROM pg_constraint c JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
                WHERE c.conrelid = 'samples'::regclass AND c.contype = 'f' AND a.attname = 'parent_id'""",
        )
        assert [tuple(key) for key in keys] == [
            (KEY, 'FOREIGN KEY (parent_id) REFERENCES samples(id) ON DELETE CASCADE', True),
        ]
        indexes = await database.fetch(
            """SELECT i.indexrelid::regclass::text AS name, pg_get_expr(i.indpred, i.indrelid) AS only
                 FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
                WHERE i.indrelid = 'samples'::regclass AND a.attname = 'parent_id' AND i.indisvalid""",
        )
        assert indexes, 'no index of samples begins with parent_id'
        partial = {index['only'] for index in indexes}
        whole = {None, '(parent_id IS NOT NULL)'}  # what the index may leave out: samples without an image
        assert partial & whole, f'no such index holds every object that has an image: {partial}'

    run(registry_database, scenario)


# --- rule 2: which image each writer gives an object ---


@pytest.mark.parametrize('writer', ['the insert', 'a changed metadata.parent_id', 'a parent_id written directly'])
def test_2_an_object_is_given_the_image_it_names_of_its_own_dataset_or_none(registry_database, writer):
    """The object's own trigger. Whatever it names, the write does not fail, and what is no image, or an image of
    another dataset, gives it none."""

    async def scenario(database):
        await write(database, *PARENTS)
        first = {name: {'parent_id': value} for name, (value, _) in NAMED.items()}
        if writer == 'a changed metadata.parent_id':
            first = dict.fromkeys(NAMED, {'parent_id': OTHER_IMAGE})
        await write(database, *((IDS[name], HERE, 'object', metadata) for name, metadata in first.items()))
        if writer == 'a changed metadata.parent_id':
            assert set((await links(database)).values()) == {OTHER_IMAGE}
            for name, (value, _) in NAMED.items():
                await database.execute(
                    'UPDATE samples SET metadata = $2::jsonb WHERE id = $1',
                    IDS[name],
                    {'parent_id': value},
                )
        elif writer == 'a parent_id written directly':
            for wrong in (OTHER_IMAGE, ELSEWHERE, MISSING, LINKED, None):
                directly = 'UPDATE samples SET parent_id = $2 WHERE id = ANY($1::int[])'
                await database.execute(directly, [*IDS.values()], wrong)
                assert await links(database) == IMAGE_OF, f'after parent_id = {wrong}'
        assert await links(database) == IMAGE_OF
        # The same names from the other dataset: only its own image is given.
        for name, (value, _) in NAMED.items():
            await database.execute(
                """INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
                   VALUES ($1, $2, 's3://there/' || $1::int, 'object', $3::jsonb)""",
                IDS[name] + 1_000,
                THERE,
                {'parent_id': value},
            )
        there = await links(database, {name: sample + 1_000 for name, sample in IDS.items()})
        assert {name for name, image in there.items() if image is not None} == {
            'an image of another dataset',
            'an image of another dataset, as text',
        }

    run(registry_database, scenario)


@pytest.mark.parametrize('only_unlinked', [True, False])
def test_2_link_objects_gives_the_images_that_are_there_and_writes_nothing_else(registry_database, only_unlinked):
    """Rows whose columns nothing derived (written with the triggers off, as a restore's can be): objects without an
    image, and one that has another image of the dataset than it names. Both forms link the first; only the form for
    every object puts the second right. They answer how many they linked, and write no other row."""
    stale = 3_001  # names IMAGE, and its column OTHER_IMAGE

    async def scenario(database):
        await write(database, *PARENTS)
        named = {IDS[name]: {'parent_id': value} for name, (value, _) in NAMED.items()}
        await write(database, *((key, HERE, 'object', metadata) for key, metadata in named.items()))
        await write(database, (stale, HERE, 'object', {'parent_id': IMAGE}))
        await write(database, (3_002, THERE, 'object', {'parent_id': ELSEWHERE}))  # the other dataset's: left as it is
        await without_triggers(database, 'UPDATE samples SET parent_id = NULL WHERE id <> $1', LINKED)
        await without_triggers(database, 'UPDATE samples SET parent_id = $2 WHERE id = $1', stale, OTHER_IMAGE)
        before = {**await rows_of(database, HERE), **await rows_of(database, THERE)}

        answer = await database.fetchval('SELECT link_objects($1, $2)', HERE, only_unlinked)
        after = {**await rows_of(database, HERE), **await rows_of(database, THERE)}
        assert await links(database) == IMAGE_OF
        due = {IDS[name] for name, image in IMAGE_OF.items() if image is not None}
        if only_unlinked:
            assert after[stale]['parent_id'] == OTHER_IMAGE
        else:
            assert after[stale]['parent_id'] == IMAGE
            due.add(stale)
        written = {sample for sample in before if after[sample]['version'] != before[sample]['version']}
        assert (answer, written) == (len(due), due)
        assert await database.fetchval('SELECT link_objects($1, $2)', HERE, only_unlinked) == 0
        assert await database.fetchval('SELECT link_objects($1, TRUE)', THERE) == 1
        assert await column(database, 3_002) == [ELSEWHERE]

    run(registry_database, scenario)


def test_2_the_repair_gives_an_object_its_image_by_the_same_rule(registry_database):
    """`parent_id` is a number field, and texts are stored in it (an older release's writes): the repair converts them,
    and each object it writes is given its image, or none, as by any write. Another dataset's row is not touched."""
    named = {FIRST: (IMAGE, IMAGE), FIRST + 1: (ELSEWHERE, None), FIRST + 2: (LINKED, None), FIRST + 3: (MISSING, None)}
    there = 3_001

    async def scenario(database):
        await write(database, *PARENTS)
        await write(database, *((key, HERE, 'object', {}) for key in named), (there, THERE, 'object', {}))
        for key, name in [*((key, name) for key, (name, _) in named.items()), (there, ELSEWHERE)]:
            texts = "UPDATE samples SET metadata = jsonb_build_object('parent_id', $2::text) WHERE id = $1"
            await without_triggers(database, texts, key, str(name))
        await database.execute(
            """INSERT INTO dataset_fields (dataset_id, field_name, field_type)
               VALUES (1, 'parent_id', 'number'), (2, 'parent_id', 'number')""",
        )
        before = await rows_of(database, THERE)
        report = await database.fetchval('SELECT repair_stored_values($1, TRUE, FALSE)', HERE)
        assert (report['rows'], report['left']) == (len(named), []), report
        rows = await rows_of(database, HERE)
        assert {key: (rows[key]['metadata'], rows[key]['parent_id']) for key in named} == {
            key: ({'parent_id': name}, image) for key, (name, image) in named.items()
        }
        assert await rows_of(database, THERE) == before

    run(registry_database, scenario)


# --- rule 2b: ids of another dataset ---

OWN = {IMAGE: None, 1_101: IMAGE, 1_102: IMAGE, OTHER_IMAGE: None, 1_103: OTHER_IMAGE}  # {id: its image}
THEIRS = {ELSEWHERE: None, 1_201: ELSEWHERE, 1_202: ELSEWHERE, 1_203: None}


async def two_datasets(database):
    """Two datasets of images with objects; one object of the other dataset names an image of this one, in vain."""
    for dataset_id, samples in ((HERE, OWN), (THERE, THEIRS)):
        await write(
            database,
            *(
                (key, dataset_id, 'object' if image else 'image', {'parent_id': image} if image else {})
                for key, image in samples.items()
            ),
        )
    await write(database, (1_204, THERE, 'object', {'parent_id': IMAGE}))
    assert await column(database, *OWN) == [*OWN.values()]
    assert await column(database, *THEIRS, 1_204) == [*THEIRS.values(), None]


@pytest.mark.parametrize('request_', ['delete, a list of ids', 'delete, a filter of ids', 'tag, a filter of ids'])
@pytest.mark.parametrize('named', ['only ids of the other dataset', 'ids of both datasets'])
def test_2b_a_bulk_job_by_ids_never_touches_another_dataset(registry_database, request_, named):
    """The request names an image of the other dataset, objects of it, and the object there that names an image of this
    dataset. No row there is changed or deleted, or counted: what the job says it did is this dataset's."""
    operation, how = request_.split(', ')

    async def scenario(database):
        await two_datasets(database)
        before, own = await rows_of(database, THERE), await rows_of(database, HERE)
        ids = [ELSEWHERE, 1_201, 1_204]
        if named == 'ids of both datasets':
            ids += [IMAGE, 1_103]
        by_filter = {'filters': {'field': 'id', 'operator': 'in', 'value': ids}}
        target: dict[str, Any] = {'sample_ids': ids} if how == 'a list of ids' else by_filter
        if operation == 'delete':
            answer = await datasets.bulk_delete_samples(HERE, datasets.BulkTargetRequest(**target), USER)
        else:
            tag = datasets.BulkTagRequest(add_tags=['checked'], background=True, **target)
            answer = await datasets.bulk_tag_samples(HERE, tag, USER)
        test_bulk_jobs.submitted(answer)
        result = (await test_bulk_jobs.finish(database))['result']
        assert await rows_of(database, THERE) == before
        after = await rows_of(database, HERE)
        mine = named == 'ids of both datasets'
        if operation == 'delete':
            assert (result['deleted_count'], result['objects_deleted']) == ((2, 2) if mine else (0, 0))
            assert set(own) - set(after) == ({IMAGE, 1_101, 1_102, 1_103} if mine else set())
        else:
            assert result['updated_count'] == (2 if mine else 0)
            tagged = {key for key, row in after.items() if row['tags'] == ['checked']}
            assert tagged == ({IMAGE, 1_103} if mine else set())

    run(registry_database, scenario)


def test_2b_the_other_statements_that_have_ids_never_touch_another_dataset(registry_database):
    """The single delete, a tag request that lists ids (refused whole when one is not of its dataset), an image that
    stops being one and becomes one again, and a mirror's images let go."""

    async def scenario(database):
        await two_datasets(database)
        before = await rows_of(database, THERE)
        with pytest.raises(HTTPException) as refused:
            await datasets.delete_sample(HERE, ELSEWHERE, USER)
        assert refused.value.status_code == 404
        for background in (False, True):
            tag = datasets.BulkTagRequest(sample_ids=[IMAGE, 1_201], add_tags=['checked'], background=background)
            with pytest.raises(HTTPException) as refused:
                await datasets.bulk_tag_samples(HERE, tag, USER)
            assert refused.value.status_code == 400
        assert await database.fetchval("SELECT count(*) FROM samples WHERE tags <> '{}'") == 0
        for kind, images in (('object', [None, None]), ('image', [IMAGE, IMAGE])):
            await database.execute('UPDATE samples SET media_type = $2 WHERE id = $1', IMAGE, kind)
            assert await column(database, 1_101, 1_102) == images
        async with database.pool.acquire() as connection, connection.transaction():
            await follower_sync.detach_children(connection, HERE, [IMAGE, ELSEWHERE])
        assert await column(database, 1_101, 1_102, 1_103) == [None, None, OTHER_IMAGE]
        assert await rows_of(database, THERE) == before

    run(registry_database, scenario)


# --- rule 4: what stays ---


@pytest.mark.parametrize(
    'deleter',
    ['a plain DELETE', 'the single delete', 'a bulk delete', 'an exact revert', 'the deletion of the dataset'],
)
def test_4_deleting_an_image_deletes_its_objects_whatever_deletes_it(registry_database, deleter):
    """And no other image's objects, of its dataset or of another."""

    async def scenario(database):
        await write(database, (OTHER_IMAGE, HERE, 'image', {}), (1_103, HERE, 'object', {'parent_id': OTHER_IMAGE}))
        await write(database, (ELSEWHERE, THERE, 'image', {}), (1_201, THERE, 'object', {'parent_id': ELSEWHERE}))
        kept = {OTHER_IMAGE: None, 1_103: OTHER_IMAGE, ELSEWHERE: None, 1_201: ELSEWHERE}
        version = await versions.create_version(HERE, versions.CreateVersionRequest(name='before'))
        await write(
            database,
            (IMAGE, HERE, 'image', {}),
            (1_101, HERE, 'object', {'parent_id': IMAGE}),
            (1_102, HERE, 'object', {'parent_id': f'0{IMAGE}'}),
        )
        assert await column(database, 1_101, 1_102) == [IMAGE, IMAGE]
        if deleter == 'a plain DELETE':
            await database.execute('DELETE FROM samples WHERE id = $1', IMAGE)
        elif deleter == 'the single delete':
            assert (await datasets.delete_sample(HERE, IMAGE, USER))['objects_deleted'] == 2
        elif deleter == 'a bulk delete':
            request = datasets.BulkTargetRequest(sample_ids=[IMAGE])
            test_bulk_jobs.submitted(await datasets.bulk_delete_samples(HERE, request, USER))
            result = (await test_bulk_jobs.finish(database))['result']
            assert (result['deleted_count'], result['objects_deleted']) == (1, 2)
        elif deleter == 'an exact revert':
            restored = await versions._restore_version(HERE, version['id'], False, USER, True)
            assert (restored['samples_removed'], restored['samples_restored']) == (3, 0)
        else:
            await datasets.delete_dataset(HERE, USER)
            await test_dataset_deletion.finish(database)
            kept = {ELSEWHERE: None, 1_201: ELSEWHERE}
        assert dict(await database.fetch('SELECT id, parent_id FROM samples')) == kept

    run(registry_database, scenario)


def test_4_an_object_is_linked_when_its_image_comes_and_again_when_either_changes(registry_database):
    """An object written before its image; its `metadata.parent_id` changed, taken away and given back; its image that
    stops being one and is one again."""
    first, second, elsewhere = 2_001, 2_002, 2_003  # two objects here and one there, all naming IMAGE

    async def scenario(database):
        await write(
            database,
            (first, HERE, 'object', {'parent_id': IMAGE}),
            (second, HERE, 'object', {'parent_id': f'00{IMAGE}'}),
            (elsewhere, THERE, 'object', {'parent_id': IMAGE}),
        )
        assert await column(database, first, second, elsewhere) == [None, None, None]
        await write(database, (IMAGE, HERE, 'image', {}))
        assert await column(database, first, second, elsewhere) == [IMAGE, IMAGE, None]
        await write(database, (OTHER_IMAGE, HERE, 'image', {}), (ELSEWHERE, THERE, 'image', {}))

        async def renamed(**request):
            await datasets.update_sample(HERE, first, datasets.SampleUpdate(**request), user=USER)
            return (await column(database, first))[0]

        assert await renamed(metadata={'parent_id': OTHER_IMAGE}) == OTHER_IMAGE
        assert await renamed(metadata={'parent_id': ELSEWHERE}) is None
        assert await renamed(metadata={'parent_id': IMAGE}) == IMAGE
        assert await renamed(remove_metadata_keys=['parent_id']) is None
        assert await renamed(metadata={'parent_id': IMAGE}) == IMAGE

        for kind, image in (('object', None), ('video', IMAGE), ('object', None), ('image', IMAGE)):
            await database.execute('UPDATE samples SET media_type = $2 WHERE id = $1', IMAGE, kind)
            assert await column(database, first, second, elsewhere) == [image, image, None], kind

    run(registry_database, scenario)


def test_4_a_violation_of_the_key_is_answered_with_a_409_to_retry(registry_database):
    """The app knows the key by its name: an object whose image was deleted while it was written is refused with a 409
    that says to retry. (The two sessions that come to it: test_object_parent_deletes.py.)"""

    async def scenario(database):
        await write(database, *PARENTS)
        with pytest.raises(asyncpg.ForeignKeyViolationError) as refused:
            await without_triggers(database, 'UPDATE samples SET parent_id = $2 WHERE id = $1', LINKED, MISSING)
        assert refused.value.constraint_name == KEY
        answer = await main.foreign_key_error(None, refused.value)  # type: ignore[arg-type]
        assert (answer.status_code, answer.headers['Retry-After']) == (409, '1')

    run(registry_database, scenario)


# --- rule 5: what changes ---


def test_5_with_the_triggers_off_the_key_asks_only_that_the_image_exists(registry_database):
    """A `parent_id` that names another dataset's sample is accepted; one that names no sample at all is refused, as
    before. The object of the first is deleted with that image: whoever works with the triggers off answers for it."""

    async def scenario(database):
        await write(database, *PARENTS)
        point = 'UPDATE samples SET parent_id = $2 WHERE id = $1'
        with pytest.raises(asyncpg.ForeignKeyViolationError) as refused:
            await without_triggers(database, point, LINKED, MISSING)
        assert refused.value.constraint_name == KEY
        assert await column(database, LINKED) == [IMAGE]
        try:
            await without_triggers(database, point, LINKED, ELSEWHERE)
        except asyncpg.ForeignKeyViolationError as error:
            pytest.fail(f'the key refused an image that exists, for its dataset: {error} ({error.detail})')
        assert await column(database, LINKED) == [ELSEWHERE]
        await database.execute('DELETE FROM samples WHERE id = $1', ELSEWHERE)
        assert set(dict(await database.fetch('SELECT id, 1 FROM samples'))) == {IMAGE, OTHER_IMAGE, VIDEO}

    run(registry_database, scenario)


def test_5_an_image_with_objects_moves_to_another_dataset_and_leaves_them_without_an_image(registry_database):
    """Its objects stay where they are, as they are, and lose it; an object of its new dataset that names it gains it.
    Moved back, it is theirs again."""
    first, second, waiting = 2_001, 2_002, 2_003

    async def scenario(database):
        await write(database, (IMAGE, HERE, 'image', {}))
        await write(
            database,
            (first, HERE, 'object', {'parent_id': IMAGE}),
            (second, HERE, 'object', {'parent_id': IMAGE, 'label': 'weed'}),
            (waiting, THERE, 'object', {'parent_id': IMAGE}),
        )
        before = {key: row['metadata'] for key, row in (await rows_of(database, HERE)).items() if key != IMAGE}
        move = 'UPDATE samples SET dataset_id = $2 WHERE id = $1'
        try:
            await database.execute(move, IMAGE, THERE)
        except asyncpg.ForeignKeyViolationError as error:
            pytest.fail(f'the key kept an image with objects in its dataset: {error} ({error.detail})')
        assert {key: row['metadata'] for key, row in (await rows_of(database, HERE)).items()} == before
        assert await column(database, first, second, waiting) == [None, None, IMAGE]
        await database.execute(move, IMAGE, HERE)
        assert await column(database, first, second, waiting) == [IMAGE, IMAGE, None]

    run(registry_database, scenario)
