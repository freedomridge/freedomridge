"""A mirror's grid cell of more than 150 mask files (contract g13, rules 5.5 and 5.6): the mirror asks its primary for
each by its `element`, as the page asks the mirror, and passes a busy primary's refusal on as a refusal with its wait;
asked again as the page asks again, every file arrives, each the one its element names.

On a real database: the mirror's rows are this test database's, its media route is asked over HTTP 16 at a time as
the page's grid asks, and the primary is a stand-in that refuses the 151st to the 158th file it is asked for, once each,
as its media limits refuse beyond a burst."""

import asyncio
import os
from unittest.mock import AsyncMock

import httpx
import pytest

from backend import follower_sync, main
from backend.tests import test_field_registry_postgres as registry_helpers

registry_database = registry_helpers.registry_database
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)

ORIGIN_SAMPLE = 70
MASKS = 160


class Primary:
    """The stand-in primary: each forward answered with the file of the element it names (its id in the bytes), but the
    151st to the 158th elements it is asked for, refused the first time each with a wait of 1 second (counted by first
    asks, so a quick retry never takes one of those places)."""

    def __init__(self) -> None:
        self.asked: list[dict] = []
        self.seen: set[str] = set()
        self.refused: set[str] = set()

    def answer(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        self.asked.append(params)
        element = params.get('element', '')
        if element not in self.seen:
            self.seen.add(element)
            if 150 < len(self.seen) <= 158:
                self.refused.add(element)
                return httpx.Response(429, headers={'Retry-After': '1'}, json={'detail': 'Too many requests'})
        return httpx.Response(
            200,
            headers={'content-type': 'image/png'},
            content=b'\x89PNG\r\n\x1a\n' + element.encode(),
        )


async def a_mirror(monkeypatch, database, tmp_path) -> tuple[int, Primary]:
    await database.execute("INSERT INTO datasets (id, name) VALUES (3, 'mirror')")
    masks = [{'maskPath': f's3://primary-only/m/{i}.png', 'label': f'thing {i % 9}', 'id': i} for i in range(MASKS)]
    sample = await database.fetchval(
        'INSERT INTO samples (dataset_id, filepath, media_type, metadata) '
        "VALUES (3, 's3://primary-only/a.jpg', 'image', $1) RETURNING id",
        {'instances': masks},
    )
    link = await database.fetchval(
        "INSERT INTO primary_links (url, token_encrypted) VALUES ('https://primary.example/api', 'token') RETURNING id",
    )
    await database.execute(
        'INSERT INTO mirrors (dataset_id, link_id, origin_dataset_id, state, feed_cursor, images) '
        "VALUES (3, $1, 1, 'following', 0, TRUE)",
        link,
    )
    await database.execute(
        'INSERT INTO mirror_samples (dataset_id, origin_id, sample_id) VALUES (3, $1, $2)',
        ORIGIN_SAMPLE,
        sample,
    )
    primary = Primary()

    def connect(source, instance=None):
        return httpx.AsyncClient(transport=httpx.MockTransport(primary.answer), base_url=source['url'])

    monkeypatch.setattr(follower_sync, 'connect', connect)
    monkeypatch.setattr(main, '_primary_clients', {})
    monkeypatch.setattr(main, 'db', database)
    monkeypatch.setattr(main, 'get_optional_user', AsyncMock(return_value=registry_helpers.USER))
    monkeypatch.setattr(main, 'check_dataset_access', AsyncMock())
    monkeypatch.setattr(main, '_readable_here', AsyncMock(return_value=False))  # a bucket it has no credentials for
    monkeypatch.setattr(main, 'S3_LOCAL_PATH', str(tmp_path / 'cache'))
    monkeypatch.setattr(main, '_queue_media_cache', main._write_media_cache)
    return sample, primary


def test_a_mirror_s_cell_of_more_than_150_files_gets_every_file(monkeypatch, registry_database, tmp_path):
    async def scenario(database):
        sample, primary = await a_mirror(monkeypatch, database, tmp_path)
        slots = asyncio.Semaphore(16)  # the page's grid: 16 mask requests at once
        refusals: list[tuple[int, str]] = []

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://mirror') as client:

            async def one(element: int) -> bytes:
                params = {'field': 'instances.maskPath', 'element': str(element)}
                for _ in range(4):  # once, and up to 3 times again after a refusal
                    async with slots:
                        answer = await client.get(f'/api/samples/{sample}/media', params=params)
                    if answer.status_code in (429, 503):
                        refusals.append((answer.status_code, answer.headers.get('retry-after', '')))
                        continue  # the page waits what it names (1 s here); the stand-in counts no time
                    assert answer.status_code == 200, answer.text
                    return answer.content
                raise AssertionError(f'element {element} was refused four times')

            bodies = await asyncio.gather(*(one(element) for element in range(MASKS)))

        assert [body.removeprefix(b'\x89PNG\r\n\x1a\n') for body in bodies] == [str(i).encode() for i in range(MASKS)]
        assert refusals == [(429, '1')] * 8  # passed on as refusals, with their wait
        assert sorted(params['element'] for params in primary.asked) == sorted(
            [str(i) for i in range(MASKS)] + sorted(primary.refused),
        )
        assert all(params['field'] == 'instances.maskPath' for params in primary.asked)

    registry_database(scenario)
