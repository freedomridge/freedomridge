"""A cache file is whole, or it is not there (contract g17): the shared world of its spec tests, and rule 8's pins of
what stays as it is (the headers of a hit and of a miss). Written from the contract, not from the code, and tested
where a client meets it: the media route over HTTP, signed in with real API tokens (the region tests' world: a
database of its own per test, the app in the test's process). The other files, one topic each:
test_cache_file_spec_leaving.py (test 1, the client leaves), test_cache_file_spec_storage.py (test 2, storage
misbehaves), test_cache_file_spec_empty_file.py (test 3, an empty file found in a cache),
test_cache_file_spec_empty_object.py (test 4, a really empty object), test_cache_file_spec_cut_short.py (test 5, a
file cut short), test_cache_file_spec_temporaries.py (test 6, temporaries). Tests 7 to 10 are the builder's.

The world. The media caches live in the test's own folder (cache_file_seams.cache_roots), and every sample is an
`s3://cache-bucket/<key>` object of a stand-in object store (cache_file_seams.store) whose answers a test can cut
short, hold and count. The caches' files are found with cache_file_seams.cache_file, and a test reads them only after
cache_file_seams.settled says nothing handed to the caches is still in hand: never after a fixed sleep. A mirror is a
dataset of this same server following the primary dataset with its images option on, as the masks list tests make one
(its sync and its media asks reach the primary's real endpoints in process); the stand-in serves the primary's
dataset only, so the mirror cannot read the bucket itself and asks its primary, as a mirror without credentials for
it does.

The objects. A raw object (`raw_object`) is a JPEG by its first bytes, so it is served inline as image/jpeg, and its
bytes differ along its length, so a copy cut short is never equal to it; it is not a picture, and the raw tests never
decode it. Its key ends in .jpg, which keeps the full view off the reading of a 16-bit picture's header (a .png or a
.tif full view reads one). A picture (`photo`) is a JPEG of one flat colour, 600 x 300, made as long as a test needs by
comment segments that a decoder passes over; its thumbnail (w=256) is 256 x 128 of that colour.

A client that leaves (test 1) cannot be made with the suite's HTTP client (httpx's ASGI transport runs the app to the
end and gives the body whole: nothing in it closes a request early). `Visit` is a client that asks the app itself as
the server that runs it in production (uvicorn) does: the ASGI messages uvicorn sends, with its `spec_version` 2.3; a
client that leaves is what uvicorn tells the app when its connection is lost: the next `receive` answers
`http.disconnect`, and whatever the app sends after that is dropped. A client that stops reading is a `send` that does
not return until the client leaves (uvicorn's write waits while the connection's buffer is full).

Where the contract leaves a point open, these tests read it this way:
- Rule 8, "the headers of a hit and a miss" as they are today: a raw object's miss carries X-Cache MISS, its length
  as Content-Length (none when storage gave none), Cache-Control `private, max-age=3600`, nosniff and the sandbox CSP,
  and no validators; its hit carries X-Cache HIT, the file's length, Accept-Ranges, an ETag and a Last-Modified, the
  same Cache-Control and security headers, answers 304 to its own ETag and 206 to a range. A thumbnail's miss and hit
  carry the same ETag and `private, max-age=31536000, immutable`; an overlay's `private, max-age=3600` and X-Overlay;
  a mirror's miss no X-Cache, its hit X-Cache HIT. A healed file is answered as a miss (rules 4 and 5: the object is
  read again), with a miss's headers.
- "Whole": the file's bytes equal the object's (or the answer the cache keeps); "none": no file at that path.
"""

import asyncio
import io
import os
from collections.abc import Callable, Mapping
from typing import Any, Optional
from urllib.parse import urlencode

import httpx
import pytest
from PIL import Image

from backend import main
from backend.tests import cache_file_seams as seams
from backend.tests import test_regions_spec, test_upgrade_paths
from backend.tests.test_access_rule_spec import ADMIN
from backend.tests.test_follower_sync import sync
from backend.tests.test_kinds_for_speed_spec import the_mirror
from backend.tests.test_masks_list_spec_route import follow_with_images
from backend.tests.test_regions_spec import Regions, post

