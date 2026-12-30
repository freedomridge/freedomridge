"""AWS clients are made off the event loop, one at a time in the process, once for a storage configuration.

Making a boto3 client looks for credentials, and with none configured boto3 waits out the machine's metadata service
(about two seconds). Made on the event loop, that held up every other request of the process. These tests stand in
for boto3.client (no request leaves the process, and no AWS setup of the machine is read: HOME and the AWS files are
empty temporary ones) and show:

- makings never overlap, of any configuration or kind, on any event loop of the process (one threading lock);
- a client made is returned as it is, without a thread;
- a waiter that gives up leaves the making to the others, and a making that raises is tried again;
- the helpers the job runner shares with the API make their clients in a thread too;
- nothing makes a client by reading an attribute, and every making goes through the lock;
- a two-second making holds only its own request on each route that makes one, ten first requests at once make one
  client, and a request whose client exists pays no thread for it. Lines starting with "AWSBUILD|" are the numbers
  (run with -s).
"""

import ast
import asyncio
import concurrent.futures
import contextlib
import gc
import io
import mimetypes
import os
import statistics
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest
from botocore.exceptions import ClientError, PartialCredentialsError
from PIL import Image

CONFIG_ID = 9101
BUCKET = 'images'
UPDATED_AT = datetime(2026, 12, 8, tzinfo=timezone.utc)
STALL_SECONDS = 2.0
APP_VARS = ('S3_ACCESS_KEY_ID', 'S3_SECRET_ACCESS_KEY', 'S3_BUCKET', 'S3_ENDPOINT_URL', 'STORAGE_TYPE', 'FRIDGE_CONFIG')
PROXY_VARS = ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy', 'ALL_PROXY', 'all_proxy')
LAUNCHER = {
    'enabled': True,
    'region': 'us-east-1',
    'access_key_id': None,
    'secret_access_key_encrypted': None,
    'instance_type': 'r7g.2xlarge',
    'server_url': 'https://fr.example.com',
    'image': None,
    'idle_minutes': 10,
    'subnet_id': None,
    'security_group_ids': None,
}


def say(*parts):
    print('AWSBUILD|', *parts, flush=True)


def _jpeg():
    output = io.BytesIO()
    Image.new('RGB', (64, 48), 'red').save(output, format='JPEG')
    return output.getvalue()


def _deep_png():
    output = io.BytesIO()
    Image.fromarray(np.full((32, 32), 40000, dtype=np.uint16)).save(output, format='PNG')
    return output.getvalue()


JPEG = _jpeg()


# --- The sandbox: no AWS setup of the machine is read, no request leaves the process --------------------------------


@pytest.fixture
def sandbox(monkeypatch, tmp_path):
    for name in list(os.environ):
        if name.startswith('AWS_') or name in ('BOTO_CONFIG', *PROXY_VARS, *APP_VARS):
            monkeypatch.delenv(name, raising=False)
    home = tmp_path / 'home'
    home.mkdir()
    (tmp_path / 'aws-config').write_text('')
    (tmp_path / 'aws-credentials').write_text('')
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('AWS_CONFIG_FILE', str(tmp_path / 'aws-config'))
    monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', str(tmp_path / 'aws-credentials'))
    monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')
    monkeypatch.setenv('FRIDGE_CONFIG', str(tmp_path / 'no-fridge-config'))
    import boto3

    monkeypatch.setattr(boto3, 'DEFAULT_SESSION', None)
    # Imported only now, with the sandbox in place: the module's own backend reads its settings at import.
    from backend import storage

    monkeypatch.setattr(storage, '_backend_cache', {})
    return tmp_path


@dataclass
class Making:
    service: str
    thread: str
    began: float
    ended: float
    lock_held: bool
    loop_turned: Optional[bool]  # while the making was under way; None where nobody asked


