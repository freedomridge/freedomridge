"""A revert and what others do while it runs: a saved view made under a name the version brings back, and a revert of
another dataset. The revert is held right after it has fixed what it sees; nothing waits a fixed time."""

import asyncio
import os

import pytest
from fastapi import HTTPException

from backend.routers import versions
from backend.tests import test_field_registry_postgres as registry_helpers

registry_database = registry_helpers.registry_database
USER = registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
LIMIT = 120  # seconds, only to end a test that would hang


def holds(value):
    return {'viewStages': [{'type': 'filter', 'filter': {'field': 'split', 'operator': '=', 'value': value}}]}


async def view(database, value, public=True):
    await database.execute(
        """INSERT INTO views (dataset_id, user_id, name, slug, content, is_public)
           VALUES (1, 1, 'the view', $1, $2, $3)""",
        f'slug-{value}',
        holds(value),
        public,
    )


async def views(database):
    return [tuple(row) for row in await database.fetch('SELECT name, content, is_public FROM views')]


async def add(database, *paths, dataset_id=1):
    for path in paths:
        await database.execute(
            "INSERT INTO samples (dataset_id, filepath, media_type) VALUES ($1, $2, 'image')",
            dataset_id,
            path,
        )


async def saved(dataset_id=1):
    return (await versions.create_version(dataset_id, versions.CreateVersionRequest(name='before')))['id']


def held(monkeypatch, meanwhile):
    """`meanwhile(dataset_id)` is awaited in each revert's first try, once its snapshot is fixed: _refuse_unindexable
    is asked once a try. Gives the tries, each by its dataset."""
    tries: list[int] = []
    original = versions._refuse_unindexable

    async def standing(connection, dataset_id, version_id):
        tries.append(dataset_id)
        if tries.count(dataset_id) == 1:
            await meanwhile(dataset_id)
        return await original(connection, dataset_id, version_id)

    monkeypatch.setattr(versions, '_refuse_unindexable', standing)
    return tries


@pytest.mark.parametrize('exact', [False, True])
def test_a_public_view_made_meanwhile_is_given_the_versions_filters(registry_database, monkeypatch, exact):
    """As one that was there from the start: the revert is tried again, and sees it."""

    async def scenario(database):
        await add(database, 'a')
        await view(database, 'the version')
        before = await saved()
        await database.execute('DELETE FROM views')
        tries = held(monkeypatch, lambda dataset_id: view(database, 'made meanwhile'))
        async with asyncio.timeout(LIMIT):
            answer = await versions.revert_to_version(1, before, exact_membership=exact, user=USER)
        assert tries == [1, 1] and answer['views_restored'] == 1
        assert await views(database) == [('the view', holds('the version'), True)]
        assert await database.fetchval('SELECT count(*) FROM dataset_versions') == 2  # the first try left nothing

    registry_database(scenario)


def test_a_private_view_made_meanwhile_refuses_the_revert_in_its_own_words(registry_database, monkeypatch):
    async def scenario(database):
        await add(database, 'a')
        await view(database, 'the version')
        before = await saved()
        await database.execute('DELETE FROM views')
        tries = held(monkeypatch, lambda dataset_id: view(database, 'made meanwhile', public=False))
        async with asyncio.timeout(LIMIT):
            with pytest.raises(HTTPException) as refused:
                await versions.revert_to_version(1, before, user=USER)
        assert refused.value.status_code == 409 and tries == [1, 1]
        assert 'Rename or delete the private ones, then restore again' in refused.value.detail
        assert await views(database) == [('the view', holds('made meanwhile'), False)]
        assert await database.fetchval('SELECT count(*) FROM dataset_versions') == 1

    registry_database(scenario)


def test_a_path_in_the_way_is_refused_at_once_and_in_its_words(registry_database, monkeypatch):
    """Two samples that changed their paths with each other."""

    async def scenario(database):
        await add(database, 'a', 'b')
        before = await saved()
        for path, now in (('a', 'c'), ('b', 'a'), ('c', 'b')):
            await database.execute('UPDATE samples SET filepath = $2 WHERE filepath = $1', path, now)

        async def nothing(dataset_id):
            pass

        tries = held(monkeypatch, nothing)
        with pytest.raises(HTTPException) as refused:
            await versions.revert_to_version(1, before, user=USER)
        assert refused.value.status_code == 409 and tries == [1]
        assert refused.value.detail == 'A sample filepath conflicts with the snapshot; restore was rolled back'

    registry_database(scenario)


def test_two_reverts_at_once_of_two_datasets_both_go_through(registry_database, monkeypatch):
    async def scenario(database):
        before = {}
        for dataset_id in (1, 2):
            await add(database, *(f'{number}' for number in range(20)), dataset_id=dataset_id)
            before[dataset_id] = await saved(dataset_id)
        await database.execute("UPDATE samples SET tags = '{later}' WHERE filepath IN ('3', '4')")
        await database.execute("DELETE FROM samples WHERE filepath = '7'")
        await add(database, 'later')
        both = asyncio.Barrier(2)

        async def at_once(dataset_id):
            await both.wait()

        tries = held(monkeypatch, at_once)
        async with asyncio.timeout(LIMIT):
            answers = await asyncio.gather(
                *(
                    versions.revert_to_version(dataset_id, version_id, exact_membership=True, user=USER)
                    for dataset_id, version_id in before.items()
                ),
            )
        assert [answer['samples_reverted'] for answer in answers] == [19, 19]
        for dataset_id, version_id in before.items():
            there = await versions.diff_current(dataset_id, version_id)
            assert (there['added'], there['removed'], there['modified'], there['unchanged']) == (0, 0, 0, 20)
        print(f'two reverts at once: tried {tries}')
        assert max(tries.count(1), tries.count(2)) <= 2

    registry_database(scenario, pool_size=8)
