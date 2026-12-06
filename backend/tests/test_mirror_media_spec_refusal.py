"""Rule 2 of the g16 contract (a mirror's media count as media at its primary): a mirror passes its primary's refusal on
as a refusal. Written from the contract, not from the change; the primary's proxy (rule 1) is
test_mirror_media_spec_config.py.

When the primary answers 429 or 503 for an image (a thumbnail, the whole image, a crop or an overlay), the mirror
answers with that status, a `Retry-After`, the app's usual JSON detail that says the primary is busy and when to ask
again, and `Cache-Control` exactly `no-store`, and keeps nothing. The wait is cleaned: the primary's `Retry-After` is
passed on only when it is ASCII digits (`[0-9]+`) whose number is from 1 to 300, in the number's plain form (`007` goes
out as `7`). It is read as digits, never by converting a text of any length to a number: leading zeros are dropped and
what is left has at most three digits, or the wait is 10. Anything else becomes 10: a date, 0, 99999, text, another
script's digits however they arrive, a list such as `7, 8` (which is also how several such headers arrive), or none.
The mirror's other answers stay as they are, and none gains a `Retry-After`: 403 and 404 passed on; anything else, and a
primary it can't reach, a 502.

The mirror runs on a real database: dataset 1 is the primary's, and the follower sync copies it into a mirror beside
it through the app, as test_follower_sync.py does. The mirror can't read the image itself, so it asks its primary.
After the copy its link points at a stand-in primary: a plain HTTP server on the loopback that answers each ask as it
is told, in order, and records the path of each, so "the next ask reaches the primary again" is counted where a
primary would see it. The mirror is asked over HTTP, through the app. Its media cache writes at once here (as in
test_follower_sync.py), so what it keeps is on disk as soon as its answer is in.

"Says the primary is busy and when to ask again" is read lightly: the detail names the primary, says "busy", and
holds the number of seconds of the answer's `Retry-After`.
"""

import asyncio
import http.server
import io
import json
import os
import re
import socket
import threading
import time
import urllib.parse
from http import HTTPStatus
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import requests
from fridge.core import client as client_module
from fridge.core.client import Client

from backend import follower_sync
from backend.routers import followers
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests import test_follower_sync as follower_tests

registry_database = registry_helpers.registry_database
ingest, USER = registry_helpers.ingest, registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
CONNECT = follower_sync.connect  # the real one: the copy is made through the app, the images asked of the stand-in
NGINX_REFUSAL = b'{"detail": "Too many requests, try again shortly"}'  # what a primary's nginx sends with a refusal

Answer = tuple[int, list[tuple[str, str | bytes]], bytes]  # a header value in bytes goes out as those bytes


def jpeg() -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new('RGB', (40, 30), (200, 40, 40)).save(out, format='JPEG')
    return out.getvalue()


IMAGE = jpeg()


def refusal(
    status: int,
    retry_after: str | bytes | None,
    body: bytes = NGINX_REFUSAL,
    content_type: str = 'application/json',
) -> Answer:
    headers: list[tuple[str, str | bytes]] = [('Content-Type', content_type)]
    if retry_after is not None:
        headers.append(('Retry-After', retry_after))
    return status, headers, body


def image() -> Answer:
    return 200, [('Content-Type', 'image/jpeg')], IMAGE


def detail(status: int, text: str) -> Answer:
    return status, [('Content-Type', 'application/json')], json.dumps({'detail': text}).encode()


class StandIn:
    """A primary on the loopback that answers each ask as told, in order, and records the path of each. A header given
    as text goes out as its UTF-8 bytes, one given as bytes as those bytes, so another script's digits reach the mirror
    as a primary, or a proxy in front of one, could send them. An ask beyond what it was told gets a 500."""

    def __init__(self, *answers: Answer):
        self.answers = list(answers)
        self.asked: list[str] = []
        stand_in = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                stand_in.asked.append(self.path)
                status, headers, body = stand_in.answers.pop(0) if stand_in.answers else (500, [], b'not told')
                lines = [
                    f'HTTP/1.1 {status} {HTTPStatus(status).phrase}'.encode(),
                    *(f'{name}: '.encode() + (v if isinstance(v, bytes) else v.encode()) for name, v in headers),
                    f'Content-Length: {len(body)}'.encode(),
                    b'Connection: close',
                ]
                self.wfile.write(b'\r\n'.join(lines) + b'\r\n\r\n' + body)

            def log_message(self, format, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}/api'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    async def __aenter__(self):
        self.thread.start()
        return self

    async def __aexit__(self, *exc):
        await asyncio.to_thread(self.server.shutdown)
        self.server.server_close()
        self.thread.join(timeout=30)


