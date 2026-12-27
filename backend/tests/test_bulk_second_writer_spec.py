"""Another writer changes samples between a bulk job's deciding and their unit (contract g47, rule 3).

Written from the contract and from what the release before does, not from the change. A job by a filter that reads
other rows than the sample's own (test_bulk_decided_once_spec.py says which) finds its samples first. In its unit a
listed sample is changed only if the conditions on its OWN row still hold: the filter is asked again with each test of
other rows taken as met (under a NOT, as not met). So an edit of a listed sample's own row that makes it no longer match
spares it, and a sample listed for another row's sake is changed although that row has changed.

The jobs work in units of one sample. Each writer below comes when the job has changed its first sample: by then it has
decided, and the samples the writer touches are still to come. The release before judges the whole filter in the
sample's unit, so it spares more, and takes more; what it does is written beside each case (`before`).
"""

import asyncio
import os
from typing import Any, Awaitable, Callable, NamedTuple

import pytest

from backend import bulk_jobs, unlinked_objects
from backend.tests import test_bulk_decided_once_spec, test_bulk_jobs
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_bulk_decided_once_spec import (
    NOBODY,
    VECTORS,
    Due,
    Row,
    an_image,
    an_object,
    assign,
    contents,
    delete,
    delete_unlinked,
    delete_vectors,
    due,
    has_object,
    images_or_objects_of,
    one_unit,
    parent_matches,
    plant,
    tag,
    to_the_end,
)
from backend.tests.test_bulk_delete_by_rows_spec import CORN, IMAGES, WEED, both

registry_database = registry_helpers.registry_database
spec = test_bulk_decided_once_spec.spec
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)

# Images 1, 2, 3 and 5 of corn with a weed each, 4 of soy with one, 6 and 7 of corn with a plant only.
CROPS = {1: 'corn', 2: 'corn', 3: 'corn', 4: 'soy', 5: 'corn', 6: 'corn', 7: 'corn'}
PARTS = {
    101: (1, 'weed'),
    102: (2, 'weed'),
    103: (2, 'plant'),
    104: (3, 'weed'),
    105: (3, 'plant'),
    106: (4, 'weed'),
    107: (5, 'weed'),
    108: (6, 'plant'),
    109: (7, 'plant'),
}
NEW = 201  # an object the writer adds: its id is above the job's barrier


def rows() -> list[Row]:
    images = [an_image(key, crop=crop) for key, crop in CROPS.items()]
    return images + [an_object(key, image, label=label) for key, (image, label) in PARTS.items()]


# --- The filters ---

# "Images of corn, or weeds whose image is of corn": each side has a condition on the sample's own row.
CORN_OR_ITS_WEEDS = both(both(IMAGES, CORN), both(WEED, parent_matches(CORN)), logic='OR')
# "Images of corn, or objects whose image is of corn": the second side has none, so nothing is left to ask.
CORN_OR_ITS_OBJECTS = images_or_objects_of(CORN)
CORN_WITHOUT_A_WEED = both(IMAGES, CORN, both(has_object(WEED), logic='NOT'))
# The page's own form for the images' grid of "corn, with a weed": the image itself, or one of its objects. An OR whose
# second side only looks at other rows.
CORN_AND_WEED = both(CORN, WEED)
PAGE_PAIR = both(
    IMAGES,
    both(
        {'field': '_cgself', 'operator': 'cg_self', 'value': CORN_AND_WEED},
        {'field': '_crossgrain', 'operator': 'has_matching_object', 'value': CORN_AND_WEED},
        logic='OR',
    ),
)


# --- The writers ---


async def recrop(database, image: int, crop: str) -> None:
    await database.execute(
        "UPDATE samples SET metadata = metadata || jsonb_build_object('crop', $2::text) WHERE id = $1",
        image,
        crop,
    )


async def add_object(database, image: int, label: str) -> None:
    await database.execute(
        "INSERT INTO samples (id, dataset_id, filepath, media_type, metadata) VALUES ($1, 1, 's3://g47/new', $2, $3)",
        NEW,
        'object',
        {'parent_id': image, 'label': label},
    )
    assert await database.fetchval('SELECT parent_id FROM samples WHERE id = $1', NEW) == image


async def make_a_plant(database, key: int) -> None:
    await database.execute("UPDATE samples SET metadata = metadata || '{\"label\": \"plant\"}' WHERE id = $1", key)


async def move(database, key: int, image: int) -> None:
    await database.execute(
        "UPDATE samples SET metadata = metadata || jsonb_build_object('parent_id', $2::int) WHERE id = $1",
        key,
        image,
    )
    assert await database.fetchval('SELECT parent_id FROM samples WHERE id = $1', key) == image