class Makings:
    """boto3.client, stood in for. Each making is recorded (its service, its thread, when it began and ended, whether
    the process's making lock was held), takes `seconds`, waits for `hold` when one is set, raises `fail` when set,
    and gives a stand-in client. With `loop` set, it asks that loop for a turn first and waits for it, `patience`
    seconds at most: a loop that something holds until the making is over cannot answer. The stand-in clients answer
    from `objects` ({key: bytes}) and record each call and its thread in `calls`; the storage Test's two calls take
    `call_seconds` each."""

    def __init__(self, lock):
        self.lock = lock
        self.seconds = 0.0
        self.call_seconds = 0.0
        self.hold = None
        self.loop, self.patience = None, 30.0
        self.fail = None
        self.begun = 0
        self.records = []
        self.calls = []
        self.objects = {}
        self.guard = threading.Lock()

    def __call__(self, *args, **kwargs):
        service = args[0] if args else kwargs['service_name']
        began = time.perf_counter()
        lock_held = self.lock.locked()
        with self.guard:
            self.begun += 1
        if self.hold is not None:
            self.hold.wait(10)
        turned = None
        if self.loop is not None:
            turn = threading.Event()
            self.loop.call_soon_threadsafe(turn.set)
            turned = turn.wait(self.patience)
        if self.seconds:
            time.sleep(self.seconds)
        thread, ended = threading.current_thread().name, time.perf_counter()
        with self.guard:
            self.records.append(Making(service, thread, began, ended, lock_held, turned))
        if self.fail is not None:
            raise self.fail
        return StandInEC2(self) if service == 'ec2' else StandInS3(self)

    def called(self, name):
        with self.guard:
            self.calls.append((name, threading.current_thread().name))


class Body:
    def __init__(self, data):
        self.data, self.position = data, 0

    def read(self, amt=None):
        end = len(self.data) if amt is None else min(len(self.data), self.position + amt)
        chunk, self.position = self.data[self.position : end], end
        return chunk

    def close(self):
        pass


class StandInS3:
    def __init__(self, makings):
        self.makings = makings

    def get_object(self, Bucket, Key, Range=None):
        self.makings.called('get_object')
        data = self.makings.objects[Key]
        answer = {'ContentType': mimetypes.guess_type(Key)[0] or 'application/octet-stream'}
        if Range is not None:
            start, end = (int(value) for value in Range.removeprefix('bytes=').split('-'))
            end = min(end, len(data) - 1)
            answer['ContentRange'] = f'bytes {start}-{end}/{len(data)}'
            data = data[start : end + 1]
        return {**answer, 'Body': Body(data), 'ContentLength': len(data)}

    def get_bucket_location(self, Bucket):
        self.makings.called('get_bucket_location')
        time.sleep(self.makings.call_seconds)
        return {'LocationConstraint': None}

    def list_objects_v2(self, Bucket, MaxKeys):
        self.makings.called('list_objects_v2')
        time.sleep(self.makings.call_seconds)
        return {'Contents': [{'Key': key} for key in sorted(self.makings.objects)[:MaxKeys]]}


class StandInEC2:
    def __init__(self, makings):
        self.makings = makings

    def describe_instance_types(self, InstanceTypes):
        self.makings.called('describe_instance_types')
        return {'InstanceTypes': [{'ProcessorInfo': {'SupportedArchitectures': ['arm64']}}]}

    def run_instances(self, **request):
        self.makings.called('run_instances')
        raise ClientError({'Error': {'Code': 'DryRunOperation', 'Message': 'would have succeeded'}}, 'RunInstances')


@pytest.fixture
def makings(sandbox, monkeypatch):
    import boto3

    from backend import storage

    stand_in = Makings(storage._MAKING)
    monkeypatch.setattr(boto3, 'client', stand_in)
    yield stand_in
    if stand_in.hold is not None:
        stand_in.hold.set()  # a making a failed test left waiting ends with it


def config_row(bucket, key_id=None, public=False):
    return {
        'bucket_name': bucket,
        'region': 'us-east-1',
        'access_key_id': key_id,
        'endpoint_url': None,
        'is_public_bucket': public,
    }


TEST_ROW = {**config_row(BUCKET), 'secret_access_key_encrypted': None}  # the storage page's Test reads this


def new_backend(bucket):
    from backend.storage import StorageBackend, StorageConfig

    return StorageBackend(StorageConfig.from_db_row(config_row(bucket), None))


class FakeSource:
    """A pool for storage's routing (route_s3_bucket, backend_for_route): one storage configuration without keys
    that serves BUCKET to every dataset. Each read yields to the loop, as a query does."""

    def __init__(self, config_id=CONFIG_ID, bucket=BUCKET):
        self.config_id, self.bucket = config_id, bucket

    async def fetch(self, sql, *args):
        await asyncio.sleep(0.001)
        return [
            {
                'id': self.config_id,
                'bucket_name': self.bucket,
                'bucket_patterns': None,
                'is_default': False,
                'restricted': False,
                'updated_at': UPDATED_AT,
                'assigned': True,
                'listed': False,
            },
        ]

    async def fetchrow(self, sql, *args):
        await asyncio.sleep(0.001)
        return {**config_row(self.bucket), 'secret_access_key_encrypted': None, 'updated_at': UPDATED_AT}


