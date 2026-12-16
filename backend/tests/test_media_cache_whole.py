"""A file in the media cache is whole, or it is not there (contract g17): the builder's tests, which a test client
cannot make from outside, since it does not leave as a browser does.

The fault they guard: a raw S3 object streams to the client through an async generator that copies each chunk into a
temporary file. When the client left while the generator waited at its `yield`, nothing closed the generator; the
garbage collector freed it with the copy's file objects in one cycle, in no fixed order, and when the temporary's raw
file went first, what its writer still buffered was lost. Then the generator's `finally` ran at last and renamed the
temporary into place: an object no bigger than the write buffer was cached empty, one of 1 MiB and a little cut short
at 1 MiB. A temporary was left behind when the process stopped first, and a body closed by the collector gave its dead
connection back to the storage client's pool.
"""

import asyncio
import concurrent.futures
import contextlib
import gc
import inspect
import io
import os
import threading
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest
from botocore.exceptions import ClientError
from fastapi import HTTPException
from PIL import Image

from backend import main, media_cache
from backend.media_cache import CacheFill, write_cache
from backend.storage import StorageRoute

CHUNK = main._MEDIA_CHUNK_BYTES


class Inline:
    """The cache writers, run at once, so a test sees what they did when it hands them work."""

    def submit(self, fn, *args):
        future: concurrent.futures.Future = concurrent.futures.Future()
        try:
            future.set_result(fn(*args))
        except BaseException as error:  # pragma: no cover - surfaced through the future
            future.set_exception(error)
        return future


class Body:
    """A botocore StreamingBody over a stand-in connection: bytes, then b"". A body read or closed again after it was
    closed is what a body the collector closed did: its dead connection went back to the pool, so the store's next
    request fails."""

    def __init__(self, store, data, ends_after=None):
        self.store, self.data, self.position, self.closes = store, data, 0, 0
        self.ends_after = len(data) if ends_after is None else ends_after  # a body ending short, with no error
        self.closed = threading.Event()
        self.gate: threading.Event | None = None  # when set: each read after the first waits for it
        self.reading = threading.Event()  # set when a read waits at the gate

    def read(self, amt=None):
        if self.closes:
            self.store.dead = True
            return b''
        if self.gate is not None and self.position:
            self.reading.set()
            self.gate.wait(10)
            self.gate.clear()
        end = self.ends_after if amt is None else min(self.ends_after, self.position + amt)
        chunk, self.position = self.data[self.position : end], max(self.position, end)
        return chunk

    def close(self):
        self.closes += 1
        if self.closes > 1:
            self.store.dead = True
        self.closed.set()


class Store:
    """An S3 client standing in for storage, and what was asked of it. `hold`: get_object waits for it (storage still
    answering); `entered` is set once a get_object has begun, `answered` once one has given its body. `length_fails`:
    the question of an object's length (a one-byte ranged read) answers 500. `ends_after`: the body of a whole read
    of a key ends after that many bytes, with no error, its length still the whole object's. An empty object refuses
    a byte range, as S3 does (InvalidRange)."""

    def __init__(self, objects):
        self.objects, self.bodies, self.ranges, self.dead = objects, [], [], False
        self.hold: threading.Event | None = None
        self.entered = threading.Event()
        self.answered = threading.Event()
        self.length_fails = False
        self.ends_after: dict[str, int] = {}

    def get_object(self, Bucket, Key, Range=None):
        if self.dead:
            raise ConnectionError('a dead connection from the pool')
        self.entered.set()
        if self.hold is not None:
            self.hold.wait(10)
        data = self.objects[Key]
        answer = {'ContentType': 'image/png'}
        if Range is not None:
            self.ranges.append((Key, Range))
            if self.length_fails:
                error = {'Error': {'Code': 'InternalError'}, 'ResponseMetadata': {'HTTPStatusCode': 500}}
                raise ClientError(error, 'GetObject')
            if not data:
                error = {'Error': {'Code': 'InvalidRange'}, 'ResponseMetadata': {'HTTPStatusCode': 416}}
                raise ClientError(error, 'GetObject')
            first, last = (int(part) for part in Range.removeprefix('bytes=').split('-'))
            answer['ContentRange'] = f'bytes {first}-{last}/{len(data)}'
            data = data[first : last + 1]
        body = Body(self, data, None if Range is not None else self.ends_after.get(Key))
        self.bodies.append(body)
        self.answered.set()
        return {**answer, 'Body': body, 'ContentLength': len(data)}


