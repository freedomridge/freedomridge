"""A mirror passes a busy primary's refusal on as a refusal (docs/FOLLOWERS.md). A mirror asks its primary for an image
it can't read itself; when the primary answers 429 or 503, the mirror answers with that status, a cleaned
`Retry-After` (a whole number of seconds from 1 to 300 in ASCII digits passes, anything else is 10), a detail that says
the primary is busy and when to ask again, and `Cache-Control: no-store`, and keeps nothing of it. Its other answers
are as before: 403 and 404 passed on, anything else and an unreachable primary a 502.

On a real database: the mirror's rows (its link to the primary, a mirror whose primary serves its images, a sample of
it) are this test database's, its media route is asked over HTTP, and the primary is a stand-in that answers each
forward as it is told."""

import asyncio
import io
import os
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import requests
from fridge.core import client as client_module
from PIL import Image
from requests.adapters import BaseAdapter
from requests.structures import CaseInsensitiveDict

from backend import follower_sync, main
from backend.tests import test_field_registry_postgres as registry_helpers

registry_database = registry_helpers.registry_database
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)

ORIGIN_SAMPLE = 70  # the sample's id on the primary
FORWARD = f'/api/follower/datasets/1/samples/{ORIGIN_SAMPLE}/media'  # what the mirror asks the primary
BUSY = {'detail': 'Too many requests, try again shortly'}  # the primary's nginx's own refusal (nginx.conf)


def jpeg() -> bytes:
    body = io.BytesIO()
    Image.new('RGB', (8, 6), (200, 40, 40)).save(body, 'JPEG')
    return body.getvalue()


IMAGE = jpeg()


def the_image() -> httpx.Response:
    return httpx.Response(200, headers={'content-type': 'image/jpeg'}, content=IMAGE)


def refusal(status: int, *retry_after: str) -> httpx.Response:
    """The primary's refusal, with a Retry-After header for each value given, each sent as the bytes of its text
    (another script's digits included)."""
    headers = [(b'Retry-After', value.encode()) for value in retry_after]
    return httpx.Response(status, headers=headers, json=BUSY)


class Primary:
    """The stand-in primary: answers each forward with the next answer it was told (an exception is raised, as a
    primary that can't be reached), and keeps every request it was asked."""

    def __init__(self) -> None:
        self.answers: list = []
        self.asked: list[httpx.Request] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