def no_overlap(records):
    spans = sorted((record.began, record.ended) for record in records)
    return all(ended <= next_began for (_, ended), (next_began, _) in zip(spans, spans[1:]))


# --- The lock --------------------------------------------------------------------------------------------------------


async def test_makings_of_every_kind_never_overlap(makings, monkeypatch):
    """Two configurations' clients, the on-demand workers' Check and the storage page's Test, all asked for at once,
    many times over: every one is made each time, in a worker thread under the lock, and no two makings overlap."""
    from backend import compute_launcher
    from backend.routers import storage as storage_router

    makings.seconds = 0.003
    monkeypatch.setattr(storage_router, 'db', Mock(fetchrow=AsyncMock(return_value=TEST_ROW)))
    loop_thread = threading.current_thread().name
    for repeat in range(40):
        mark = len(makings.records)
        answers = await asyncio.gather(
            new_backend(f'first-{repeat}').get_s3_client(),
            new_backend(f'second-{repeat}').get_s3_client(),
            compute_launcher.check(LAUNCHER),
            storage_router.test_storage_connection(1, user={}),
        )
        assert answers[2].startswith('AWS would start') and answers[3].success
        made = makings.records[mark:]
        assert sorted(record.service for record in made) == ['ec2', 's3', 's3', 's3']
        assert all(record.thread != loop_thread and record.lock_held for record in made)
        assert no_overlap(made), made


