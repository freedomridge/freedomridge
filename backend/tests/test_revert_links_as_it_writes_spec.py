"""After a revert every object has the image it had at the version, with no relink of the whole dataset at its end.
Written from the piece's contract (its rule 5, and limit 2 of its section 3) and from what the release before does, not
from the change.

The table's triggers link an object and its image as either is written, and a revert writes both. The release before
went over every object of the dataset once more (`link_object_parents`), as a safety net. So each case here is told
twice: with the triggers, after a revert during which that function may do nothing at all, the links are right; and with
the one trigger that makes them switched off for the revert, they are wrong. The second is what shows that the case
tests a link the revert makes, and that nothing goes over the dataset behind it.

What the relink did beside that was to put right, on objects the revert does not touch, a column that was wrong before
it. It no longer happens in passing, and is shown last, with what the finder of objects without an image does for it."""

import asyncio
import contextlib
import json
import os
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, NamedTuple

import pytest

from backend.database import Database
from backend.routers import datasets, versions
from backend.tests.test_field_registry_postgres import USER
from backend.tests.test_revert_reads_by_rows_spec import LIMIT, SCHEMA, app_on, new_database

pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)

EXACT: dict[str, bool] = {'exact_membership': True}
KEEPING: dict[str, bool] = {}
BRINGING: dict[str, bool] = {'restore_deleted': True}

IMAGE, OTHER = 100, 101
BEFORE, BEFORE_TOO = 50, 51  # objects whose ids come before every image's
OBJECT, OBJECT_TOO = 201, 202
LATER = 300  # an image added since

# The triggers that link: as an object is written, as its metadata or kind changes, as an image is written, and as a
# sample starts or stops being an image.
OBJECT_WRITTEN, OBJECT_CHANGED = 'trg_samples_parent_insert', 'trg_samples_parent_update'
IMAGE_WRITTEN, KIND_CHANGED = 'trg_samples_children_insert', 'trg_samples_children_update'
LINKING = (OBJECT_WRITTEN, OBJECT_CHANGED, IMAGE_WRITTEN, KIND_CHANGED)

WRITE = """
    INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
    VALUES ($1::int, 1, 's3://linked/' || $1::int || '.jpg', $2, $3)"""
LINKS = "SELECT id, parent_id FROM samples WHERE dataset_id = 1 AND (media_type = 'object' OR parent_id IS NOT NULL)"
# The function the release before ends a revert with, doing nothing, or refusing to be called.
NO_RELINK = """
    CREATE OR REPLACE FUNCTION link_object_parents(target_dataset INTEGER) RETURNS BIGINT LANGUAGE plpgsql AS $$
    BEGIN {} END $$"""


async def images(database: Database, *ids: int) -> None:
    for number in ids:
        await database.execute(WRITE, number, 'image', {'n': number})


async def objects(database: Database, named: dict[int, Any]) -> None:
    """Objects, each naming its image as given."""
    for number, image in named.items():
        await database.execute(WRITE, number, 'object', {'parent_id': image} if image is not None else {})


async def delete(database: Database, *ids: int) -> None:
    await database.execute('DELETE FROM samples WHERE id = ANY($1::int[])', list(ids))


async def become(database: Database, number: int, kind: str) -> None:
    await database.execute('UPDATE samples SET media_type = $2 WHERE id = $1', number, kind)


async def name(database: Database, number: int, image: int | None) -> None:
    metadata = {'parent_id': image} if image is not None else {}
    await database.execute('UPDATE samples SET metadata = $2 WHERE id = $1', number, metadata)


async def links(database: Database) -> dict[int, int | None]:
    return {row['id']: row['parent_id'] for row in await database.fetch(LINKS)}


async def saved(called: str) -> int:
    return (await versions.create_version(1, versions.CreateVersionRequest(name=called)))['id']


async def revert(version_id: int, choices: dict[str, bool]) -> tuple[int, int]:
    """How many samples it removed and brought back."""
    answer = await versions.revert_to_version(1, version_id, user=USER, **choices)
    return answer['samples_removed'], answer['samples_restored']


@contextlib.asynccontextmanager
async def world() -> AsyncIterator[Database]:
    with pytest.MonkeyPatch.context() as patched:
        async with asyncio.timeout(LIMIT), new_database() as called, app_on(called, patched) as database:
            await database.execute(SCHEMA.read_text())
            await database.execute(
                "INSERT INTO datasets (id, name, is_global, everyone_level) VALUES (1, 'linked', TRUE, 3)",
            )
            yield database