async def a_mirror(monkeypatch, database, cache: Path) -> tuple[int, Primary]:
    """A mirror (dataset 3) of the primary's dataset 1 whose primary serves its images, and a sample of it whose image
    this instance can't read itself; the sample's id here and the stand-in primary."""
    # The sample is written before its dataset is a mirror: only a mirror's sync may write a mirror's samples.
    await database.execute("INSERT INTO datasets (id, name) VALUES (3, 'mirror')")
    sample = await database.fetchval(
        "INSERT INTO samples (dataset_id, filepath, media_type) VALUES (3, 's3://primary-only/a.jpg', 'image') "
        'RETURNING id',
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
    monkeypatch.setattr(main, 'S3_LOCAL_PATH', str(cache))
    monkeypatch.setattr(main, '_queue_media_cache', main._write_media_cache)  # kept at once, so it can be counted
    return sample, primary


THUMBNAIL = {'w': '256'}  # the grid's


async def ask(sample: int, params: dict = THUMBNAIL) -> httpx.Response:
    """The mirror's media route asked for the sample's image (by default its grid thumbnail), as a browser asks it."""
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://mirror') as client:
        return await client.get(f'/api/samples/{sample}/media', params=params)


def kept(cache: Path) -> list[Path]:
    """The primary's answers the mirror keeps in its media cache."""
    answers = cache / 'primary'
    return [path for path in answers.rglob('*') if path.is_file()] if answers.exists() else []


@pytest.mark.parametrize('status', [429, 503])
def test_a_refusal_is_passed_on_with_its_wait_and_kept_nowhere(monkeypatch, registry_database, tmp_path, status):
    """Refused, then asked again: the next ask reaches the primary again, and its image is served and kept."""

    async def scenario(database):
        sample, primary = await a_mirror(monkeypatch, database, tmp_path / 'cache')
        primary.answers = [refusal(status, '7'), the_image()]

        refused = await ask(sample)
        assert refused.status_code == status
        assert refused.headers['retry-after'] == '7'
        assert refused.headers['cache-control'] == 'no-store'
        assert refused.json() == {'detail': 'The primary is busy: ask again in 7 s'}
        assert kept(tmp_path / 'cache') == []
        assert [(request.url.path, request.url.params['w']) for request in primary.asked] == [(FORWARD, '256')]

        served = await ask(sample)
        assert served.status_code == 200 and served.content == IMAGE
        assert served.headers['content-type'] == 'image/jpeg' and 'x-cache' not in served.headers
        assert len(primary.asked) == 2
        assert [path.read_bytes() for path in kept(tmp_path / 'cache')] == [IMAGE]

        again = await ask(sample)  # from the mirror's media cache: the primary isn't asked
        assert again.status_code == 200 and again.content == IMAGE and again.headers['x-cache'] == 'HIT'
        assert len(primary.asked) == 2

    registry_database(scenario)


# The primary's Retry-After headers, and the one the mirror passes on.
WAITS = [
    (('7',), '7'),
    (('1',), '1'),
    (('300',), '300'),
    (('007',), '7'),  # passed on in its plain form
    (('0',), '10'),
    (('301',), '10'),
    (('99999',), '10'),
    (('9' * 5000,), '10'),  # more digits than Python reads as a number by default: never a 500
    (('Wed, 21 Oct 2026 07:28:00 GMT',), '10'),  # the date form
    (('soon',), '10'),
    (('7.5',), '10'),
    (('-7',), '10'),
    (('7, 8',), '10'),  # a list
    (('7', '8'), '10'),  # two headers, which arrive as the list `7, 8`
    (('',), '10'),
    ((), '10'),  # none
    (('²',), '10'),  # superscript two: a digit to Python's isdigit(), never to [0-9]
    (('١٠',), '10'),  # ten in Arabic-Indic digits
    (('７',), '10'),  # a fullwidth seven
]


@pytest.mark.parametrize('status', [429, 503])
def test_the_wait_passed_on_is_whole_seconds_from_1_to_300_else_10(monkeypatch, registry_database, tmp_path, status):
    async def scenario(database):
        sample, primary = await a_mirror(monkeypatch, database, tmp_path / 'cache')
        primary.answers = [refusal(status, *sent) for sent, _ in WAITS]
        for sent, passed_on in WAITS:
            answer = await ask(sample)
            assert (answer.status_code, answer.headers.get('retry-after')) == (status, passed_on), str(sent)[:40]
            assert answer.headers['cache-control'] == 'no-store'
            assert answer.json() == {'detail': f'The primary is busy: ask again in {passed_on} s'}
        assert len(primary.asked) == len(WAITS) and primary.answers == []
        assert kept(tmp_path / 'cache') == []

    registry_database(scenario)


def test_the_mirror_s_other_answers_are_as_before(monkeypatch, registry_database, tmp_path):
    """403 and 404 passed on, any other answer a 502, and an unreachable primary a 502; nothing kept, and no wait
    named."""

    async def scenario(database):
        sample, primary = await a_mirror(monkeypatch, database, tmp_path / 'cache')
        primary.answers = [
            httpx.Response(403, json={'detail': 'The images option is off for this dataset'}),
            httpx.Response(404, json={'detail': 'Sample not found'}),
            httpx.Response(500, headers={'Retry-After': '7'}, json={'detail': 'Internal error'}),
            httpx.Response(502, text='<html>Bad Gateway</html>'),
            httpx.Response(504, json={'detail': 'Request timed out, try again shortly'}),
            httpx.Response(401, json={'detail': 'Authentication required'}),
            httpx.Response(409, headers={'Retry-After': '1'}, json={'detail': 'Busy'}),
            httpx.ConnectError('Connection refused'),
        ]
        answers = [await ask(sample) for _ in range(8)]
        assert [(answer.status_code, answer.json()['detail']) for answer in answers] == [
            (403, 'From the primary: The images option is off for this dataset'),
            (404, 'From the primary: Sample not found'),
            (502, 'The primary answered 500: Internal error'),
            (502, 'The primary answered 502: '),
            (502, 'The primary answered 504: Request timed out, try again shortly'),
            (502, 'The primary answered 401: Authentication required'),
            (502, 'The primary answered 409: Busy'),
            (502, "The primary didn't answer for this image: Connection refused"),
        ]
        assert [answer.headers.get('retry-after') for answer in answers] == [None] * 8
        assert len(primary.asked) == 8 and kept(tmp_path / 'cache') == []

    registry_database(scenario)


# Every kind of image a mirror forwards: the full image, a grid thumbnail, a crop and an overlay.
KINDS = [{}, THUMBNAIL, {'crop': '0.1,0.2,0.5,0.5', 'w': '128'}, {'overlay': 'heat', 'alpha': '0.5', 'w': '256'}]


def test_every_kind_of_forward_passes_a_refusal_on_and_keeps_nothing(monkeypatch, registry_database, tmp_path):
    async def scenario(database):
        sample, primary = await a_mirror(monkeypatch, database, tmp_path / 'cache')
        primary.answers = [refusal(429, '7') for _ in KINDS]
        for params in KINDS:
            answer = await ask(sample, params)
            assert answer.status_code == 429 and answer.headers['retry-after'] == '7', params
            assert answer.headers['cache-control'] == 'no-store', params
            assert answer.json() == {'detail': 'The primary is busy: ask again in 7 s'}, params
        forwarded = [dict(request.url.params) for request in primary.asked]
        assert [{key: value for key, value in sent.items() if key != 'field'} for sent in forwarded] == KINDS
        assert kept(tmp_path / 'cache') == []

    registry_database(scenario)


class Mirror(BaseAdapter):
    """The SDK's requests, served by the mirror's app in the test's event loop: each is handed to the loop from the
    SDK's thread and answered there, as a running server answers it."""

    def __init__(self, loop: asyncio.AbstractEventLoop, client: httpx.AsyncClient):
        super().__init__()
        self.loop, self.client = loop, client

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):  # type: ignore[override]
        sent = self.client.request(request.method, request.url, headers=dict(request.headers), content=request.body)
        answer = asyncio.run_coroutine_threadsafe(sent, self.loop).result(timeout=60)
        response = requests.Response()
        response.status_code = answer.status_code
        response.headers = CaseInsensitiveDict(answer.headers)
        response._content = answer.content
        response.url = str(request.url)
        response.reason = answer.reason_phrase
        response.request = request
        return response

    def close(self) -> None:
        pass


def test_the_sdk_waits_out_a_passed_on_refusal_and_gets_the_image(monkeypatch, registry_database, tmp_path):
    async def scenario(database):
        sample, primary = await a_mirror(monkeypatch, database, tmp_path / 'cache')
        primary.answers = [refusal(429, '7'), the_image()]
        waits: list = []
        monkeypatch.setattr(client_module.time, 'sleep', waits.append)  # the SDK's wait, recorded instead of slept
        monkeypatch.setattr(client_module.random, 'uniform', lambda low, high: low)  # no jitter: the exact wait
        sdk = client_module.Client('http://mirror/api', api_token='a-token')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app)) as app:
            sdk.session.mount('http://mirror/', Mirror(asyncio.get_running_loop(), app))
            url = f'http://mirror/api/samples/{sample}/media'
            response = await asyncio.to_thread(sdk.session.get, url, params={'w': 256})
        assert response.status_code == 200 and response.content == IMAGE
        assert waits == [7.0] and len(primary.asked) == 2

    registry_database(scenario)
