"""The SDK's compute worker computes units of image metrics (contract g14b, sections 5, 8 and 10): the builder's own
tests. The SDK worker (fridge.worker.do_job) runs in a thread of the test, its requests answered by the whole app on the
test's event loop (as test_compute_worker_fits' sdk_over_app does), and links to objects (hosts under `s3.test`) by a
stand-in store inside the same transport, so nothing leaves this process. A server runner's slot in the test makes the
offers and writes the answers."""

import asyncio
import io
import json
import math
import os
import secrets
import signal
import socket
import threading
import time
import types
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

import botocore.auth
import httpx
import pytest
import requests
from fridge import image_metrics_compute, image_metrics_worker
from fridge import worker as sdk_worker
from fridge.core.client import Client
from PIL import Image

from backend import image_metrics, main, media_read, storage
from backend.crypto import hash_token
from backend.routers import workers
from backend.tests import image_metrics_worker_sdk_stand_ins as stand_ins
from backend.tests import test_image_metrics_worker_build as built
from backend.tests import test_regions_spec
from backend.tests.test_access_rule_spec import ADMIN
from backend.tests.test_image_metrics_worker_spec_sdk import MovedOn

database = test_regions_spec.database
regions_world = test_regions_spec.regions_world
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')
D, KIND = built.D, built.KIND
BUCKET = 'linked'


def png(size: tuple[int, int], colour: tuple[int, int, int] = (90, 140, 200)) -> bytes:
    output = io.BytesIO()
    Image.new('RGB', size, colour).save(output, format='PNG')
    return output.getvalue()


# --- Stand-ins for the computing steps (module-level, so the computing processes import them) ----------------------


def _size(source: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(source)) as image:
        return image.size


def kills_31x17_crashes_29x13(source: bytes):
    """compute_step: a 31x17 picture's computing ends its process as the out-of-memory killer would; a 29x13 one's
    ends it by itself (a non-zero exit)."""
    if _size(source) == (31, 17):
        os.kill(os.getpid(), signal.SIGKILL)
    if _size(source) == (29, 13):
        os._exit(70)
    return image_metrics_compute.compute(source)


def alone_kills_31x17_crashes_29x13(answer, step: str, source: bytes) -> None:
    """alone_step: killed again for 31x17, a crash (a non-zero exit) for 29x13, else the SDK's own."""
    if step == 'compute' and _size(source) == (31, 17):
        os.kill(os.getpid(), signal.SIGKILL)
    if step == 'compute' and _size(source) == (29, 13):
        os._exit(70)
    image_metrics_compute.alone(answer, step, source)


def not_finite(source: bytes):
    """compute_step: numbers that are no numbers, which the server refuses."""
    return 'ok', dict.fromkeys(image_metrics.EIGHT, math.nan)


def slow(source: bytes):
    time.sleep(0.5)
    return image_metrics_compute.compute(source)


STARTED_SECONDS = 60.0  # a ceiling for the computing processes' start, only to fail clearly


def computing_processes_started(folder, picture: bytes) -> None:
    """New computing processes, as many as a unit of two images uses at once (at most the pool's), each started, with
    the stand-ins' module loaded and its first computing made: a process's start and its first call cost machine time,
    spent here and not inside an image's time. Each submit while no process is free starts one; the unit's submits
    then find these free and start none."""
    image_metrics_worker.end_processes()
    pool = image_metrics_worker._processes()
    count = min(2, image_metrics_worker._cpus())
    folder.mkdir()
    ready = [pool.submit(stand_ins.started, str(folder), count, picture, STARTED_SECONDS) for _ in range(count)]
    pids = {future.result(timeout=2 * STARTED_SECONDS) for future in ready}
    assert len(pids) == count, pids


# --- The world: the app, a stand-in object store, the SDK worker in a thread ----------------------------------------