async def remove(database, key: int) -> None:
    await database.execute('DELETE FROM samples WHERE id = $1', key)


class Case(NamedTuple):
    node: dict[str, Any]
    listed: set[int]  # what the filter finds when the job decides
    write: Callable[[Any], Awaitable[None]]
    spared: set[int]  # the listed the job leaves alone, for their own row's sake
    gone: set[int]  # what the writer deleted itself
    before: str  # what the release before does otherwise


WEEDS_AND_CORN = {1, 2, 3, 5, 6, 7, 101, 102, 104, 107}
CASES: dict[str, Case] = {
    'an image edited: it and its weed no longer match': Case(
        CORN_OR_ITS_WEEDS,
        WEEDS_AND_CORN,
        lambda database: recrop(database, 2, 'soy'),
        {2},
        set(),
        'leaves weed 102 alone too',
    ),
    'an image edited: it and its weed match now': Case(
        CORN_OR_ITS_WEEDS,
        WEEDS_AND_CORN,
        lambda database: recrop(database, 4, 'corn'),
        set(),
        set(),
        'takes image 4 and weed 106 too',
    ),
    'an object edited: it no longer matches': Case(
        CORN_OR_ITS_WEEDS,
        WEEDS_AND_CORN,
        lambda database: make_a_plant(database, 102),
        {102},
        set(),
        'the same',
    ),
    'an object moved to an image that does not match': Case(
        CORN_OR_ITS_WEEDS,
        WEEDS_AND_CORN,
        lambda database: move(database, 104, 4),
        set(),
        set(),
        'leaves weed 104 alone',
    ),
    'an image deleted, with its objects': Case(
        CORN_OR_ITS_WEEDS,
        WEEDS_AND_CORN,
        lambda database: remove(database, 3),
        set(),
        {3, 104, 105},
        'the same',
    ),
    'an object deleted': Case(
        CORN_OR_ITS_WEEDS,
        WEEDS_AND_CORN,
        lambda database: remove(database, 104),
        set(),
        {104},
        'the same',
    ),
    'a weed added to an image that matches': Case(
        CORN_OR_ITS_WEEDS,
        WEEDS_AND_CORN,
        lambda database: add_object(database, 2, 'weed'),
        set(),
        set(),
        'the same: a delete takes it with its image, no other operation changes it',
    ),
    'one side of the OR only looks at the image, and an image is edited': Case(
        CORN_OR_ITS_OBJECTS,
        {1, 2, 3, 5, 6, 7, 101, 102, 103, 104, 105, 107, 108, 109},
        lambda database: recrop(database, 2, 'soy'),
        set(),
        set(),
        'leaves image 2 and objects 102 and 103 alone',
    ),
    "the page's own pair, and an image is edited": Case(
        PAGE_PAIR,
        {1, 2, 3, 5},
        lambda database: recrop(database, 2, 'soy'),
        set(),
        set(),
        'leaves image 2 alone',
    ),
    'an image listed for having no weed gets one': Case(
        CORN_WITHOUT_A_WEED,
        {6, 7},
        lambda database: add_object(database, 7, 'weed'),
        set(),
        set(),
        'leaves image 7 alone',
    ),
}


# --- The four operations, and what each did ---

MARKED = "SELECT id FROM samples WHERE dataset_id = 1 AND ('done' = ANY(tags) OR metadata ? 'done')"
WITHOUT_VECTOR = 'SELECT id FROM samples s WHERE NOT EXISTS (SELECT 1 FROM embeddings e WHERE e.sample_id = s.id)'
ASK: dict[str, Callable[..., Awaitable[Any]]] = {
    'tag': lambda **target: tag(add=['done'], **target),
    'set': lambda **target: assign({'done': True}, **target),
    'delete': lambda **target: delete(**target),
    'vectors': lambda **target: delete_vectors(VECTORS, **target),
}


async def touched(database, operation: str) -> set[int]:
    """The planted rows this operation has changed, by its own mark: the writer's edits carry none."""
    if operation == 'delete':
        return (set(CROPS) | set(PARTS)) - set(await contents(database))
    found = await database.fetch(WITHOUT_VECTOR if operation == 'vectors' else MARKED)
    return {row['id'] for row in found if row['id'] != NEW}


async def until_the_first_change(database, operation: str) -> dict[str, Any]:
    """The job run until it has changed one sample, and has decided."""
    job = await test_bulk_jobs.claim(database)
    for _ in range(50):
        if await touched(database, operation):
            return job
        job = await one_unit(database, job)
        assert job['state'] == 'running', job
    pytest.fail('The job changed nothing in 50 units')