@pytest.fixture
def media(monkeypatch, tmp_path):
    """serve_media for one sample at a time, on a bucket this dataset may read through `store`. The questions of an
    object's length run on threads of this test's own, ended with it (a thread left behind would make a later test
    that forks a process run with threads)."""
    questions = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix='test-length-question')
    monkeypatch.setattr(main, '_LENGTH_QUESTIONS', questions)
    for key, name in [('CROP_CACHE_PATH', 'crop'), ('COMPOSITE_CACHE_PATH', 'composite'), ('S3_LOCAL_PATH', 's3')]:
        monkeypatch.setattr(main, key, str(tmp_path / name))
    monkeypatch.setattr(main, '_CACHE_MAX_BYTES', 100_000_000)
    monkeypatch.setattr(main, '_CACHE_WRITERS', Inline())
    monkeypatch.setattr(main, 'get_optional_user', AsyncMock(return_value={'id': 1, 'role': 'admin'}))
    monkeypatch.setattr(main, 'check_dataset_access', AsyncMock())
    monkeypatch.setattr(main, '_readable_here', AsyncMock(return_value=True))  # not a mirror's
    monkeypatch.setattr(main, 'route_s3_bucket', AsyncMock(return_value=StorageRoute(7, None)))
    store = Store({})
    backend = Mock(get_s3_client=AsyncMock(return_value=store))
    monkeypatch.setattr(main, 'backend_for_route', AsyncMock(return_value=backend))

    def sample(key):
        path = f's3://images/{key}'
        monkeypatch.setattr(main, 'db', Mock(fetchrow=AsyncMock(return_value={'dataset_id': 1, 'path': path})))

    yield Mock(store=store, sample=sample, root=tmp_path, folder=tmp_path / 's3' / '1' / 'images')
    questions.shutdown(wait=True)


def _request(sample_id=7):
    scope = {'type': 'http', 'method': 'GET', 'path': f'/api/samples/{sample_id}/media', 'headers': []}
    return scope, Mock(headers={})


async def _whole_answer(key):
    """The next request for `key`, answered whole through the same storage client: its status and body."""
    scope, request = _request()
    response = await main.serve_media(7, request)
    messages = []

    async def receive():
        await asyncio.Event().wait()

    async def send(message):
        messages.append(message)

    await response({**scope, 'asgi': {'spec_version': '2.4'}}, receive, send)
    return messages[0]['status'], b''.join(message.get('body', b'') for message in messages[1:])


def _files(folder: Path) -> dict[str, int]:
    return {path.name: path.stat().st_size for path in folder.rglob('*') if path.is_file()} if folder.exists() else {}


def _write_buffer_size(folder: Path) -> int:
    """The largest single write a file opened as the cache copy's temporary is (Path.open('wb')) keeps in its buffer,
    unwritten, on this Python and this file system: found by writing to such files, not written down."""
    held, written_through = 0, 16 * 1024 * 1024
    while written_through - held > 1:
        size = (held + written_through) // 2
        probe = folder / f'probe-{size}'
        with probe.open('wb') as output:
            output.write(b'x' * size)
            kept_in_buffer = os.fstat(output.fileno()).st_size == 0
        probe.unlink()
        if kept_in_buffer:
            held = size
        else:
            written_through = size
    return held


# --- 7. The cause ---