async def mirror(monkeypatch, database, tmp_path) -> tuple[int, int, int]:
    """A mirror of dataset 1 whose images its primary serves, made by the sync: (the link's id, the sample's id here,
    its id at the primary). Who asks the mirror for the image is let in, and the mirror can't read the file."""
    from backend import main

    for name in ('HTTP_PROXY', 'http_proxy', 'ALL_PROXY', 'all_proxy'):
        monkeypatch.delenv(name, raising=False)  # the mirror's own client to its primary reads these
    _, link_id = await follower_tests.setup(monkeypatch, database)
    monkeypatch.setattr(main, 'db', database)
    monkeypatch.setattr(main, 'CROP_CACHE_PATH', str(tmp_path / 'crop'))
    monkeypatch.setattr(main, 'S3_LOCAL_PATH', str(tmp_path / 'cache'))
    monkeypatch.setattr(main, 'get_optional_user', AsyncMock(return_value=USER))
    monkeypatch.setattr(main, 'check_dataset_access', AsyncMock())
    monkeypatch.setattr(main, '_readable_here', AsyncMock(return_value=False))
    monkeypatch.setattr(main, '_queue_media_cache', main._write_media_cache)  # written at once
    await ingest([{'crop': 'corn'}], dataset_id=1, prefix='/fr-images/a')
    follower = await database.fetchval('SELECT id FROM followers')
    await followers.follow_dataset(follower, 1, followers.FollowOptions(images=True), user=USER)
    await follower_tests.sync(database, link_id)
    copy = await follower_tests.mirror_of(database)
    assert copy['images'] is True
    [sample] = (await follower_tests.copied(database, copy)).values()
    monkeypatch.setattr(follower_sync, 'connect', CONNECT)
    return link_id, sample['id'], sample['origin_id']


async def point(database, link_id: int, url: str) -> None:
    """The mirror's primary is now at this address."""
    await database.execute('UPDATE primary_links SET url = $1 WHERE id = $2', url, link_id)


def browser() -> httpx.AsyncClient:
    """Asks the mirror over HTTP. A crash in the app comes back as the 500 a caller would get."""
    from backend.main import app

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url='http://mirror')


async def thumbnail(client: httpx.AsyncClient, sample_id: int) -> httpx.Response:
    return await client.get(f'/api/samples/{sample_id}/media', params={'w': 32})


def kept(tmp_path) -> list[str]:
    """Every file the mirror's media cache holds."""
    return [os.path.join(folder, name) for folder, _, names in os.walk(tmp_path / 'cache') for name in names]


def refusal_seen(answer: httpx.Response) -> tuple[int, str | None, str | None]:
    return answer.status_code, answer.headers.get('retry-after'), answer.headers.get('cache-control')


@pytest.mark.parametrize('status', [429, 503])
def test_a_refusal_is_passed_on_and_kept_nowhere_then_the_image_is_served_and_kept(
    monkeypatch,
    registry_database,
    tmp_path,
    status,
):
    async def scenario(database):
        link_id, sample_id, origin_id = await mirror(monkeypatch, database, tmp_path)
        async with StandIn(refusal(status, '7'), image()) as primary, browser() as client:
            await point(database, link_id, primary.url)

            refused = await thumbnail(client, sample_id)
            assert refusal_seen(refused) == (status, '7', 'no-store')
            assert [path.split('?')[0] for path in primary.asked] == [
                f'/api/follower/datasets/1/samples/{origin_id}/media',
            ]
            assert kept(tmp_path) == []

            served = await thumbnail(client, sample_id)
            assert (served.status_code, served.content) == (200, IMAGE)
            assert len(primary.asked) == 2  # nothing was kept for the refusal: the primary is asked again
            assert kept(tmp_path) != []

            again = await thumbnail(client, sample_id)
            assert (again.status_code, again.content, again.headers.get('x-cache')) == (200, IMAGE, 'HIT')
            assert len(primary.asked) == 2  # kept: the primary isn't asked a third time

    registry_database(scenario)