database = test_upgrade_paths.database
regions_world = test_regions_spec.regions_world
pytestmark = pytest.mark.skipif(
    not (os.getenv('FRIDGE_TEST_POSTGRES_DSN') and os.getenv('FRIDGE_TEST_POSTGRES_CONTAINER')),
    reason='Requires disposable PostgreSQL',
)

BUCKET = 'cache-bucket'
MIB = 1024 * 1024
COLOUR = (40, 120, 200)
SIZE = (600, 300)
THUMB: dict[str, Any] = {'w': 256}
THUMB_SIZE = (256, 128)
OVERLAY: dict[str, Any] = {'overlay': 'heat', 'w': 256}
FULL = 'private, max-age=3600'
IMMUTABLE = 'private, max-age=31536000, immutable'
SECURITY = {'x-content-type-options': 'nosniff', 'content-security-policy': 'sandbox'}


# --- Objects ---


def pattern(length: int) -> bytes:
    """`length` bytes repeating a run of 251 different bytes: a copy cut short, or shifted, is never equal."""
    run = bytes(range(251))
    return (run * (length // len(run) + 1))[:length]


def raw_object(length: int) -> bytes:
    """An object of exactly `length` bytes, a JPEG by its first bytes, not a picture (see the module's docstring)."""
    head = b'\xff\xd8\xff\xe0'
    return head[:length] + pattern(max(0, length - len(head)))


def photo(length: Optional[int] = None, colour: tuple[int, int, int] = COLOUR) -> bytes:
    """A JPEG of one flat colour (SIZE); with `length`, exactly that many bytes long, padded by comment segments (each
    a marker, a length, and at most 65533 bytes) right after its start, which a decoder passes over."""
    buffer = io.BytesIO()
    Image.new('RGB', SIZE, colour).save(buffer, format='JPEG', quality=95)
    plain = buffer.getvalue()
    if length is None:
        return plain
    needed = length - len(plain)
    segments = -(-needed // 65537)
    data = needed - 4 * segments
    assert needed >= 0 and data >= 0, (length, len(plain))
    parts = []
    for index in range(segments):
        size = data // segments + (1 if index < data % segments else 0)
        parts.append(b'\xff\xfe' + (size + 2).to_bytes(2, 'big') + b'\x00' * size)
    padded = plain[:2] + b''.join(parts) + plain[2:]
    assert len(padded) == length
    return padded


def heatmap(value: int = 200) -> bytes:
    """A heatmap of one value, the size of `photo`'s picture, as a one-channel PNG."""
    buffer = io.BytesIO()
    Image.new('L', SIZE, value).save(buffer, format='PNG')
    return buffer.getvalue()


def the_right_picture(body: bytes, size: tuple[int, int] = THUMB_SIZE) -> None:
    """`body` decodes to a picture of `size` whose colour is `photo`'s (within what JPEG changes)."""
    with Image.open(io.BytesIO(body)) as image:
        image.load()
        rgb = image.convert('RGB')
    assert rgb.size == size, rgb.size
    found = rgb.getpixel((rgb.width // 2, rgb.height // 2))
    assert isinstance(found, tuple) and all(abs(a - b) <= 6 for a, b in zip(found, COLOUR)), found


# --- The world ---


def world(r: Regions) -> seams.Store:
    """The media caches in this test's own folder, and the stand-in store of BUCKET (empty, serving any dataset)."""
    seams.cache_roots(r.monkeypatch, r.folder / 'caches')
    return seams.store(r.monkeypatch, BUCKET)


def path_of(key: str) -> str:
    return f's3://{BUCKET}/{key}'


async def bucket_dataset(
    r: Regions,
    s: seams.Store,
    objects: dict[str, bytes],
    *,
    name: str = 'cached',
    metadata: Optional[dict[str, dict[str, Any]]] = None,
) -> tuple[int, dict[str, int]]:
    """A dataset made through the API with a sample `s3://cache-bucket/<key>` for each object, which the store then
    holds; with `metadata`, what each sample carries, by key. Its id, and its samples' ids by key."""
    s.objects.update(objects)
    made = await post(r, '/api/datasets', {'name': name})
    assert made.status_code == 200, made.text
    dataset_id = int(made.json()['id'])
    sent = [{'filepath': path_of(key), 'metadata': (metadata or {}).get(key, {})} for key in objects]
    added = await post(r, f'/api/datasets/{dataset_id}/samples', {'samples': sent})
    assert added.status_code == 200, added.text
    return dataset_id, dict(zip(objects, (int(sample_id) for sample_id in added.json()['ids'])))


async def add_sample(r: Regions, dataset_id: int, key: str) -> int:
    """One more sample `s3://cache-bucket/<key>` in the dataset (the store need not hold it): its id."""
    added = await post(r, f'/api/datasets/{dataset_id}/samples', {'samples': [{'filepath': path_of(key)}]})
    assert added.status_code == 200, added.text
    [sample_id] = added.json()['ids']
    return int(sample_id)


async def mirrored(r: Regions, s: seams.Store, objects: dict[str, bytes]) -> tuple[dict[str, int], dict[str, int]]:
    """A primary dataset of the objects, and a mirror of it on this same server with its images option on, synced.
    The store serves the primary's dataset only. Returns the primary's sample ids and the mirror's, by key."""
    primary_id, ids = await bucket_dataset(r, s, objects, name='primary')
    s.datasets = {primary_id}
    link_id, _ = await follow_with_images(r, primary_id)
    await sync(r.database, link_id)
    mirror_id = await the_mirror(r, primary_id)
    rows = await r.database.fetch('SELECT sample_id, origin_id FROM mirror_samples WHERE dataset_id = $1', mirror_id)
    copies = {row['origin_id']: row['sample_id'] for row in rows}
    main._primary_clients.clear()  # one client per primary and event loop: none of an earlier test's loop
    return ids, {key: copies[sample_id] for key, sample_id in ids.items()}


async def media(
    r: Regions,
    sample_id: int,
    *,
    user: int = ADMIN,
    headers: Optional[dict[str, str]] = None,
    **params: Any,
) -> httpx.Response:
    """GET /api/samples/{sample_id}/media with `params`, signed in as `user`, with `headers` besides."""
    sent = {'Authorization': f'Bearer {r.tokens[user]}', **(headers or {})}
    return await r.client.get(f'/api/samples/{sample_id}/media', params=params, headers=sent)


async def kept(kind: str, sample_id: int, params: dict[str, Any], media_type: str = 'image/jpeg') -> Optional[bytes]:
    """What the cache `kind` holds for that answer once nothing handed to the caches is in hand: the file's bytes, or
    None when it holds no file."""
    await seams.settled()
    path = await seams.cache_file(kind, sample_id, params, media_type)
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


# --- Rule 8: the headers of a hit and a miss, as today ---


def raw_miss(headers: Mapping[str, str], length: Optional[int]) -> None:
    """A raw object's miss, as today: X-Cache MISS, its length (none when storage gave none), no validators."""
    assert headers.get('x-cache') == 'MISS', dict(headers)
    assert headers.get('content-type') == 'image/jpeg', dict(headers)
    assert headers.get('cache-control') == FULL, dict(headers)
    assert headers.get('content-length') == (None if length is None else str(length)), dict(headers)
    for name, value in SECURITY.items():
        assert headers.get(name) == value, (name, dict(headers))
    for name in ('etag', 'last-modified', 'accept-ranges'):
        assert name not in headers, (name, dict(headers))


def raw_hit(headers: Mapping[str, str], length: int) -> None:
    """A raw object's hit, as today: X-Cache HIT, the file's length, ranges, an ETag and a Last-Modified."""
    assert headers.get('x-cache') == 'HIT', dict(headers)
    assert headers.get('content-type') == 'image/jpeg', dict(headers)
    assert headers.get('cache-control') == FULL, dict(headers)
    assert headers.get('content-length') == str(length), dict(headers)
    assert headers.get('accept-ranges') == 'bytes', dict(headers)
    assert headers.get('etag') and headers.get('last-modified'), dict(headers)
    for name, value in SECURITY.items():
        assert headers.get(name) == value, (name, dict(headers))


def thumbnail_headers(headers: Mapping[str, str], cache: str) -> None:
    """A thumbnail's answer, as today: a JPEG with its ETag, kept by the browser for good."""
    assert headers.get('x-cache') == cache, dict(headers)
    assert headers.get('content-type') == 'image/jpeg', dict(headers)
    assert headers.get('cache-control') == IMMUTABLE, dict(headers)
    assert (headers.get('etag') or '').startswith('"'), dict(headers)


def overlay_headers(headers: Mapping[str, str], cache: str) -> None:
    """An overlay's answer, as today: a JPEG kept by the browser for an hour, naming its overlay, with no ETag."""
    assert headers.get('x-cache') == cache, dict(headers)
    assert headers.get('content-type') == 'image/jpeg', dict(headers)
    assert headers.get('cache-control') == FULL, dict(headers)
    assert headers.get('x-overlay') == 'heat', dict(headers)
    assert 'etag' not in headers, dict(headers)


def mirror_headers(headers: Mapping[str, str], hit: bool, thumbnail: bool) -> None:
    """A mirror's answer, as today: its miss without X-Cache, its hit X-Cache HIT."""
    assert headers.get('x-cache') == ('HIT' if hit else None), dict(headers)
    assert headers.get('content-type') == 'image/jpeg', dict(headers)
    assert headers.get('cache-control') == (IMMUTABLE if thumbnail else FULL), dict(headers)
    for name, value in SECURITY.items():
        assert headers.get(name) == value, (name, dict(headers))


def test_rule_8_a_raw_objects_miss_and_hit_answer_with_todays_headers(regions_world):
    """Rule 8 (a pin): a raw object's miss and hit carry today's headers; the hit answers its own ETag with 304 and a
    range with 206; the miss leaves the whole object in the raw cache."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        data = raw_object(40_000)
        _, ids = await bucket_dataset(r, s, {'photo.jpg': data})
        sample = ids['photo.jpg']

        miss = await media(r, sample)
        assert (miss.status_code, miss.content) == (200, data)
        raw_miss(miss.headers, len(data))
        assert await kept(seams.RAW, sample, {}) == data

        hit = await media(r, sample)
        assert (hit.status_code, hit.content) == (200, data)
        raw_hit(hit.headers, len(data))
        assert len(s.reads_of('photo.jpg')) == 1

        same = await media(r, sample, headers={'If-None-Match': hit.headers['etag']})
        assert (same.status_code, same.content) == (304, b'')
        for name in ('etag', 'last-modified', 'cache-control'):
            assert same.headers.get(name) == hit.headers[name], name

        ranged = await media(r, sample, headers={'Range': 'bytes=10-19'})
        assert (ranged.status_code, ranged.content, ranged.headers.get('x-cache')) == (206, data[10:20], 'HIT')

    regions_world(scenario)


def test_rule_8_a_thumbnails_and_an_overlays_miss_and_hit_answer_with_todays_headers(regions_world):
    """Rule 8 (a pin): a thumbnail's and an overlay's miss and hit carry today's headers and the same bytes, and each
    leaves its file in its cache."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        heat = {'heat': {'type': 'heatmap', 'map_path': path_of('heat.png'), 'range': [0, 255]}}
        _, ids = await bucket_dataset(
            r,
            s,
            {'photo.jpg': photo(), 'heat.png': heatmap()},
            metadata={'photo.jpg': heat},
        )
        sample = ids['photo.jpg']

        miss = await media(r, sample, **THUMB)
        assert miss.status_code == 200, miss.text
        thumbnail_headers(miss.headers, 'MISS')
        the_right_picture(miss.content)
        assert await kept(seams.CROP, sample, THUMB) == miss.content
        hit = await media(r, sample, **THUMB)
        assert (hit.status_code, hit.content) == (200, miss.content)
        thumbnail_headers(hit.headers, 'HIT')
        assert hit.headers['etag'] == miss.headers['etag']

        miss = await media(r, sample, **OVERLAY)
        assert miss.status_code == 200, miss.text
        overlay_headers(miss.headers, 'MISS')
        assert await kept(seams.COMPOSITE, sample, OVERLAY) == miss.content
        hit = await media(r, sample, **OVERLAY)
        assert (hit.status_code, hit.content) == (200, miss.content)
        overlay_headers(hit.headers, 'HIT')

    regions_world(scenario)


@pytest.mark.parametrize('params', [{}, THUMB], ids=['full', 'thumbnail'])
def test_rule_8_a_mirrors_miss_and_hit_answer_with_todays_headers(regions_world, params):
    """Rule 8 (a pin): a mirror's miss (asked of its primary) and hit (its own copy) carry today's headers and the
    same bytes, and the miss leaves the primary's answer in the mirror's cache."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        data = photo()
        _, copies = await mirrored(r, s, {'photo.jpg': data})
        sample = copies['photo.jpg']

        miss = await media(r, sample, **params)
        assert miss.status_code == 200, miss.text
        mirror_headers(miss.headers, hit=False, thumbnail=bool(params))
        if params:
            the_right_picture(miss.content)
        else:
            assert miss.content == data
        assert await kept(seams.MIRROR, sample, params) == miss.content
        reads = len(s.reads)
        hit = await media(r, sample, **params)
        assert (hit.status_code, hit.content) == (200, miss.content)
        mirror_headers(hit.headers, hit=True, thumbnail=bool(params))
        assert len(s.reads) == reads

    regions_world(scenario)


# --- A client that can leave ---


class Visit:
    """One GET of the media route by a client that may leave or stop reading, the app run as uvicorn runs it (see the
    module's docstring). What reached the client is kept: the status and headers (None and {} until they came), the
    body's bytes, whether the answer's last message came (`complete`), and the error the app ended with, if any (the
    server's to log: a client never sees it).

    `leave_when(visit)` is asked after each message reaches the client; when it says so, the client leaves at once.
    `stop_when(visit)` likewise: the client then stops reading, and the server's write waits until the client leaves
    (`stopped` is set). The test may also make it leave with `leave()` at any moment."""

    def __init__(
        self,
        r: Regions,
        sample_id: int,
        params: dict[str, Any],
        *,
        user: int = ADMIN,
        leave_when: Optional[Callable[['Visit'], bool]] = None,
        stop_when: Optional[Callable[['Visit'], bool]] = None,
    ):
        path = f'/api/samples/{sample_id}/media'
        self.scope = {
            'type': 'http',
            'asgi': {'version': '3.0', 'spec_version': '2.3'},
            'http_version': '1.1',
            'method': 'GET',
            'scheme': 'http',
            'path': path,
            'raw_path': path.encode(),
            'root_path': '',
            'query_string': urlencode(params).encode(),
            'headers': [(b'host', b'test'), (b'authorization', f'Bearer {r.tokens[user]}'.encode())],
            'client': ('127.0.0.1', 123),
            'server': ('test', 80),
            'state': {},
        }
        self.leave_when, self.stop_when = leave_when, stop_when
        self.status: Optional[int] = None
        self.headers: dict[str, str] = {}
        self.body = bytearray()
        self.complete = False
        self.error: Optional[BaseException] = None
        self.left = asyncio.Event()
        self.stopped = asyncio.Event()
        self.over = asyncio.Event()  # the client left, or the answer is complete: receive answers http.disconnect
        self.asked = False

    def leave(self) -> None:
        # In uvicorn's order on a lost connection: the waiting receive is woken first, then a write that waits.
        self.over.set()
        self.left.set()

    async def receive(self) -> dict[str, Any]:
        if not self.asked:
            self.asked = True
            return {'type': 'http.request', 'body': b'', 'more_body': False}
        await self.over.wait()
        return {'type': 'http.disconnect'}

    async def send(self, message: Mapping[str, Any]) -> None:
        if self.left.is_set():
            return  # the connection is lost: what the app sends goes nowhere
        if message['type'] == 'http.response.start':
            self.status = message['status']
            self.headers = {
                name.decode('latin-1').lower(): value.decode('latin-1') for name, value in message.get('headers', [])
            }
        elif message['type'] == 'http.response.body':
            self.body += message.get('body', b'')
            if not message.get('more_body', False):
                self.complete = True
                self.over.set()
        if self.leave_when is not None and self.leave_when(self):
            self.leave()
        elif self.stop_when is not None and not self.stopped.is_set() and self.stop_when(self):
            self.stopped.set()
            await self.left.wait()

    async def run(self, seconds: float = 60.0) -> 'Visit':
        """The request, to its end in the app (bounded: an app still running after `seconds` fails the test)."""
        try:
            await asyncio.wait_for(main.app(self.scope, self.receive, self.send), seconds)
        except TimeoutError:
            raise AssertionError(f'the app did not end within {seconds} s of the request') from None
        except Exception as error:  # the server's to log, after the answer started or the client left
            self.error = error
        return self