def test_makings_on_two_event_loops_at_once_never_overlap(makings):
    """The lock is a threading lock, right for every event loop of the process (the API's, the job runner's, a
    test's): two loops in two threads making clients at the same moment, many times over, never overlap."""
    makings.seconds = 0.002
    barrier = threading.Barrier(2)
    errors = []

    def run(index):
        async def make_clients():
            for repeat in range(30):
                backend = new_backend(f'loop-{index}-{repeat}')
                barrier.wait(10)
                assert await backend.get_s3_client() is not None

        try:
            asyncio.run(make_clients())
        except BaseException as error:  # reported by the test below
            errors.append(error)

    threads = [threading.Thread(target=run, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert errors == []
    assert len(makings.records) == 60 and all(record.lock_held for record in makings.records)
    assert no_overlap(makings.records)


# --- A made client, read directly ------------------------------------------------------------------------------------


async def test_a_made_client_is_returned_without_a_thread(makings, monkeypatch):
    from backend import media_read
    from backend.storage import StorageRoute

    hops = []
    to_thread = asyncio.to_thread

    def counted(func, /, *args, **kwargs):
        hops.append(func)
        return to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, 'to_thread', counted)
    backend = new_backend('direct')
    client = await backend.get_s3_client()
    assert len(makings.records) == 1 and len(hops) == 1  # the making's own hop

    # It returns at its first step: it waits for nothing, so no thread's work is waited for.
    step = backend.get_s3_client()
    with pytest.raises(StopIteration) as returned:
        step.send(None)
    assert returned.value.value is client
    for _ in range(1000):
        assert await backend.get_s3_client() is client

    # So does media_read's helper for a configuration whose backend and client exist.
    source = FakeSource()
    target = media_read.S3Object(BUCKET, 'a.jpg', StorageRoute(CONFIG_ID, UPDATED_AT))
    made = await media_read.s3_client(target, source)
    step = media_read.s3_client(target, source)
    with pytest.raises(StopIteration) as returned:
        step.send(None)
    assert returned.value.value is made
    assert len(makings.records) == 2 and len(hops) == 2

    # Local storage has no client, and makes none.
    from backend.storage import StorageBackend, StorageConfig

    local = StorageBackend(StorageConfig())
    assert local.config.storage_type == 'local'
    step = local.get_s3_client()
    with pytest.raises(StopIteration) as returned:
        step.send(None)
    assert returned.value.value is None and len(makings.records) == 2


# --- The shared making -----------------------------------------------------------------------------------------------


async def test_a_waiter_that_gives_up_leaves_the_making_to_the_others(makings):
    makings.hold = threading.Event()
    backend = new_backend('waiters')
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(backend.get_s3_client(), 0.05)
    waiting = asyncio.ensure_future(backend.get_s3_client())
    leaving = asyncio.ensure_future(backend.get_s3_client())
    await asyncio.sleep(0.05)
    leaving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leaving
    assert makings.begun <= 1 and not waiting.done()
    makings.hold.set()
    client = await waiting
    assert client is not None and await backend.get_s3_client() is client
    assert makings.begun == 1 and len(makings.records) == 1


async def test_the_length_questions_time_limit_leaves_the_making_to_the_next_request(makings, media_app, monkeypatch):
    """The length question's own time limit cuts its wait for the client; the making goes on, and the next request
    gets that client without another."""
    from backend import main, media_read
    from backend.storage import StorageRoute

    monkeypatch.setattr(main, '_LENGTH_QUESTION_SECONDS', 0.05)
    makings.hold = threading.Event()
    route = StorageRoute(CONFIG_ID, UPDATED_AT)
    with pytest.raises(TimeoutError):
        await main._s3_length_question(1, BUCKET, 'a.jpg', route)()
    following = asyncio.ensure_future(media_read.s3_client(media_read.S3Object(BUCKET, 'a.jpg', route)))
    await asyncio.sleep(0.05)
    assert makings.begun <= 1 and not following.done()
    makings.hold.set()
    client = await following
    makings.objects['a.jpg'] = b'x' * 10
    assert await main._s3_length_question(1, BUCKET, 'a.jpg', route)() == 10
    assert client is not None and makings.begun == 1


async def test_a_making_that_raises_answers_its_waiters_and_is_tried_again(makings):
    makings.fail = PartialCredentialsError(provider='explicit', cred_var='aws_secret_access_key')
    backend = new_backend('raises')
    answers = await asyncio.gather(backend.get_s3_client(), backend.get_s3_client(), return_exceptions=True)
    assert [type(answer) for answer in answers] == [PartialCredentialsError] * 2 and len(makings.records) == 1
    makings.fail = None
    client = await backend.get_s3_client()
    assert client is not None and len(makings.records) == 2
    assert await backend.get_s3_client() is client and len(makings.records) == 2


@contextlib.contextmanager
def loop_reports():
    """What the running loop's exception handler is told while the block runs."""
    loop = asyncio.get_running_loop()
    reported: list[dict] = []
    loop.set_exception_handler(lambda loop, context: reported.append(context))
    try:
        yield reported
    finally:
        loop.set_exception_handler(None)


async def test_a_making_that_raises_after_every_waiter_left_reports_nothing(makings):
    """Every waiter cancelled while the making is held; the making then raises. The loop's exception handler hears
    nothing of it (no "never retrieved", no other report), and the next request makes the client again."""
    with loop_reports() as reported:
        makings.hold = threading.Event()
        makings.fail = PartialCredentialsError(provider='explicit', cred_var='aws_secret_access_key')
        backend = new_backend('all-left')
        waiters = [asyncio.ensure_future(backend.get_s3_client()) for _ in range(2)]
        await asyncio.sleep(0.05)
        for waiter in waiters:
            waiter.cancel()
        answers = await asyncio.gather(*waiters, return_exceptions=True)
        assert [type(answer) for answer in answers] == [asyncio.CancelledError] * 2
        making = backend._making
        assert making is not None and not making.done()
        makings.hold.set()
        await asyncio.wait([making])  # reads nothing of the making
        assert not making.cancelled() and backend._s3_client is None and len(makings.records) == 1  # it raised
        assert making._log_traceback is False  # its error was read, though no waiter read it
        del making, waiter, waiters, answers
        makings.fail = None
        gc.collect()
        assert [context.get('message') for context in reported] == []
        assert await backend.get_s3_client() is not None and len(makings.records) == 2


async def test_a_making_that_raises_after_one_waiter_left_answers_the_other_and_reports_nothing(makings):
    """One waiter cancelled, one still waiting, while the making is held; the making then raises. The one waiting
    gets the error, the loop's exception handler hears nothing, and the next request makes the client again."""
    with loop_reports() as reported:
        makings.hold = threading.Event()
        makings.fail = PartialCredentialsError(provider='explicit', cred_var='aws_secret_access_key')
        backend = new_backend('one-left')
        leaving = asyncio.ensure_future(backend.get_s3_client())
        staying = asyncio.ensure_future(backend.get_s3_client())
        await asyncio.sleep(0.05)
        leaving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leaving
        assert not staying.done()
        makings.hold.set()
        with pytest.raises(PartialCredentialsError):
            await staying
        assert backend._making is None and len(makings.records) == 1
        del leaving, staying
        makings.fail = None
        gc.collect()
        assert [context.get('message') for context in reported] == []
        assert await backend.get_s3_client() is not None and len(makings.records) == 2


# --- The helpers the job runner shares -------------------------------------------------------------------------------


async def test_the_runner_helpers_make_their_client_in_a_thread_and_keep_it(makings):
    """patch_import.s3_client and media_read.s3_client, as the job runner calls them (its own pool as the source):
    the client is made in a worker thread, once, and their callers' reads work through it."""
    from backend import media_read, patch_import
    from backend.storage import StorageRoute

    loop_thread = threading.current_thread().name
    pool = FakeSource()
    makings.objects['patches/info.json'] = b'{"scale": "4x4", "shape": [16, 512], "dtype": "float32"}'
    makings.objects['a.jpg'] = JPEG

    client = await patch_import.s3_client(pool, 1, BUCKET)
    assert [record.thread != loop_thread for record in makings.records] == [True]
    assert await patch_import.s3_client(pool, 1, BUCKET) is client
    target = media_read.S3Object(BUCKET, 'a.jpg', StorageRoute(CONFIG_ID, UPDATED_AT))
    assert await media_read.s3_client(target, pool) is client
    assert len(makings.records) == 1

    prefix, info = await patch_import.check_prefix(pool, 1, f's3://{BUCKET}/patches/')
    assert prefix == f's3://{BUCKET}/patches/' and info['shape'] == [16, 512]
    body, content_type = await media_read.file_bytes(1, f's3://{BUCKET}/a.jpg', source=pool)
    assert (body, content_type) == (JPEG, 'image/jpeg')
    assert len(makings.records) == 1


# --- Nothing makes a client by reading -------------------------------------------------------------------------------


def test_no_client_is_made_by_reading_and_every_making_takes_the_lock(sandbox):
    from backend.storage import StorageBackend

    for name in ('s3_client', 'generate_presigned_url', 'file_exists'):
        assert not hasattr(StorageBackend, name)
    assert not hasattr(new_backend('reading'), 's3_client')

    # In the backend's code: no `.s3_client` is read (media_read.s3_client and patch_import.s3_client are functions,
    # called), and boto3.client is called in one place, make_aws_client, under the lock.
    root = Path(__file__).resolve().parents[1]
    reads, makings = [], []
    for path in sorted(root.rglob('*.py')):
        if 'tests' in path.relative_to(root).parts:
            continue
        tree = ast.parse(path.read_text())
        called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == 's3_client' and id(node) not in called:
                reads.append(path.name)
            if isinstance(node, ast.Call) and ast.unparse(node.func) == 'boto3.client':
                makings.append(path.name)
    assert reads == []
    assert makings == ['storage.py']


# --- Evidence: the routes that make a client -------------------------------------------------------------------------


class Inline:
    """The cache writers, run at once."""

    def submit(self, fn, *args):
        future: concurrent.futures.Future = concurrent.futures.Future()
        try:
            future.set_result(fn(*args))
        except BaseException as error:  # pragma: no cover - surfaced through the future
            future.set_exception(error)
        return future


@pytest.fixture
def media_app(sandbox, monkeypatch, tmp_path):
    """serve_media with storage's own routing, over a configuration without keys (FakeSource) that serves BUCKET.
    `samples` maps a sample id to its path."""
    from backend import database, main

    for key, name in [('CROP_CACHE_PATH', 'crop'), ('COMPOSITE_CACHE_PATH', 'composite'), ('S3_LOCAL_PATH', 's3')]:
        monkeypatch.setattr(main, key, str(tmp_path / name))
    monkeypatch.setattr(main, '_CACHE_MAX_BYTES', 50_000_000)
    monkeypatch.setattr(main, '_CACHE_WRITERS', Inline())
    monkeypatch.setattr(main, 'get_optional_user', AsyncMock(return_value={'id': 1, 'role': 'admin'}))
    monkeypatch.setattr(main, 'check_dataset_access', AsyncMock())
    monkeypatch.setattr(main, '_readable_here', AsyncMock(return_value=True))
    monkeypatch.setattr(database, 'db', FakeSource())
    samples: dict[int, str] = {}

    async def fetchrow(sql, sample_id, *args):
        return {'dataset_id': 1, 'path': samples[sample_id]}

    monkeypatch.setattr(main, 'db', Mock(fetchrow=fetchrow))
    return Mock(samples=samples, cache=tmp_path / 's3' / '1' / BUCKET)


def _request():
    scope = {'type': 'http', 'method': 'GET', 'path': '/api/samples/7/media', 'headers': []}
    return scope, Mock(headers={})


async def _sent(response):
    """The status and body that reach the client."""
    messages = []

    async def receive():
        await asyncio.Event().wait()

    async def send(message):
        messages.append(message)

    scope, _ = _request()
    await response({**scope, 'asgi': {'spec_version': '2.4'}}, receive, send)
    return messages[0]['status'], b''.join(message.get('body', b'') for message in messages[1:])


async def _serve(sample_id, **params):
    from backend import main

    return await _sent(await main.serve_media(sample_id, _request()[1], **params))


class Heartbeat:
    """How late the loop turns: a 5 ms sleep, again and again, and how much later than 5 ms it came back."""

    PERIOD = 0.005

    def __init__(self):
        self.lates = []
        self.running = True

    async def run(self):
        while self.running:
            started = time.perf_counter()
            await asyncio.sleep(self.PERIOD)
            self.lates.append(time.perf_counter() - started - self.PERIOD)

    def worst(self, mark):
        return max(self.lates[mark:], default=0.0)


async def test_evidence_a_slow_making_holds_only_its_own_request(makings, media_app, monkeypatch):
    """Each route that makes a client, with a making that takes two seconds (as one does without credentials): the
    request waits for it, and the loop goes on turning meanwhile. The same making on the loop, as the client used to
    be made, holds the loop for all of it."""
    from backend import main, patch_import, storage
    from backend.routers import compute_launcher as launcher_router
    from backend.routers import storage as storage_router

    monkeypatch.setattr(launcher_router, 'db', Mock(fetchrow=AsyncMock(return_value=LAUNCHER)))
    monkeypatch.setattr(storage_router, 'db', Mock(fetchrow=AsyncMock(return_value=TEST_ROW)))
    makings.seconds, makings.call_seconds = STALL_SECONDS, 0.3
    makings.loop = asyncio.get_running_loop()
    makings.objects.update(
        {
            'a.jpg': JPEG,
            'b.jpg': JPEG,
            'c.jpg': b'c' * 1_048_576,
            'deep.png': _deep_png(),
            'patches/info.json': b'{"scale": "4x4", "shape": [16, 512], "dtype": "float32"}',
        },
    )
    media_app.samples.update({1: f's3://{BUCKET}/a.jpg', 2: f's3://{BUCKET}/b.jpg', 3: f's3://{BUCKET}/c.jpg'})
    media_app.samples[4] = f's3://{BUCKET}/deep.png'
    media_app.cache.mkdir(parents=True)
    (media_app.cache / 'c.jpg').write_bytes(b'c' * 1_048_576)  # a whole number of MiB: its length is asked

    loop_thread = threading.current_thread().name
    heartbeat = Heartbeat()
    beat = asyncio.create_task(heartbeat.run())
    rows = []

    async def measured(label, action):
        storage._backend_cache.clear()
        await asyncio.sleep(0.03)
        mark, made_mark, calls_mark = len(heartbeat.lates), len(makings.records), len(makings.calls)
        started = time.perf_counter()
        answer = await action()
        took = time.perf_counter() - started
        await asyncio.sleep(0.03)
        late, made = heartbeat.worst(mark), makings.records[made_mark:]
        calls = makings.calls[calls_mark:]
        rows.append((label, took, late, made, calls))
        say(
            f'stall | {label} | answered {answer!r:.60} | took {took * 1000:.0f} ms | loop late at most '
            f'{late * 1000:.1f} ms | makings {len(made)} on threads {sorted({m.thread for m in made})} | calls on '
            f'threads {sorted({thread for _, thread in calls})} (loop thread {loop_thread})',
        )
        return answer

    async def thumbnail():
        answer = await main.serve_media(1, _request()[1], w=32)
        return answer.status_code

    async def patch_import_check():
        return await patch_import.check_prefix(FakeSource(), 1, f's3://{BUCKET}/patches/')

    async def made_on_the_loop():
        return new_backend('on-the-loop')._new_s3_client() is not None

    try:
        assert await measured('thumbnail (media_read.s3_client)', thumbnail) == 200
        assert (await measured('full view, raw S3 answer', lambda: _serve(2)))[0] == 200
        assert (await measured('full view, length of a whole-MiB cached copy', lambda: _serve(3)))[0] == 200
        assert (await measured('full view of a 16-bit PNG', lambda: _serve(4)))[0] == 200
        assert (await measured('patch import check', patch_import_check))[1]['scale'] == '4x4'
        checked = await measured('on-demand workers Check', lambda: launcher_router.check_launcher(user={}))
        assert checked['ok']
        tested = await measured('storage page Test', lambda: storage_router.test_storage_connection(1, user={}))
        assert tested.success
        makings.patience = 0.1  # the loop is held by this one for certain: no need to wait long for its turn
        assert await measured('control: the same making on the loop', made_on_the_loop)
    finally:
        heartbeat.running = False
        await beat

    *routes, (_, _, control_late, control_made, _) = rows
    for label, took, late, made, calls in routes:
        assert len(made) == 1 and made[0].thread != loop_thread, label
        assert all(thread != loop_thread for _, thread in calls), label
        assert took >= STALL_SECONDS * 0.95, label  # the request waited for its making
        assert made[0].loop_turned, label  # and nothing else did: the loop turned while it was under way
    assert control_late >= STALL_SECONDS * 0.75 and not control_made[0].loop_turned  # a held loop is seen


async def test_evidence_ten_first_requests_at_once_make_one_client(makings, media_app):
    """A grid's first requests on a fresh process: ten full views at once, one storage configuration, empty caches."""
    from backend import media_read, storage
    from backend.storage import StorageRoute

    makings.seconds = 0.2
    for index in range(10):
        makings.objects[f'burst-{index}.jpg'] = JPEG + bytes([index])
        media_app.samples[100 + index] = f's3://{BUCKET}/burst-{index}.jpg'
    answers = await asyncio.gather(*(_serve(100 + index) for index in range(10)))
    assert answers == [(200, JPEG + bytes([index])) for index in range(10)]
    assert len(makings.records) == 1 and list(storage._backend_cache) == [CONFIG_ID]
    say(f'burst | 10 first full views at once, one configuration | makings {len(makings.records)} | backends 1')

    storage._backend_cache.clear()
    target = media_read.S3Object(BUCKET, 'k', StorageRoute(CONFIG_ID, UPDATED_AT))
    clients = await asyncio.gather(*(media_read.s3_client(target, FakeSource()) for _ in range(10)))
    assert len(makings.records) == 2 and len({id(client) for client in clients}) == 1
    say('burst | 10 first media_read.s3_client at once | makings 1 | distinct clients 1')


async def test_evidence_a_request_whose_client_exists_pays_no_thread_for_it(makings, media_app, monkeypatch):
    from backend import storage

    makings.objects['hop.jpg'] = JPEG
    media_app.samples[7] = f's3://{BUCKET}/hop.jpg'
    assert await _serve(7) == (200, JPEG)
    assert len(makings.records) == 1
    backend, _ = storage._backend_cache[CONFIG_ID]

    hopped = []
    to_thread = asyncio.to_thread

    def counted(func, /, *args, **kwargs):
        hopped.append(getattr(func, '__qualname__', repr(func)))
        return to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, 'to_thread', counted)
    times, per_request = [], set()
    for _ in range(200):
        (media_app.cache / 'hop.jpg').unlink(missing_ok=True)  # each request reads storage through the client
        mark = len(hopped)
        started = time.perf_counter()
        assert await _serve(7) == (200, JPEG)
        times.append(time.perf_counter() - started)
        per_request.add(tuple(hopped[mark:]))
    assert len(makings.records) == 1
    assert not any('s3_client' in name for name in hopped)

    direct, hop = [], []
    for _ in range(2000):
        started = time.perf_counter()
        await backend.get_s3_client()
        direct.append(time.perf_counter() - started)
    for _ in range(2000):
        started = time.perf_counter()
        await to_thread(lambda: backend._s3_client)
        hop.append(time.perf_counter() - started)

    def us(values):
        values = sorted(values)
        return f'median {statistics.median(values) * 1e6:.1f} us, p90 {values[len(values) * 9 // 10] * 1e6:.1f} us'

    say(f'hop | full view from storage with the client made, 200 requests | {us(times)} | threads used: {per_request}')
    say(f'hop | getting a made client: {us(direct)} | the thread hop that avoids: {us(hop)}')