async def test_a_copy_left_to_the_collector_is_never_committed_empty_or_cut_short(media, monkeypatch, tmp_path):
    # The generator advanced to its yield, then left there and dropped inside a cycle, as when the client left while
    # it waited at its yield; the collector run, the loop let run (its async-generator hook closes the generator,
    # whose `finally` ends the copy), the file read. On the code before this fix the small object was committed
    # empty and the larger one cut short at 1 MiB; now each is whole, or there is no file.
    buffer = _write_buffer_size(tmp_path)
    assert buffer > 0, 'this Python writes a file opened so straight through: nothing can be lost from a buffer'
    small = buffer // 2 or 1  # all of it in the buffer
    larger = CHUNK + (buffer // 2 or 1)  # 1 MiB straight to the disk, the last piece in the buffer
    finished = asyncio.Event()
    finish, loop = main._S3MediaBody.finish, asyncio.get_running_loop()

    def finish_and_tell(stream, keep):
        finish(stream, keep)
        loop.call_soon_threadsafe(finished.set)

    monkeypatch.setattr(main._S3MediaBody, 'finish', finish_and_tell)
    for name, size in [('small.png', small), ('larger.png', larger)]:
        data = os.urandom(size)
        media.store.objects[name] = data
        cached = str(media.folder / name)
        stream = main._S3MediaBody(media.store.get_object(Bucket='images', Key=name)['Body'])
        first = stream.read()  # as the route reads the first chunk with the answer
        chunks = main._s3_media_chunks(stream, first, cached, size)
        for _ in range(-(-size // CHUNK)):
            await anext(chunks)  # to the yield of its last chunk: the copy holds every byte, the last ones buffered
        holder = {'chunks': chunks}
        holder['self'] = holder
        finished.clear()
        del chunks, stream, first, holder
        gc.collect()
        await asyncio.wait_for(finished.wait(), 10)
        on_disk = _files(media.folder).get(name)
        assert on_disk in (None, size), f'{name}: {on_disk} bytes cached of {size}'
        assert not [file for file in _files(media.folder) if file.endswith('.tmp')]


# --- 8. The answer's endings ---


def _parked_at_its_yield():
    """A client that takes the answer's start, then does not take its body (each body message waits, as behind the
    CSRF middleware's hand-over), and then leaves: Starlette cancels the sending, outside the generator."""
    sending = asyncio.Event()

    async def send(message):
        if message['type'] == 'http.response.body':
            sending.set()
            await asyncio.Event().wait()

    async def receive():
        await sending.wait()
        return {'type': 'http.disconnect'}

    return send, receive


async def test_a_client_gone_while_the_generator_waits_at_its_yield(media):
    data = os.urandom(3 * CHUNK)
    media.store.objects['a.jpg'] = data
    media.sample('a.jpg')
    scope, request = _request()
    response = await main.serve_media(7, request)
    send, receive = _parked_at_its_yield()
    await asyncio.wait_for(response({**scope, 'asgi': {'spec_version': '2.3'}}, receive, send), 10)
    # The answer's own end ended the copy (the rest read in, as before) and closed the body, once, while all was alive.
    [body] = media.store.bodies
    assert body.closes == 1
    assert inspect.getasyncgenstate(response.body_iterator) == inspect.AGEN_CLOSED
    assert _files(media.folder) == {'a.jpg': len(data)}
    assert await _whole_answer('a.jpg') == (200, data)
    assert not media.store.dead


async def test_an_answer_cancelled_before_it_takes_its_first_chunk(media):
    data = os.urandom(CHUNK + 10)
    media.store.objects['a.jpg'] = data
    media.sample('a.jpg')
    scope, request = _request()
    response = await main.serve_media(7, request)
    blocked = asyncio.Event()

    async def send(message):  # the answer's start is never taken
        blocked.set()
        await asyncio.Event().wait()

    async def receive():
        await asyncio.Event().wait()

    answering = asyncio.create_task(response({**scope, 'asgi': {'spec_version': '2.3'}}, receive, send))
    await asyncio.wait_for(blocked.wait(), 10)
    answering.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await answering
    [body] = media.store.bodies
    assert body.closes == 1 and _files(media.folder) == {}  # no copy was begun: nothing to keep, no temporary
    assert await _whole_answer('a.jpg') == (200, data)
    assert not media.store.dead


async def test_a_request_cancelled_while_storage_answers_in_its_thread(media):
    data = os.urandom(5000)
    media.store.objects['a.jpg'] = data
    media.sample('a.jpg')
    media.store.hold = threading.Event()
    asking = asyncio.create_task(main.serve_media(7, _request()[1]))
    assert await asyncio.to_thread(media.store.entered.wait, 10)
    asking.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await asking
    media.store.hold.set()  # storage answers now, to nobody
    assert await asyncio.to_thread(media.store.answered.wait, 10)
    [body] = media.store.bodies
    assert await asyncio.to_thread(body.closed.wait, 10)  # closed when that call ended
    assert body.closes == 1 and _files(media.folder) == {}
    media.store.hold = None
    assert await _whole_answer('a.jpg') == (200, data)
    assert not media.store.dead


# --- 9. The commit's guard ---


def test_a_copy_is_committed_only_when_whole_on_disk(tmp_path):
    roots = (str(tmp_path),)

    def copy(name, length, data):
        fill = CacheFill(str(tmp_path / name), roots, 10**9, length)
        fill.write(data)
        return fill

    # Its file closed under it (as the collector closed the raw file first): the buffered bytes never reached the disk.
    closed_under = copy('closed', 500, b'x' * 500)
    closed_under.output.raw.close()
    assert closed_under.commit() is False
    # Its size on disk is not the length storage gave: fewer bytes, more bytes.
    assert copy('short', 1000, b'x' * 500).commit() is False
    assert copy('long', 100, b'x' * 500).commit() is False
    # Empty: never kept, whatever the length says.
    assert copy('empty', 0, b'').commit() is False
    assert _files(tmp_path) == {}  # none renamed, no temporary left
    assert copy('whole', 500, b'x' * 500).commit() is True
    assert _files(tmp_path) == {'whole': 500}
    write_cache(str(tmp_path / 'nothing'), b'', roots, 10**9)  # an empty body is never written either
    assert _files(tmp_path) == {'whole': 500}


# --- 10. The stop ---


async def test_the_stop_waits_for_a_copy_in_hand_and_drops_one_still_reading(media, monkeypatch):
    monkeypatch.setattr(main, '_CACHE_STOPPING', threading.Event())
    writers = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    monkeypatch.setattr(main, '_CACHE_WRITERS', writers)
    try:
        await _stop_with_copies_in_hand(media, monkeypatch)
    finally:
        writers.shutdown(wait=True, cancel_futures=True)


def _streaming(media, name, data):
    """A raw object's stream with its first chunk read and its copy begun, as the answer begins it."""
    media.store.objects[name] = data
    stream = main._S3MediaBody(media.store.get_object(Bucket='images', Key=name)['Body'])
    first = stream.read()
    stream.start_copy(str(media.folder / name), len(data), first)
    return stream


async def _stop_with_copies_in_hand(media, monkeypatch):
    # Reading: a large object whose client left after the first chunk; its rest is read from slow storage.
    reading_data = os.urandom(3 * CHUNK)
    reading = _streaming(media, 'reading.bin', reading_data)
    reading.body.gate = threading.Event()
    reading.hand_over(True)  # the client left: the copy is to get the rest
    assert await asyncio.to_thread(reading.body.reading.wait, 10)
    # In hand: an object read whole whose end waits behind a busy writer.
    whole_data = os.urandom(500)
    whole = _streaming(media, 'whole.png', whole_data)
    assert whole.read() == b''  # the object ended
    busy = threading.Event()
    main._cache_writer(busy.wait, 10)
    whole.hand_over(True)

    stopping = asyncio.create_task(main._stop_media_cache_writers())
    assert await asyncio.to_thread(main._CACHE_STOPPING.wait, 10)
    busy.set()  # the copy in hand gets its writer, and commits
    reading.body.gate.set()  # the read under way ends; no other begins
    await asyncio.wait_for(stopping, 10)
    files = _files(media.folder)
    assert files.get('whole.png') == len(whole_data)
    assert 'reading.bin' not in files and reading.body.closes == 1
    assert not [name for name in files if name.endswith('.tmp')], files


async def test_the_stop_is_bounded_by_a_read_storage_never_ends(media, monkeypatch):
    monkeypatch.setattr(main, '_CACHE_STOPPING', threading.Event())
    monkeypatch.setattr(main, '_CACHE_STOP_SECONDS', 0.5)
    writers = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    monkeypatch.setattr(main, '_CACHE_WRITERS', writers)
    stuck = _streaming(media, 'stuck.bin', os.urandom(3 * CHUNK))
    stuck.body.gate = threading.Event()
    try:
        stuck.hand_over(True)
        assert await asyncio.to_thread(stuck.body.reading.wait, 10)
        await asyncio.wait_for(main._stop_media_cache_writers(), 5)  # does not wait for the read to end
        assert _files(media.folder) == {}  # its temporary removed: nothing left behind
    finally:
        stuck.body.gate.set()
        writers.shutdown(wait=True)
    assert _files(media.folder) == {}  # and the read that ended later commits nothing


# --- Rule 5: nothing made from a source not read whole is written ---


def _picture(size_at_least: int) -> bytes:
    """A JPEG that renders even when cut after its own picture: a second image follows it, as phones write theirs
    (Pillow reads the first and stops), padded past `size_at_least` bytes."""
    first, second = io.BytesIO(), io.BytesIO()
    Image.new('RGB', (64, 48), 'red').save(first, format='JPEG')
    noise = np.random.default_rng(5).integers(0, 255, (1200, 1200, 3), dtype=np.uint8)
    Image.fromarray(noise).save(second, format='JPEG', quality=100)
    data = first.getvalue() + second.getvalue()
    while len(data) < size_at_least:
        data += second.getvalue()
    return data


async def test_a_thumbnail_is_never_written_from_a_copy_cut_short(media):
    data = _picture(CHUNK + 1000)
    media.store.objects['photo.jpg'] = data
    media.folder.mkdir(parents=True)
    crop = media.root / 'crop'

    # Storage answers the length: the copy cut at 1 MiB is a miss, the object is read whole, and what is made from it
    # is written.
    (media.folder / 'photo.jpg').write_bytes(data[:CHUNK])
    made = await main._serve_crop_resize(1, 1, 's3://images/photo.jpg', 'filepath', None, 64)
    assert made.status_code == 200 and made.background is not None
    await made.background()
    await asyncio.gather(*main._pending_cache_writes)  # the object read whole goes into the raw cache
    assert media.store.ranges == [('photo.jpg', 'bytes=0-0')]
    assert (media.folder / 'photo.jpg').read_bytes() == data  # the whole object replaced the copy
    assert len(_files(crop)) == 1

    # Storage fails the length question: the copy is used as it is, and nothing made from it is written.
    for path in crop.rglob('*.jpg'):
        path.unlink()
    (media.folder / 'photo.jpg').write_bytes(data[:CHUNK])
    media.store.length_fails = True
    made = await main._serve_crop_resize(1, 1, 's3://images/photo.jpg', 'filepath', None, 64)
    assert made.status_code == 200 and made.background is None
    assert _files(crop) == {} and (media.folder / 'photo.jpg').stat().st_size == CHUNK


def _encoded(kind: str) -> bytes:
    noise = np.random.default_rng(6).integers(0, 255, (600, 800, 3), dtype=np.uint8)
    picture, output = Image.fromarray(noise), io.BytesIO()
    if kind == 'PNG16':
        picture = Image.fromarray(np.random.default_rng(6).integers(0, 65535, (600, 800), dtype=np.uint16))
        kind = 'PNG'
    picture.save(output, format=kind)
    return output.getvalue()


@pytest.mark.parametrize('kind', ['JPEG', 'PNG', 'PNG16', 'TIFF', 'WEBP'])
async def test_the_renderers_refuse_a_picture_cut_inside_its_data(media, monkeypatch, kind):
    # What the renderers decode refuses a picture cut short inside its own data, so no thumbnail is made from it.
    cut = _encoded(kind)
    cut = cut[: len(cut) // 2]
    monkeypatch.setattr(main, '_fetch_media_bytes', AsyncMock(return_value=(cut, 'image/png')))
    with pytest.raises(HTTPException) as refused:
        await main._serve_crop_resize(1, 1, 's3://images/a', 'filepath', None, 64)
    assert refused.value.status_code in (400, 415)
    assert _files(media.root / 'crop') == {}


# --- Rule 5: a mirror's copy of its primary's file ---


def _primary(data: bytes, ranged: str, asked: list, ends: list):
    """A primary's media route as httpx sees it, for a one-byte ranged GET: `ranged` is how it answers one (206 with the
    length from a file it holds; 200 with the whole file streamed from storage, with its length or without; 500). A
    GET without a range gets the whole file. `asked` records each request's Range header; `ends` gets, for each 200
    answered to a ranged GET, whether its body was read to its end (the primary's copy of the object then whole)."""
    import httpx

    def streamed(with_length: bool) -> httpx.Response:
        record = len(ends)
        ends.append(False)

        async def body():
            for start in range(0, len(data), 64 * 1024):
                yield data[start : start + 64 * 1024]
            ends[record] = True  # reached only when the reader asks past the last chunk

        headers = {'content-type': 'image/png', **({'content-length': str(len(data))} if with_length else {})}
        return httpx.Response(200, content=body(), headers=headers)

    def answer(request: httpx.Request) -> httpx.Response:
        wanted = request.headers.get('range')
        asked.append(wanted)
        if wanted is None:
            return httpx.Response(200, content=data, headers={'content-type': 'image/png'})
        if ranged == '206':
            headers = {'content-type': 'image/png', 'content-range': f'bytes 0-0/{len(data)}'}
            return httpx.Response(206, content=data[:1], headers=headers)
        if ranged in ('200', '200-no-length'):
            return streamed(ranged == '200')
        return httpx.Response(500, json={'detail': 'storage is down'})

    return httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url='http://primary/api')


@pytest.mark.parametrize(
    'ranged,length,served,asked_after',
    [
        ('206', CHUNK + 1000, 'whole', ['bytes=0-0', None]),  # the length, then the file again
        ('200', CHUNK + 1000, 'whole', ['bytes=0-0']),  # the file, read whole in the question
        ('200-no-length', CHUNK + 1000, 'whole', ['bytes=0-0']),  # the same, without a Content-Length
        ('500', CHUNK + 1000, 'cut', ['bytes=0-0']),  # not checked: served as it is, nothing written
        ('206', CHUNK, 'whole', ['bytes=0-0']),  # an honest file of exactly 1 MiB: they agree
        ('200', CHUNK, 'whole', ['bytes=0-0']),  # the same, read whole: they agree, the copy is kept
    ],
)
async def test_a_mirror_s_copy_cut_short_is_checked_against_its_primary(
    monkeypatch,
    tmp_path,
    ranged,
    length,
    served,
    asked_after,
):
    data = os.urandom(length)
    asked: list = []
    ends: list = []
    monkeypatch.setattr(main, 'S3_LOCAL_PATH', str(tmp_path))
    monkeypatch.setattr(main, '_queue_media_cache', main._write_media_cache)  # written at once
    monkeypatch.setattr(main, '_primary_client', AsyncMock(return_value=_primary(data, ranged, asked, ends)))
    source = {'dataset_id': 5, 'origin_id': 7, 'origin_dataset_id': 1, 'url': 'http://primary/api'}
    first = await main._media_from_primary(source, 's3://images/a.png', {})
    assert first.body == data
    [copy] = list(tmp_path.rglob('*.png'))
    copy.write_bytes(data[:CHUNK])  # cut at 1 MiB, as the old fault cut them
    asked.clear()

    again = await main._media_from_primary(source, 's3://images/a.png', {})
    expected = {'whole': data, 'cut': data[:CHUNK]}
    assert again.body == expected[served]
    assert copy.read_bytes() == expected[served]  # replaced by the whole file, or kept as it is
    assert asked == asked_after
    # A primary's 200 is never closed after its headers: its body is read to its end.
    assert ends == ([True] if ranged.startswith('200') else [])


# --- Rule 5: an object now empty ---


async def test_a_copy_of_an_object_now_empty_is_removed(media):
    # Storage answers that a range cannot be met for the object: it is empty now. The copy cut at 1 MiB is removed,
    # not only left unreplaced (an empty object is never written again, so it would be asked about on every read, and
    # served whenever the question failed); the answer is the empty object, from storage.
    media.store.objects['gone.jpg'] = b''
    media.sample('gone.jpg')
    media.folder.mkdir(parents=True)
    (media.folder / 'gone.jpg').write_bytes(os.urandom(CHUNK))
    assert await _whole_answer('gone.jpg') == (200, b'')
    assert media.store.ranges == [('gone.jpg', 'bytes=0-0')]
    assert _files(media.folder) == {}
    media.store.length_fails = True  # no copy is left to ask about, nor to serve
    assert await _whole_answer('gone.jpg') == (200, b'')
    assert media.store.ranges == [('gone.jpg', 'bytes=0-0')] and _files(media.folder) == {}


# --- Rule 6: an answer made and never called ---


async def _dropped_answer(media, monkeypatch, data):
    """An answer to a raw S3 miss, made and then dropped uncalled inside a reference cycle, so that it goes only when
    the collector runs. The cache writers are real ones (their submit takes its locks); answered with them."""
    writers = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    monkeypatch.setattr(main, '_CACHE_WRITERS', writers)
    media.store.objects['a.jpg'] = data
    media.sample('a.jpg')
    answer = await main.serve_media(7, _request()[1])
    assert isinstance(answer, main._S3MediaResponse)
    holder: dict[str, object] = {'answer': answer}
    holder['self'] = holder
    return writers, holder


async def test_an_answer_made_and_never_called_closes_its_body(media, monkeypatch):
    # The answer's finalizer only asks the event loop to hand its stream over; the loop does that afterwards, outside
    # the collection, and a cache writer closes the body, once.
    handed_over: list[int] = []
    hand_over = main._S3MediaBody.hand_over

    def recorded(stream, keep):
        handed_over.append(threading.get_ident())
        hand_over(stream, keep)

    monkeypatch.setattr(main._S3MediaBody, 'hand_over', recorded)
    data = os.urandom(CHUNK + 10)
    writers, holder = await _dropped_answer(media, monkeypatch, data)
    try:
        del holder
        gc.collect()
        [body] = media.store.bodies
        assert handed_over == [] and body.closes == 0  # nothing done inside the collection
        assert await asyncio.to_thread(body.closed.wait, 10)
        assert handed_over == [threading.get_ident()]  # by the loop's thread, the test's
        assert body.closes == 1 and _files(media.folder) == {}  # never began a copy: no temporary
        assert await _whole_answer('a.jpg') == (200, data)
        assert not media.store.dead
    finally:
        writers.shutdown(wait=True)


async def test_a_dropped_answer_s_finalizer_takes_no_lock(media, monkeypatch):
    # A finalizer runs wherever the collector runs: here, on another thread, while the loop's thread holds the locks a
    # hand-over takes (a cache writer's submit, the jobs' set), as it does inside any hand-over. The collection ends
    # at once all the same; the body is closed once the loop's thread lets the locks go.
    writers, holder = await _dropped_answer(media, monkeypatch, os.urandom(5000))
    try:
        del holder
        gc.disable()  # no collection on the loop's thread meanwhile
        try:
            with writers._shutdown_lock, main._cache_writer_jobs_lock:
                collector = threading.Thread(target=gc.collect, name='collector')
                collector.start()
                collector.join(10)
                assert not collector.is_alive(), 'the finalizer waited for a lock its thread did not hold'
        finally:
            gc.enable()
        [body] = media.store.bodies
        assert await asyncio.to_thread(body.closed.wait, 10)
        assert body.closes == 1 and _files(media.folder) == {}
    finally:
        writers.shutdown(wait=True)


# --- Rule 9: a commit after the stop removed its temporary ---


def test_a_commit_after_the_stop_removed_its_temporary_is_dropped_quietly(tmp_path, caplog):
    copy = CacheFill(str(tmp_path / 'late'), (str(tmp_path),), 10**9, 500)
    copy.write(b'x' * 500)
    assert media_cache.drop_unfinished() >= 1  # the stop, after its wait
    with caplog.at_level('WARNING', logger='backend.media_cache'):
        assert copy.commit() is False  # its read ended late: nothing to rename, no error
    assert _files(tmp_path) == {}
    [line] = [record for record in caplog.records if 'late' in record.getMessage()]
    assert 'removed at the stop' in line.getMessage() and line.exc_info is None


# --- The whole read keeps rule 2 too ---


async def test_a_source_read_whole_but_short_of_its_length_is_not_cached(media):
    # A renderer's source is read whole. A body that ends short of the length storage gave, with no error (a store
    # that does not check it), is not written to the raw cache; the request answers as before (the decoder refuses the
    # cut picture), and the next request reads the object again.
    picture = io.BytesIO()
    Image.fromarray(np.random.default_rng(7).integers(0, 255, (400, 600, 3), dtype=np.uint8)).save(picture, 'JPEG')
    data = picture.getvalue()
    media.store.objects['photo.jpg'] = data
    media.store.ends_after['photo.jpg'] = len(data) // 2
    with pytest.raises(HTTPException) as refused:
        await main._serve_crop_resize(1, 1, 's3://images/photo.jpg', 'filepath', None, 64)
    assert refused.value.status_code in (400, 415)
    await asyncio.gather(*main._pending_cache_writes)
    assert _files(media.folder) == {} and _files(media.root / 'crop') == {}
    del media.store.ends_after['photo.jpg']
    made = await main._serve_crop_resize(1, 1, 's3://images/photo.jpg', 'filepath', None, 64)
    assert made.status_code == 200
    await asyncio.gather(*main._pending_cache_writes)
    assert len(media.store.bodies) == 2  # read again
    assert _files(media.folder) == {'photo.jpg': len(data)}