# --- The cases ---

# The reverts of a case: of each, how many samples it removed and brought back.
Reverting = Callable[[], Awaitable[list[tuple[int, int]]]]


class Case(NamedTuple):
    lay: Callable[[Database], Awaitable[Reverting]]
    linked_by: tuple[str, ...]  # without which the links are wrong
    links: dict[int, int | None]
    counts: list[tuple[int, int]]


def once(version_id: int, choices: dict[str, bool]) -> Reverting:
    async def reverting() -> list[tuple[int, int]]:
        return [await revert(version_id, choices)]

    return reverting


async def named_with_zeros(database: Database) -> Reverting:
    await images(database, IMAGE)
    await objects(database, {OBJECT: f'00{IMAGE}', OBJECT_TOO: str(IMAGE)})
    ours = await saved('ours')
    await delete(database, IMAGE)
    return once(ours, BRINGING)


async def written_before_their_image(database: Database) -> Reverting:
    await objects(database, {BEFORE: IMAGE, BEFORE_TOO: f'0{IMAGE}'})
    await images(database, IMAGE)
    ours = await saved('ours')
    await delete(database, IMAGE)
    return once(ours, EXACT)


async def two_reverts_in_a_row(database: Database) -> Reverting:
    """To a version without them, and to the one with them again."""
    without = await saved('without')
    await images(database, IMAGE)
    await objects(database, {BEFORE: OTHER, OBJECT: IMAGE})
    await images(database, OTHER)
    ours = await saved('ours')

    async def reverting() -> list[tuple[int, int]]:
        return [await revert(without, EXACT), await revert(ours, EXACT)]

    return reverting


async def an_object_added_since(database: Database) -> Reverting:
    """It names the image that was deleted before it came, and is kept."""
    await images(database, IMAGE)
    ours = await saved('ours')
    await delete(database, IMAGE)
    await objects(database, {OBJECT: IMAGE})
    return once(ours, BRINGING)


async def before_the_link_was_made(database: Database) -> Reverting:
    await images(database, IMAGE)
    await objects(database, {OBJECT: None, OBJECT_TOO: IMAGE})
    ours = await saved('ours')
    await name(database, OBJECT, IMAGE)
    return once(ours, KEEPING)


async def before_the_image_came(database: Database) -> Reverting:
    """The version has the object, waiting, and not the image it names: the exact revert removes the image, and the
    object stays. (Without the trigger the object goes with the image, and comes back anew.)"""
    await images(database, IMAGE)
    await objects(database, {OBJECT: LATER, OBJECT_TOO: IMAGE})
    ours = await saved('ours')
    await images(database, LATER)
    return once(ours, EXACT)


async def given_another_image(database: Database) -> Reverting:
    await images(database, IMAGE, OTHER)
    await objects(database, {OBJECT: IMAGE, OBJECT_TOO: OTHER})
    ours = await saved('ours')
    await name(database, OBJECT, OTHER)
    return once(ours, KEEPING)


async def an_image_that_is_an_object_since(database: Database) -> Reverting:
    await images(database, IMAGE, OTHER)
    await objects(database, {OBJECT: IMAGE, OBJECT_TOO: f'00{IMAGE}', BEFORE: OTHER})
    ours = await saved('ours')
    await become(database, IMAGE, 'object')
    return once(ours, KEEPING)


async def an_object_that_is_an_image_since(database: Database) -> Reverting:
    await images(database, OTHER)
    await objects(database, {IMAGE: OTHER, OBJECT: IMAGE})
    ours = await saved('ours')
    await become(database, IMAGE, 'image')
    return once(ours, EXACT)


async def changed_and_brought_back_at_once(database: Database) -> Reverting:
    """One image is an object since, another deleted with its object, and an object was given the first one's place."""
    await images(database, IMAGE, OTHER, LATER)
    await objects(database, {OBJECT: IMAGE, OBJECT_TOO: OTHER, BEFORE: LATER})
    ours = await saved('ours')
    await delete(database, OTHER)
    await become(database, IMAGE, 'object')
    await name(database, BEFORE, None)
    return once(ours, EXACT)