class Store:
    """Objects served at their links (hosts under `s3.test`), by key: bytes, or (status, storage's code). Every link
    asked of it is recorded; `unreachable` hosts refuse to connect, each attempt counted. A link that arrives past half
    its life by its own signature (X-Amz-Date, cut to the second, and X-Amz-Expires) is counted in `past_half`; with
    `slow`, each read is answered that many seconds late, and the most reads in flight at once are counted. With
    `first_takes`, the first read moves `clock` on by that many seconds: until a host's first answer the worker reads
    nothing else there, so no link then lies between the worker's look at its age and its arrival here."""

    def __init__(self, objects: dict[str, Any], slow: float = 0.0):
        self.objects, self.slow = objects, slow
        self.asked: list[str] = []
        self.unreachable_attempts = 0
        self.past_half = 0
        self.clock, self.first_takes = MovedOn(), 0.0
        self.in_flight = self.most_in_flight = 0
        self.lock = threading.Lock()

    def answer(self, url: str) -> requests.Response:
        parts = urlsplit(url)
        if 'unreachable' in parts.netloc:
            self.unreachable_attempts += 1
            raise requests.ConnectionError('the host can not be reached')
        query = parse_qs(parts.query)
        signed = datetime.strptime(query['X-Amz-Date'][0], '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc)
        half = timedelta(seconds=int(query['X-Amz-Expires'][0]) / 2 + 1)
        with self.lock:
            if datetime.now(timezone.utc) + timedelta(seconds=self.clock.by) > signed + half:
                self.past_half += 1
            self.in_flight += 1
            self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            time.sleep(self.slow)
        finally:
            with self.lock:
                self.in_flight -= 1
                self.clock.by = self.first_takes
        key = parts.path.rsplit('/', 1)[-1]
        self.asked.append(key)
        found = self.objects.get(key, (404, 'NoSuchKey'))
        response = requests.Response()
        response.url = url
        if isinstance(found, bytes):
            response.status_code, response._content = 200, found
            response.headers['Content-Length'] = str(len(found))
        else:
            response.status_code = found[0]
            response._content = f'<Error><Code>{found[1]}</Code><Message>no</Message></Error>'.encode()
        response._content_consumed = True
        return response


@pytest.fixture
def sdk(monkeypatch):
    """`make(r)`: a fridge Client with a worker token of the admin, whose requests the app answers on the test's loop;
    links to `s3.test` hosts are answered by `store` (set it on the returned holder)."""
    holder = types.SimpleNamespace(store=None, loop=None)
    monkeypatch.setattr(workers, 'JOB_HEARTBEAT_SECONDS', 0.2)

    def transport(session, method, url, **kwargs):
        if urlsplit(url).netloc != 'test':
            assert holder.store is not None, f'no store for {url}'
            return holder.store.answer(url)
        prepared = session.prepare_request(
            requests.Request(
                method,
                url,
                params=kwargs.get('params'),
                data=kwargs.get('data'),
                json=kwargs.get('json'),
                headers=kwargs.get('headers'),
            ),
        )

        async def call():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://test') as api:
                return await api.request(
                    prepared.method,
                    prepared.url,
                    content=prepared.body,
                    headers=dict(prepared.headers),
                )

        answer = asyncio.run_coroutine_threadsafe(call(), holder.loop).result(timeout=120)
        response = requests.Response()
        response.status_code = answer.status_code
        response.headers.update(answer.headers)
        response._content = answer.content
        response._content_consumed = True
        response.url = prepared.url
        response.request = prepared
        return response

    monkeypatch.setattr(requests.Session, 'request', transport)

    async def make(r) -> Client:
        holder.loop = asyncio.get_running_loop()
        raw = secrets.token_urlsafe(32)
        await r.database.execute(
            "INSERT INTO api_tokens (user_id, token, name, scope) VALUES ($1, $2, 'worker', 'worker')",
            ADMIN,
            hash_token(raw),
        )
        return Client(base_url='http://test/api', api_token=raw)

    holder.make = make
    return holder


async def register(client: Client) -> str:
    answer = await asyncio.to_thread(client.register_worker, 'desk', ['map_refit', KIND])
    return answer['worker_id']


async def take_unit(r, slot, client: Client, worker_id: str) -> Optional[dict]:
    """The server's next step (an offer), then the SDK worker claims it and works on it, in a thread. The claimed
    job, or None when nothing was offered."""
    await slot.run_once()
    job = await asyncio.to_thread(client.claim_worker_job, worker_id, 0)
    if job is not None:
        await asyncio.to_thread(sdk_worker.do_job, client, worker_id, job)
    return job


async def through_the_end(r, job_id, slot, client, worker_id) -> dict:
    """Offers taken by the SDK worker and the server's steps, until the run ends."""
    for _ in range(200):
        job = await built.job_row(r, job_id)
        if job['state'] not in ('queued', 'running'):
            return job
        if job['placement'] == 'compute':
            claimed = await asyncio.to_thread(client.claim_worker_job, worker_id, 0)
            if claimed is not None:
                await asyncio.to_thread(sdk_worker.do_job, client, worker_id, claimed)
                continue
        await slot.run_once()
    raise AssertionError('the run did not end')


def no_aws_files(r) -> None:
    for name in ('AWS_CONFIG_FILE', 'AWS_SHARED_CREDENTIALS_FILE'):
        r.monkeypatch.setenv(name, str(r.folder / 'no-aws-file'))
    r.monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')


async def linked(
    r,
    objects: dict[str, Any],
    endpoint: str = 'http://s3.test',
    slow: float = 0.0,
) -> tuple[Store, dict[str, int]]:
    """Samples s3://linked/<key> for each key, served to the server by a stand-in client from `objects`, and to the
    worker at links signed (made-up keys) for `endpoint`, answered by the returned Store."""
    no_aws_files(r)
    await r.database.execute("INSERT INTO storage_configs (name, bucket_name) VALUES ('linked', $1)", BUCKET)
    store = Store(dict(objects), slow)
    config = storage.StorageConfig.__new__(storage.StorageConfig)
    config.s3_access_key, config.s3_secret_key, config.s3_region = 'AKIDEXAMPLEONLY', 'made-up', 'us-east-1'
    config.s3_endpoint_url, config.is_public_bucket = endpoint, False
    signer = storage.LinkSigner(config)

    class Client_:
        def get_object(self, Bucket: str, Key: str, **_: Any) -> dict:
            found = store.objects.get(Key, (404, 'NoSuchKey'))
            if isinstance(found, bytes):
                return {'Body': io.BytesIO(found), 'ContentLength': len(found)}
            from botocore.exceptions import ClientError

            error = {'Error': {'Code': found[1]}, 'ResponseMetadata': {'HTTPStatusCode': found[0]}}
            raise ClientError(error, 'GetObject')

    async def get_s3_client():
        return Client_()

    async def get_signer():
        return signer

    async def backend(route, source=None):
        return types.SimpleNamespace(get_s3_client=get_s3_client, get_signer=get_signer)

    r.monkeypatch.setattr(media_read, 'backend_for_route', backend)
    ids = {key: await built.sample(r, f's3://{BUCKET}/{key}') for key in objects}
    return store, ids


# --- A run computed by the SDK worker -------------------------------------------------------------------------------


def test_the_sdk_worker_computes_a_run_and_its_numbers_are_the_servers_function_bit_for_bit(regions_world, sdk):
    async def scenario(r):
        ids = await built.world(r, 4)
        client = await sdk.make(r)
        worker_id = await register(client)
        job_id = await built.start(r)
        slot = built.runner(r)
        job = await through_the_end(r, job_id, slot, client, worker_id)
        assert job['state'] == 'succeeded' and job['result']['computed'] == 4, job['result']
        assert job['checkpoint']['offers'] >= 1
        stored = await built.numbers(r)
        for n, sample_id in enumerate(ids):
            status, values = image_metrics_compute.compute((r.folder / f'data/p{n}.png').read_bytes())
            assert status == 'ok' and stored[sample_id] == values  # bit for bit

    regions_world(scenario)


def test_the_time_box_answers_through_the_last_sample_begun_and_the_rest_is_the_next_units(regions_world, sdk):
    async def scenario(r):
        ids = await built.world(r, 3)
        r.monkeypatch.setattr(image_metrics, 'WORKER_UNIT_SECONDS', 0)  # read when the unit is made
        client = await sdk.make(r)
        worker_id = await register(client)
        job_id = await built.start(r)
        slot = built.runner(r)
        job = await take_unit(r, slot, client, worker_id)
        assert job is not None
        await slot.run_once()  # the write
        row = await built.job_row(r, job_id)
        assert row['checkpoint']['cursor'] == ids[0] and row['checkpoint']['counts']['computed'] == 1
        row = await through_the_end(r, job_id, slot, client, worker_id)
        assert row['result']['computed'] == 3 and row['checkpoint']['offers'] == 3

    regions_world(scenario)


# --- 5.3: how a computing ends --------------------------------------------------------------------------------------


def test_a_lost_process_makes_the_pools_samples_compute_alone_and_each_ending_is_the_servers(regions_world, sdk):
    async def scenario(r):
        await built.world(r, 0)
        root = r.folder / 'data'
        sizes = {'killed': (31, 17), 'crashed': (29, 13), 'a': (24, 16), 'b': (25, 16)}
        ids = {}
        for name, size in sizes.items():
            (root / f'{name}.png').write_bytes(png(size))
            ids[name] = await built.sample(r, f'{name}.png')
        r.monkeypatch.setattr(image_metrics_worker, 'compute_step', kills_31x17_crashes_29x13)
        r.monkeypatch.setattr(image_metrics_worker, 'alone_step', alone_kills_31x17_crashes_29x13)
        client = await sdk.make(r)
        worker_id = await register(client)
        job_id = await built.start(r)
        job = await through_the_end(r, job_id, built.runner(r), client, worker_id)
        result = job['result']
        assert result['computed'] == 2 and result['too_large'] == 1, result
        assert result['could_not_be_read']['undecodable'] == 1
        (large,) = result['named']['too_large']
        assert (large['id'], large['reason'], large['pixels']) == (ids['killed'], 'memory', 31 * 17)
        assert result['named']['could_not_be_read'][0]['id'] == ids['crashed']

    regions_world(scenario)


def test_an_image_past_its_time_is_too_large_for_time(regions_world, sdk):
    """The 27x11 image's computing outlasts the unit's `image_seconds` (2 seconds here) in the pool and alone, and used
    the time (what it used is stood in: the stand-in sleeps): it is too large for time, with its pixels, and the unit's
    other image is computed. The computing processes the unit uses are started first, so the 2 seconds hold the images'
    own steps and not a process's start or a first import."""

    async def scenario(r):
        await built.world(r, 0)
        (r.folder / 'data/long.png').write_bytes(png((27, 11)))
        (r.folder / 'data/short.png').write_bytes(png((24, 16)))
        long_id = await built.sample(r, 'long.png')
        await built.sample(r, 'short.png')
        r.monkeypatch.setattr(image_metrics, 'unit_deadline', lambda: 2.0)  # the unit's image_seconds
        r.monkeypatch.setattr(image_metrics_worker, 'compute_step', stand_ins.hangs_27x11)
        r.monkeypatch.setattr(image_metrics_worker, 'alone_step', stand_ins.alone_hangs_27x11)
        r.monkeypatch.setattr(image_metrics_compute, 'processor_seconds', lambda pid: 2.0)
        await asyncio.to_thread(computing_processes_started, r.folder / 'started', png((8, 8)))
        client = await sdk.make(r)
        worker_id = await register(client)
        job_id = await built.start(r)
        job = await through_the_end(r, job_id, built.runner(r), client, worker_id)
        result = job['result']
        named = [(entry['id'], entry['reason'], entry.get('pixels')) for entry in result['named']['too_large']]
        assert (named, result['computed']) == ([(long_id, 'time', 27 * 11)], 1), result

    regions_world(scenario)


# --- 5.4, 5.5: memory ------------------------------------------------------------------------------------------------


def test_over_the_most_is_too_large_by_its_bytes_before_it_is_read(regions_world, sdk):
    async def scenario(r):
        ids = await built.world(r, 1)
        r.monkeypatch.setattr(image_metrics_worker, 'memory_most', lambda: 10)
        client = await sdk.make(r)
        worker_id = await register(client)
        job_id = await built.start(r)
        job = await through_the_end(r, job_id, built.runner(r), client, worker_id)
        (large,) = job['result']['named']['too_large']
        length = (r.folder / 'data/p0.png').stat().st_size
        assert (large['id'], large['reason'], large['bytes']) == (ids[0], 'memory', length)

    regions_world(scenario)


def test_between_the_two_numbers_a_sample_waits_says_so_and_is_short_of_memory(regions_world, sdk):
    async def scenario(r):
        ids = await built.world(r, 1)
        r.monkeypatch.setattr(image_metrics_worker, 'memory_free', lambda: 100)
        r.monkeypatch.setattr(image_metrics, 'MEMORY_WAIT_SECONDS', 2.0)  # the unit's memory_wait_seconds
        client = await sdk.make(r)
        worker_id = await register(client)
        job_id = await built.start(r)
        slot = built.runner(r)
        await slot.run_once()
        job = await asyncio.to_thread(client.claim_worker_job, worker_id, 0)
        working = asyncio.create_task(asyncio.to_thread(sdk_worker.do_job, client, worker_id, job))
        said = None
        while not working.done() and said is None:  # the job's message while the sample waits
            message = (await built.job_row(r, job_id))['message']
            if 'waiting for memory' in message:
                said = message
            await asyncio.sleep(0.05)
        await working
        assert said is not None and f'waiting for memory for sample {ids[0]}: it needs' in said
        job = await through_the_end(r, job_id, slot, client, worker_id)
        (short,) = job['result']['named']['short_of_memory']
        assert short['id'] == ids[0] and short['free'] == 100 and short['needed'] > 100

    regions_world(scenario)


# --- 8.4, 8.5: links --------------------------------------------------------------------------------------------------


def test_links_read_objects_and_say_missing_and_refused(regions_world, sdk):
    async def scenario(r):
        await built.world(r, 0)
        objects = {'a.png': png((24, 16)), 'b.png': png((25, 16)), 'denied.png': (403, 'AccessDenied')}
        store, ids = await linked(r, objects)
        await built.sample(r, f's3://{BUCKET}/gone.png')
        sdk.store = store
        client = await sdk.make(r)
        worker_id = await register(client)
        job_id = await built.start(r)
        job = await through_the_end(r, job_id, built.runner(r), client, worker_id)
        result = job['result']
        assert result['computed'] == 2 and result['could_not_be_read']['missing'] == 1, result
        assert result['could_not_be_read']['refused'] == 1
        assert sorted(store.asked) == ['a.png', 'b.png', 'denied.png', 'gone.png']  # by link, not the server

    regions_world(scenario)


def test_no_link_is_used_past_half_its_life_and_reads_go_in_parallel_after_the_first_contact(regions_world, sdk):
    """8.4, 8.5: the first read takes six tenths of a link's life on the clock of the worker, of the signatures and of
    the store, and there are many more samples than the worker reads at once. A link is judged as its request goes,
    after any wait for the host's first contact, and asked again past half its life: none arrives past half its life;
    and once the host has answered, reads (each answered 1.2 seconds late) go side by side."""

    async def scenario(r):
        await built.world(r, 0)
        count = 4 * image_metrics_worker._cpus() + 8
        store, ids = await linked(r, {f'{n}.png': png((24 + n % 7, 16)) for n in range(count)}, slow=1.2)
        store.first_takes = 0.6 * image_metrics.LINK_SECONDS  # six minutes: no stall of the machine's comes near
        r.monkeypatch.setattr(image_metrics, 'WORKER_UNIT_SECONDS', 2 * image_metrics.LINK_SECONDS)  # one unit for all
        signing = botocore.auth.get_current_datetime
        r.monkeypatch.setattr(
            botocore.auth,
            'get_current_datetime',
            lambda: signing() + timedelta(seconds=store.clock.by),
        )
        r.monkeypatch.setattr(image_metrics_worker, 'time', store.clock)
        sdk.store = store
        client = await sdk.make(r)
        worker_id = await register(client)
        job_id = await built.start(r)
        slot = built.runner(r)
        assert await take_unit(r, slot, client, worker_id) is not None
        assert store.past_half == 0
        assert store.most_in_flight >= min(4, image_metrics_worker._cpus() + 2)  # side by side, not one after another
        job = await through_the_end(r, job_id, slot, client, worker_id)
        assert job['result']['computed'] == count

    regions_world(scenario)


def test_an_unreachable_link_host_costs_one_attempt_a_unit_and_its_samples_go_through_the_server(regions_world, sdk):
    async def scenario(r):
        await built.world(r, 0)
        store, ids = await linked(r, {f'{n}.png': png((24 + n, 16)) for n in range(3)}, 'http://unreachable.test')
        sdk.store = store
        client = await sdk.make(r)
        worker_id = await register(client)
        job_id = await built.start(r)
        job = await through_the_end(r, job_id, built.runner(r), client, worker_id)
        assert job['result']['computed'] == 3 and job['checkpoint']['offers'] == 1
        assert store.unreachable_attempts == 1

    regions_world(scenario)


def test_a_second_token_expired_answer_is_storage_as_a_whole_and_the_server_computes_the_unit(
    regions_world,
    sdk,
    capsys,
):
    async def scenario(r):
        await built.world(r, 0)
        store, ids = await linked(r, {'a.png': png((24, 16)), 'b.png': (400, 'ExpiredToken')})
        sdk.store = store
        client = await sdk.make(r)
        worker_id = await register(client)
        job_id = await built.start(r)
        slot = built.runner(r)
        await take_unit(r, slot, client, worker_id)
        job = await built.job_row(r, job_id)
        assert (job['placement'], job['failures'], job['error']['type']) == ('server', 1, 'StorageUnavailable')
        assert 'ExpiredToken' in job['error']['message']
        assert store.asked.count('b.png') == 2  # asked again once
        for text in (json.dumps(job['error']), capsys.readouterr().err):
            assert 'X-Amz' not in text and 's3.test' not in text  # no link printed or sent

    regions_world(scenario)


# --- 4.2, 17.9, 5.8: answers refused, a failure that may pass --------------------------------------------------------


def test_a_refused_answer_is_not_followed_by_a_failure(regions_world, sdk):
    async def scenario(r):
        await built.world(r, 1)
        r.monkeypatch.setattr(image_metrics_worker, 'compute_step', not_finite)
        client = await sdk.make(r)
        worker_id = await register(client)
        job_id = await built.start(r)
        await take_unit(r, built.runner(r), client, worker_id)
        job = await built.job_row(r, job_id)
        assert (job['placement'], job['failures'], job['checkpoint']['answers_refused']['count']) == ('server', 0, 1)

    regions_world(scenario)


def test_an_answer_refused_at_upload_is_never_completed_but_reported_as_a_failure(regions_world, sdk):
    async def scenario(r):
        await built.world(r, 1)
        r.monkeypatch.setattr(image_metrics, 'ANSWER_BYTES', 10)
        r.monkeypatch.setattr(image_metrics, 'ANSWER_BYTES_PER_SAMPLE', 1)
        client = await sdk.make(r)
        worker_id = await register(client)
        job_id = await built.start(r)
        await take_unit(r, built.runner(r), client, worker_id)
        job = await built.job_row(r, job_id)
        assert (job['placement'], job['failures'], job['error']['type']) == ('server', 1, 'AnswerTooLarge')
        assert 'answers_refused' not in job['checkpoint']

    regions_world(scenario)


def test_storage_failing_as_a_whole_through_the_server_is_a_failure_that_may_pass(regions_world, sdk):
    async def scenario(r):
        await built.world(r, 0)
        await built.config(r, 'whole')
        objects = {'a.png': ('SlowDown', 503), 'b.png': ('SlowDown', 503)}
        client_ = built.StandIn(objects)

        async def get_s3_client():
            return client_

        async def backend(route, source=None):
            return types.SimpleNamespace(get_s3_client=get_s3_client)  # no signer: read through the server

        r.monkeypatch.setattr(media_read, 'backend_for_route', backend)
        for key in objects:
            await built.sample(r, f's3://whole/{key}')
        client = await sdk.make(r)
        worker_id = await register(client)
        job_id = await built.start(r)
        await take_unit(r, built.runner(r), client, worker_id)
        job = await built.job_row(r, job_id)
        assert (job['placement'], job['failures'], job['error']['type']) == ('server', 1, 'StorageUnavailable')
        assert 'SlowDown' in job['error']['message']

    regions_world(scenario)


def test_a_cancel_reaches_the_worker_which_gives_the_job_back_and_writes_nothing(regions_world, sdk):
    async def scenario(r):
        await built.world(r, 4)
        r.monkeypatch.setattr(image_metrics_worker, 'compute_step', slow)
        waited: list = []  # the images that wait for memory: they are not being computed when the cancel comes
        take = image_metrics_worker._Memory.take

        def noted(memory, *sample):
            waited.append(sample)
            return take(memory, *sample)

        r.monkeypatch.setattr(image_metrics_worker._Memory, 'take', noted)
        client = await sdk.make(r)
        worker_id = await register(client)
        job_id = await built.start(r)
        await built.runner(r).run_once()
        job = await asyncio.to_thread(client.claim_worker_job, worker_id, 0)
        working = asyncio.create_task(asyncio.to_thread(sdk_worker.do_job, client, worker_id, job))
        await asyncio.sleep(0.2)
        assert (await r.call(ADMIN, 'POST', f'/api/jobs/{job_id}/cancel')).status_code in (200, 202)
        await working
        assert (await built.job_row(r, job_id))['state'] == 'cancelled'
        assert waited == []
        assert all(not values for values in (await built.numbers(r)).values())

    regions_world(scenario)


# --- 10.3, 10.4, 16.7, 17.5: the kinds and the registration -----------------------------------------------------------


class Refusing:
    """A client whose registrations answer the statuses given, in turn (200: a worker)."""

    def __init__(self, *statuses: int):
        self.statuses = list(statuses)
        self.kinds: list[list[str]] = []
        self.base_url = 'http://server/api'

    def register_worker(self, name, kinds, *args):
        self.kinds.append(list(kinds))
        status = self.statuses.pop(0)
        if status != 200:
            response = requests.Response()
            response.status_code = status
            raise requests.HTTPError(f'{status} refused', response=response)
        return {'worker_id': 'compute-x'}


@pytest.mark.parametrize('status', [422, 400])
def test_an_older_server_gets_one_more_registration_for_map_refits_alone(status, capsys):
    client = Refusing(status, 200)
    worker, kinds = sdk_worker._register(client, 'desk', ['map_refit', 'image_metrics'])
    assert worker == {'worker_id': 'compute-x'} and kinds == ['map_refit']
    assert client.kinds == [['map_refit', 'image_metrics'], ['map_refit']]
    assert capsys.readouterr().out.strip() == sdk_worker.IMAGE_METRICS_REFUSED
    assert (
        sdk_worker.IMAGE_METRICS_REFUSED == 'This server takes no image metrics from workers; taking map re-fits only.'
    )


def test_a_second_refusal_or_image_metrics_alone_stops_with_the_servers_message():
    with pytest.raises(requests.HTTPError, match='422'):
        sdk_worker._register(Refusing(422, 422), 'desk', ['map_refit', 'image_metrics'])
    refusing = Refusing(400)
    with pytest.raises(requests.HTTPError, match='400'):
        sdk_worker._register(refusing, 'desk', ['image_metrics'])
    assert refusing.kinds == [['image_metrics']]
    with pytest.raises(requests.HTTPError):
        sdk_worker._register(Refusing(422), 'desk', ['map_refit'])


def test_the_kinds_a_worker_takes_and_may_name():
    assert sdk_worker.KINDS == ('map_refit',) and sdk_worker.ALL_KINDS == ('map_refit', 'image_metrics')
    with pytest.raises(SystemExit):
        sdk_worker.main(['--kinds', 'map_refit,umap_fit'])


# --- 5.3, 5.6, 5.7: the processes, the module, the words -------------------------------------------------------------


def test_the_computing_processes_run_at_the_lowest_priority_and_a_start_without_os_nice_does_not_fail(monkeypatch):
    pool = image_metrics_worker._processes()
    try:
        assert pool.submit(os.nice, 0).result(timeout=60) == 19
    finally:
        image_metrics_worker.end_processes(pool)
    monkeypatch.delattr(os, 'nice')
    monkeypatch.setattr(Image, 'MAX_IMAGE_PIXELS', Image.MAX_IMAGE_PIXELS)  # start() switches the guard off
    image_metrics_compute.start()  # Windows has no os.nice: the priority stays as it is


def test_a_real_connection_errors_text_is_cleaned_of_the_links_path_and_signing():
    """5.7: a requests error prints the path and the signed query without a scheme ("with url: ..."); clean takes out
    both, and every X-Amz- parameter, from the text of a real one (a closed local port: nothing leaves the machine)."""
    with socket.socket() as probe:  # a port nothing listens on
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    address = f'http://127.0.0.1:{port}/linked/secret-key.png?X-Amz-Credential=AKID%2Fscope&X-Amz-Signature=MARKER4711'
    with pytest.raises(requests.ConnectionError) as raised:
        requests.Session().get(address, timeout=(1, 1))
    text = str(raised.value)
    assert 'MARKER4711' in text and '/linked/secret-key.png' in text  # the real form holds them
    cleaned = image_metrics_worker.clean(text)
    assert 'MARKER4711' not in cleaned and 'secret-key' not in cleaned and 'AKID' not in cleaned, cleaned
    assert image_metrics_worker.clean('as sent: X-Amz-Signature=MARKER4711&x=1') == 'as sent: <signed>&x=1'


def test_error_texts_are_cleaned_of_addresses_and_the_memory_numbers_are_whole():
    text = 'Failed for url: http://linked.s3.test/a.png?X-Amz-Signature=abc and https://x/y'
    assert image_metrics_worker.clean(text) == 'Failed for url: <address> and <address>'
    assert isinstance(image_metrics_worker.memory_most(), int) and isinstance(image_metrics_worker.memory_free(), int)
    assert image_metrics_worker.memory_free() <= image_metrics_worker.memory_most()
    assert image_metrics_worker.LINK_CONNECT_SECONDS == 3.0