# The primary's refusal, and the Retry-After the mirror passes on: ASCII digits whose number is from 1 to 300, in the
# number's plain form, anything else 10. Rows marked "derived" follow from the rule's words but aren't in its list.
WAITS: list[tuple[Answer, str]] = [
    (refusal(0, '7'), '7'),
    (refusal(0, '1'), '1'),
    (refusal(0, '300'), '300'),
    (refusal(0, '007'), '7'),  # the number's plain form
    (refusal(0, 'Wed, 21 Oct 2026 07:28:00 GMT'), '10'),
    (refusal(0, '0'), '10'),
    (refusal(0, '0000'), '10'),
    (refusal(0, '99999'), '10'),
    (refusal(0, '9' * 5000), '10'),  # read as digits: no number reading of 5,000 digits (Python refuses past 4,300)
    (refusal(0, 'soon'), '10'),
    (refusal(0, None), '10'),
    (refusal(0, '7, 8'), '10'),  # a list
    ((0, [('Content-Type', 'application/json'), ('Retry-After', '7'), ('Retry-After', '8')], NGINX_REFUSAL), '10'),
    (refusal(0, '²'), '10'),
    (refusal(0, '²'.encode('latin-1')), '10'),  # the same digit, arriving as one Latin-1 byte
    (refusal(0, '١٠'), '10'),
    (refusal(0, '0' * 4997 + '300'), '300'),  # derived: 5,000 digits, leading zeros dropped, three left
    (refusal(0, '７'), '10'),  # derived: fullwidth digit seven
    (refusal(0, '301'), '10'),  # derived: over 300
    (refusal(0, '-1'), '10'),  # derived: not ASCII digits only
    (refusal(0, '+7'), '10'),  # derived: not ASCII digits only
    (refusal(0, '7.5'), '10'),  # derived: not a whole number
    (refusal(0, ''), '10'),  # derived: an empty value
    (refusal(0, None, b'<html><body>busy</body></html>', 'text/html'), '10'),  # derived: a proxy's page
    (refusal(0, '7', b'busy', 'text/plain'), '7'),  # derived: a body that isn't JSON
]


@pytest.mark.parametrize('status', [429, 503])
def test_the_wait_passed_on_is_a_whole_number_of_seconds_from_1_to_300_or_else_10(
    monkeypatch,
    registry_database,
    tmp_path,
    status,
):
    """Every row asks the mirror once, and every ask reaches the primary: nothing is kept for a refusal. Another
    script's digits and 5,000 digits come back as 10, never as a 500."""

    async def scenario(database):
        link_id, sample_id, _ = await mirror(monkeypatch, database, tmp_path)
        told = [(status, headers, body) for (_, headers, body), _ in WAITS]
        async with StandIn(*told) as primary, browser() as client:
            await point(database, link_id, primary.url)
            seen = [refusal_seen(await thumbnail(client, sample_id)) for _ in WAITS]
        wanted = [(status, wait, 'no-store') for _, wait in WAITS]
        wrong = [
            f'{str(headers)[:100]} {body[:20]!r}: got {str(got)[:100]}, want {want}'
            for (_, headers, body), got, want in zip(told, seen, wanted, strict=True)
            if got != want
        ]
        assert not wrong, '\n'.join(['the mirror passed these refusals on wrongly:', *wrong])
        assert len(primary.asked) == len(WAITS)
        assert kept(tmp_path) == []

    registry_database(scenario)


def says_busy_and_when(text: object, seconds: str) -> bool:
    return (
        isinstance(text, str)
        and re.search(r'primary', text, re.IGNORECASE) is not None
        and re.search(r'\bbusy\b', text, re.IGNORECASE) is not None
        and re.search(rf'(?<![0-9]){seconds}(?![0-9])', text) is not None
    )


def test_the_refusal_says_the_primary_is_busy_and_when_to_ask_again(monkeypatch, registry_database, tmp_path):
    async def scenario(database):
        link_id, sample_id, _ = await mirror(monkeypatch, database, tmp_path)
        async with StandIn(refusal(429, '7'), refusal(503, None)) as primary, browser() as client:
            await point(database, link_id, primary.url)
            answers = [await thumbnail(client, sample_id) for _ in range(2)]
        assert [refusal_seen(answer) for answer in answers] == [(429, '7', 'no-store'), (503, '10', 'no-store')]
        details = [answer.json().get('detail') for answer in answers]
        assert says_busy_and_when(details[0], '7'), details[0]
        assert says_busy_and_when(details[1], '10'), details[1]

    registry_database(scenario)


# Every kind of forward, by what the mirror is asked for.
FORWARDS = {
    'a thumbnail': {'w': '32'},
    'the whole image': {},
    'a crop': {'crop': '0.1,0.1,0.5,0.5'},
    'an overlay': {'overlay': 'heat'},
}


def test_a_whole_image_a_crop_and_an_overlay_are_refused_as_a_thumbnail_is(monkeypatch, registry_database, tmp_path):
    """The refusal holds for every forward: each is asked for once, refused by the primary with 429 and
    `Retry-After: 7`, and comes back alike."""

    async def scenario(database):
        link_id, sample_id, origin_id = await mirror(monkeypatch, database, tmp_path)
        async with StandIn(*[refusal(429, '7') for _ in FORWARDS]) as primary, browser() as client:
            await point(database, link_id, primary.url)
            answers = {
                name: await client.get(f'/api/samples/{sample_id}/media', params=params)
                for name, params in FORWARDS.items()
            }
        seen = {name: refusal_seen(answer) for name, answer in answers.items()}
        assert seen == dict.fromkeys(FORWARDS, (429, '7', 'no-store'))
        silent = [name for name, answer in answers.items() if not says_busy_and_when(answer.json().get('detail'), '7')]
        assert silent == []
        # Each was forwarded to the primary as what it is.
        asked = [urllib.parse.urlsplit(path) for path in primary.asked]
        assert {url.path for url in asked} == {f'/api/follower/datasets/1/samples/{origin_id}/media'}
        queries = [dict(urllib.parse.parse_qsl(url.query)) for url in asked]
        forwarded = [{key: query[key] for key in ('w', 'crop', 'overlay') if key in query} for query in queries]
        assert forwarded == list(FORWARDS.values())
        assert kept(tmp_path) == []

    registry_database(scenario)