CASES = {
    'named with zeros': Case(
        named_with_zeros,
        (OBJECT_WRITTEN, IMAGE_WRITTEN),
        {OBJECT: IMAGE, OBJECT_TOO: IMAGE},
        [(0, 3)],
    ),
    'written before their image': Case(
        written_before_their_image,
        (OBJECT_WRITTEN, IMAGE_WRITTEN),
        {BEFORE: IMAGE, BEFORE_TOO: IMAGE},
        [(0, 3)],
    ),
    'two reverts in a row': Case(
        two_reverts_in_a_row,
        (OBJECT_WRITTEN, IMAGE_WRITTEN),
        {BEFORE: OTHER, OBJECT: IMAGE},
        [(4, 0), (0, 4)],
    ),
    'an object added since': Case(an_object_added_since, (IMAGE_WRITTEN,), {OBJECT: IMAGE}, [(0, 1)]),
    'before the link was made': Case(
        before_the_link_was_made,
        (OBJECT_CHANGED,),
        {OBJECT: None, OBJECT_TOO: IMAGE},
        [(0, 0)],
    ),
    'before the image came': Case(
        before_the_image_came,
        (OBJECT_CHANGED,),
        {OBJECT: None, OBJECT_TOO: IMAGE},
        [(1, 0)],
    ),
    'given another image since': Case(
        given_another_image,
        (OBJECT_CHANGED,),
        {OBJECT: IMAGE, OBJECT_TOO: OTHER},
        [(0, 0)],
    ),
    'an image that is an object since': Case(
        an_image_that_is_an_object_since,
        (KIND_CHANGED,),
        {OBJECT: IMAGE, OBJECT_TOO: IMAGE, BEFORE: OTHER},
        [(0, 0)],
    ),
    'an object that is an image since': Case(
        an_object_that_is_an_image_since,
        (KIND_CHANGED,),
        {IMAGE: OTHER, OBJECT: None},
        [(0, 0)],
    ),
    'changed and brought back at once': Case(
        changed_and_brought_back_at_once,
        (OBJECT_WRITTEN, IMAGE_WRITTEN, KIND_CHANGED),
        {OBJECT: IMAGE, OBJECT_TOO: OTHER, BEFORE: LATER},
        [(0, 2)],
    ),
}


async def switch(database: Database, triggers: tuple[str, ...], how: str) -> None:
    for trigger in triggers:
        await database.execute(f'ALTER TABLE samples {how} TRIGGER {trigger}')


@pytest.mark.parametrize('case', CASES)
def test_5_the_links_are_right_after_a_revert_with_nothing_going_over_them(case):
    """The function that relinks a dataset does nothing here."""

    async def scenario() -> None:
        async with world() as database:
            reverting = await CASES[case].lay(database)
            await database.execute(NO_RELINK.format('RETURN 0;'))
            counts = await reverting()
            assert (await links(database), counts) == (CASES[case].links, CASES[case].counts)

    asyncio.run(scenario())


@pytest.mark.parametrize('case', CASES)
def test_5_each_case_can_tell(case):
    """With the trigger that links switched off for the revert, the links (or, for the image that goes, the counts) are
    not what they should be. A relink at the revert's end would hide it."""

    async def scenario() -> None:
        async with world() as database:
            reverting = await CASES[case].lay(database)
            await switch(database, CASES[case].linked_by, 'DISABLE')
            counts = await reverting()
            assert (await links(database), counts) != (CASES[case].links, CASES[case].counts)

    asyncio.run(scenario())


def test_5_a_revert_does_not_call_the_relink():
    """Neither one that brings samples back nor one that does not. The function itself stays, for the release before
    calls it."""

    async def scenario() -> None:
        async with world() as database:
            reverting = await written_before_their_image(database)
            assert await database.fetchval('SELECT link_object_parents(1)') == 0
            await database.execute(NO_RELINK.format("RAISE EXCEPTION 'the revert went over the whole dataset';"))
            assert await reverting() == [(0, 3)]
            assert await links(database) == {BEFORE: IMAGE, BEFORE_TOO: IMAGE}

    asyncio.run(scenario())


# --- Random histories ---