async def run_case(database, operation: str, case: Case, listed_by_id: bool) -> None:
    await plant(database, rows(), vectors=VECTORS)
    expected = await due(database, operation, case.node, case.listed)
    ids = {'sample_ids': sorted(expected.before)} if listed_by_id else {}
    await ASK[operation](filters=case.node, **ids)
    job = await until_the_first_change(database, operation)
    first = min(case.listed)
    assert await touched(database, operation) <= {first, *(key for key, (image, _) in PARTS.items() if image == first)}
    await case.write(database)
    now = await contents(database)
    job = await to_the_end(database, job)

    changed = case.listed - case.spared - case.gone
    with_images: set[int] = set()
    if operation == 'delete':  # an image's objects go with it, by the image they have now
        of_first = {key for key, (image, _) in PARTS.items() if image == first}
        with_images = ({key for key, row in now.items() if row.image in changed} | of_first) - changed
    did = await touched(database, operation) - (case.gone if operation == 'delete' else set())
    due_now = (changed | with_images) - {NEW}
    assert did == due_now, (
        f'left out {sorted(due_now - did)}, changed besides {sorted(did - due_now)} (the release before: {case.before})'
    )
    counts = Due(operation, {}, changed).counts
    if operation == 'delete':
        counts['objects_deleted'] = len(with_images)
        assert (NEW in await contents(database)) is (NEW in now and now[NEW].image not in changed)
    assert counts.items() <= job['result'].items(), (counts, job['result'])


@pytest.mark.parametrize('operation', list(ASK))
@pytest.mark.parametrize('case', list(CASES))
def test_3_a_listed_sample_is_spared_for_its_own_row_s_sake_only(spec, case, operation):
    """The case's title says what the other writer does between the deciding and the sample's unit."""
    spec(lambda database: run_case(database, operation, CASES[case], False), 1)


@pytest.mark.parametrize('operation', ['tag', 'delete'])
@pytest.mark.parametrize('case', list(CASES))
def test_3_the_same_with_a_list_of_ids(spec, case, operation):
    """The same filters sent together with the ids of every sample."""
    spec(lambda database: run_case(database, operation, CASES[case], True), 1)


def test_3_an_unlinked_object_whose_image_arrives_stays(spec):
    """Four objects whose image is gone; the image one of them names comes when the first is deleted. The object is
    linked to it, and its own row says so: it stays, as docs/OBJECT_PATCH_VIEW.md promises. (The same before.)"""
    arrives = NOBODY + 1

    async def scenario(database):
        names = {1: NOBODY, 2: NOBODY, 3: arrives, 4: NOBODY}
        await plant(database, [an_object(key, None, parent_id=named) for key, named in names.items()])
        await due(database, 'delete', both(unlinked_objects.filter_leaf(['image_gone'])), {1, 2, 3, 4})
        await delete_unlinked(['image_gone'])
        job = await test_bulk_jobs.claim(database)
        while len(await contents(database)) == 4:
            job = await one_unit(database, job)
        assert set(await contents(database)) == {2, 3, 4}
        await database.execute(
            "INSERT INTO samples (id, dataset_id, filepath, media_type) VALUES ($1, 1, 's3://g47/late', 'image')",
            arrives,
        )
        assert await database.fetchval('SELECT parent_id FROM samples WHERE id = 3') == arrives
        job = await to_the_end(database, job)
        assert set(await contents(database)) == {3, arrives}
        assert job['result'] == {'deleted_count': 3, 'objects_deleted': 0}

    spec(scenario, 1)


def test_3_an_edit_in_flight_when_the_unit_locks_its_sample_spares_it_too(spec):
    """The writer has edited image 2 and has not committed when the image's unit comes to lock it: the unit waits for
    the row and asks again what the image is now. (The same before.)"""

    async def scenario(database):
        await plant(database, rows())
        await ASK['tag'](filters=CORN_OR_ITS_WEEDS)
        job = await until_the_first_change(database, 'tag')
        assert await touched(database, 'tag') == {1}
        unit = await bulk_jobs.handler(database.pool)(job)
        async with database.pool.acquire() as writer, database.pool.acquire() as publisher:
            edit = writer.transaction()
            await edit.start()
            work = None
            try:
                await recrop(writer, 2, 'soy')
                async with publisher.transaction():
                    waiting = publisher.get_server_pid()
                    work = asyncio.create_task(unit.publish(publisher))
                    while not await database.fetchval(
                        "SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = $1",
                        waiting,
                    ):
                        assert not work.done(), 'the unit did not wait for the row it changes'
                        await asyncio.sleep(0.01)
                    await edit.commit()
                    edit = None
                    await work
            finally:
                if edit is not None:
                    await edit.rollback()
                if work is not None and not work.done():
                    work.cancel()
                    await asyncio.gather(work, return_exceptions=True)
        assert await touched(database, 'tag') == {1}

    spec(scenario, 1)