def test_the_mirror_s_other_answers_stay_as_they_are(monkeypatch, registry_database, tmp_path):
    """403 and 404 passed on with the primary's detail; anything else a 502. None of them is kept, and none carries a
    Retry-After (a 409 with one included: the SDK would ask again on a 409 that has one)."""
    told = [
        (detail(403, 'the images option is off'), 403),
        (detail(404, 'Sample not found'), 404),
        (detail(500, 'Internal Server Error'), 502),
        (refusal(502, None, b'{"detail": "Service restarting, try again shortly"}'), 502),
        (refusal(504, None, b'{"detail": "Request timed out, try again shortly"}'), 502),
        (detail(401, 'Not authenticated'), 502),
        (refusal(409, '1', b'{"detail": "busy"}'), 502),
    ]

    async def scenario(database):
        link_id, sample_id, _ = await mirror(monkeypatch, database, tmp_path)
        async with StandIn(*(answer for answer, _ in told)) as primary, browser() as client:
            await point(database, link_id, primary.url)
            answers = [await thumbnail(client, sample_id) for _ in told]
        got = [(answer.status_code, 'retry-after' in answer.headers) for answer in answers]
        assert got == [(status, False) for _, status in told]
        assert 'the images option is off' in answers[0].json()['detail']
        assert 'Sample not found' in answers[1].json()['detail']
        assert len(primary.asked) == len(told)
        assert kept(tmp_path) == []

    registry_database(scenario)


def test_a_primary_the_mirror_cannot_reach_is_a_502_as_today(monkeypatch, registry_database, tmp_path):
    async def scenario(database):
        link_id, sample_id, _ = await mirror(monkeypatch, database, tmp_path)
        with socket.socket() as closed:
            closed.bind(('127.0.0.1', 0))  # held, and never listening: a connection to it is refused
            await point(database, link_id, f'http://127.0.0.1:{closed.getsockname()[1]}/api')
            async with browser() as client:
                answer = await thumbnail(client, sample_id)
        assert (answer.status_code, 'retry-after' in answer.headers) == (502, False)
        assert kept(tmp_path) == []

    registry_database(scenario)


class ToTheApp(requests.adapters.BaseAdapter):
    """Hands the SDK's requests to the app on the test's event loop, as a server would get them."""

    def __init__(self, client: httpx.AsyncClient, loop: asyncio.AbstractEventLoop):
        super().__init__()
        self.client, self.loop = client, loop

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        call = self.client.request(request.method, request.url, headers=dict(request.headers), content=request.body)
        answer = asyncio.run_coroutine_threadsafe(call, self.loop).result(timeout=120)
        response = requests.Response()
        response.status_code = answer.status_code
        response.headers.update(answer.headers)
        response._content = answer.content
        response.url = request.url
        response.request = request
        return response

    def close(self):
        pass


def test_the_sdk_asks_the_mirror_again_after_a_refusal_and_gets_the_image(monkeypatch, registry_database, tmp_path):
    """The SDK reads the refusal's Retry-After as seconds and asks again (its pause is recorded, not slept)."""
    pauses: list[float] = []
    monkeypatch.setattr(client_module, 'time', SimpleNamespace(monotonic=time.monotonic, sleep=pauses.append))
    monkeypatch.setattr(client_module, 'random', SimpleNamespace(uniform=lambda low, high: low))  # no jitter

    async def scenario(database):
        link_id, sample_id, _ = await mirror(monkeypatch, database, tmp_path)
        async with StandIn(refusal(429, '7'), image()) as primary, browser() as app_client:
            await point(database, link_id, primary.url)
            sdk = Client(base_url='http://mirror/api')
            sdk.session.mount('http://mirror/', ToTheApp(app_client, asyncio.get_running_loop()))
            url = f'{sdk.base_url}/samples/{sample_id}/media'
            answer = await asyncio.to_thread(sdk.session.get, url, params={'w': 32})
        assert (answer.status_code, answer.content) == (200, IMAGE)
        assert pauses == [7.0] and len(primary.asked) == 2

    registry_database(scenario)