async def history(database: Database, dealt: random.Random) -> None:
    """Changes dealt at random to a dataset whose objects are linked in many ways."""
    for _ in range(12):
        number = dealt.choice([IMAGE, OTHER, LATER, BEFORE, BEFORE_TOO, OBJECT, OBJECT_TOO])
        match dealt.choice(['delete', 'become', 'name', 'write']):
            case 'delete':
                await delete(database, number)
            case 'become':
                await become(database, number, dealt.choice(['image', 'object', 'video']))
            case 'name':
                await name(database, number, dealt.choice([None, IMAGE, OTHER, LATER, BEFORE, 9_999]))
            case 'write':
                come = 1_000 + dealt.randrange(1_000)
                await delete(database, come)
                kind = dealt.choice(['image', 'object'])
                await database.execute(WRITE, come, kind, {'parent_id': dealt.choice([IMAGE, OTHER, LATER])})


async def by_the_rule(database: Database) -> dict[int, int | None]:
    """Each object's image, told from what the samples hold and not from the column."""
    rows = await database.fetch('SELECT id, media_type, metadata::text AS metadata FROM samples WHERE dataset_id = 1')
    there = {row['id'] for row in rows if row['media_type'] != 'object'}
    named = {row['id']: json.loads(row['metadata']).get('parent_id') for row in rows if row['media_type'] == 'object'}
    return {number: int(image) if image and int(image) in there else None for number, image in named.items()}


SEEDS = range(1, 9)


async def dealt_out(database: Database, seed: int) -> tuple[dict[int, int | None], Reverting]:
    """The links at the version, and the exact revert to it after a history dealt at random."""
    dealt = random.Random(seed)
    first = [(IMAGE, 'image'), (OTHER, 'image'), (LATER, 'video')]
    first += [(number, 'object') for number in (BEFORE, BEFORE_TOO, OBJECT)]
    dealt.shuffle(first)
    for number, kind in first:
        image = dealt.choice([IMAGE, OTHER, LATER, f'00{IMAGE}'])
        await database.execute(WRITE, number, kind, {'parent_id': image} if kind == 'object' else {})
    ours = await saved('ours')
    linked = await links(database)
    assert linked == await by_the_rule(database)
    await history(database, dealt)
    return linked, once(ours, EXACT)


@pytest.mark.parametrize('seed', SEEDS)
def test_5_after_any_history_the_links_are_the_versions(seed):
    async def scenario() -> None:
        async with world() as database:
            linked, reverting = await dealt_out(database, seed)
            await database.execute(NO_RELINK.format('RETURN 0;'))
            await reverting()
            assert await links(database) == linked == await by_the_rule(database)

    asyncio.run(scenario())


@pytest.mark.parametrize('seed', SEEDS)
def test_5_each_history_can_tell(seed):
    """With every trigger that links switched off for the revert, the links are wrong."""

    async def scenario() -> None:
        async with world() as database:
            linked, reverting = await dealt_out(database, seed)
            await switch(database, LINKING, 'DISABLE')
            await reverting()
            assert await links(database) != linked

    asyncio.run(scenario())


# --- What is no longer put right in passing ---


def test_5_a_column_wrong_before_the_revert_on_a_row_it_does_not_touch_stays_wrong():
    """Rows loaded with the triggers off: one object without the image it names, and one with another's. A revert that
    brings a sample back elsewhere in the dataset no longer goes over them. The finder of objects without an image
    links the first; the second names an image, though a wrong one, and is not what it looks for."""

    async def scenario() -> None:
        async with world() as database:
            await images(database, IMAGE, OTHER, LATER)
            await objects(database, {OBJECT: IMAGE, OBJECT_TOO: IMAGE, BEFORE: LATER})
            ours = await saved('ours')
            async with database.pool.acquire() as connection, connection.transaction():
                await connection.execute('SET LOCAL session_replication_role = replica')
                await connection.execute('UPDATE samples SET parent_id = NULL WHERE id = $1', OBJECT)
                await connection.execute('UPDATE samples SET parent_id = $2 WHERE id = $1', OBJECT_TOO, OTHER)
            await delete(database, LATER)
            assert await revert(ours, EXACT) == (0, 2)
            assert await links(database) == {OBJECT: None, OBJECT_TOO: OTHER, BEFORE: LATER}
            assert (await datasets.find_unlinked_objects(1, USER))['linked'] == 1
            assert await links(database) == {OBJECT: IMAGE, OBJECT_TOO: OTHER, BEFORE: LATER}

    asyncio.run(scenario())
