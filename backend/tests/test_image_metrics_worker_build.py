"""A compute worker computes image metrics (contract g14b): the builder's own tests of the server's side. A scripted
worker in the test speaks the worker routes over the whole app (register, claim, the unit's file, links, reads through
the server, the answer's upload, complete, fail, release, heartbeat) and answers what the test tells it; a server
runner's slot in the test's process makes the offers and writes the answers. Local files are read under the test's data
root; links are signed with made-up keys for an endpoint nothing listens on (signing makes no request); objects read
through the server come from a stand-in client."""

import asyncio
import io
import json
import math
import os
import secrets
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

import pytest
from botocore.exceptions import ClientError
from fridge.core.dataset import compute_image_metrics
from PIL import Image

from backend import image_metrics, job_queue, map_refit, media_read, storage
from backend.crypto import encrypt_secret, hash_token
from backend.job_heartbeat import heartbeat_connector
from backend.job_runner import ServerWorker
from backend.map_artifacts import LocalArtifactStore
from backend.routers import workers
from backend.tests import image_metrics_seams as seams
from backend.tests import test_regions_spec
from backend.tests.test_access_rule_spec import ADMIN, POWER

database = test_regions_spec.database
regions_world = test_regions_spec.regions_world
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')
D = 1402
KIND = image_metrics.KIND
COLOURS = [(90, 140, 200), (20, 30, 40), (250, 240, 10), (128, 0, 128), (5, 200, 90)]


# --- The world -------------------------------------------------------------------------------------------------------


async def world(r, count: int = 3, *, everyone: Optional[str] = None) -> list[int]:
    """Dataset D with `count` PNG samples on the data root; the work folder under the test's folder; no real AWS
    configuration read. The samples' ids."""
    root = r.folder / 'data'
    root.mkdir()
    seams.data_root(r, root)
    r.monkeypatch.setenv('FRIDGE_UMAP_MODEL_DIR', str(r.folder / 'models'))
    for name in ('AWS_CONFIG_FILE', 'AWS_SHARED_CREDENTIALS_FILE'):
        r.monkeypatch.setenv(name, str(r.folder / 'no-aws-file'))
    r.monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')
    seams.statistics_wait(r, 0)
    await r.dataset(D, is_global=everyone is not None, everyone=everyone)
    ids = []
    for n in range(count):
        output = io.BytesIO()
        Image.new('RGB', (24 + n, 16), COLOURS[n % len(COLOURS)]).save(output, format='PNG')
        (root / f'p{n}.png').write_bytes(output.getvalue())
        ids.append(await sample(r, f'p{n}.png'))
    return ids


async def sample(r, path: str, media_type: str = 'image') -> int:
    return await r.database.fetchval(
        'INSERT INTO samples (dataset_id, filepath, media_type) VALUES ($1, $2, $3) RETURNING id',
        D,
        path,
        media_type,
    )


async def start(r, **body: Any) -> uuid.UUID:
    answer = await r.call(ADMIN, 'POST', f'/api/datasets/{D}/image-metrics', json=body, params={'wait': 'false'})
    assert answer.status_code == 202, answer.text
    return uuid.UUID(answer.json()['job_id'])


def runner(r, placements=('server',)) -> ServerWorker:
    """A runner's slot that ends its time slice after each step."""
    pool = r.database.pool
    return ServerWorker(
        pool,
        {KIND: image_metrics.handler(pool)},
        heartbeat_connect=heartbeat_connector(r.url),
        policies={KIND: image_metrics.POLICY},
        placements=placements,
        step_budget_seconds=0.001,
    )


async def job_row(r, job_id) -> dict:
    return dict(await r.database.fetchrow('SELECT * FROM jobs WHERE id = $1', job_id))


async def to_the_end(r, job_id, slot: ServerWorker) -> dict:
    for _ in range(200):
        job = await job_row(r, job_id)
        if job['state'] not in ('queued', 'running'):
            return job
        await slot.run_once()
    raise AssertionError('the run did not end')


async def numbers(r) -> dict[int, dict]:
    rows = await r.database.fetch('SELECT id, metadata FROM samples WHERE dataset_id = $1 ORDER BY id', D)
    return {row['id']: {k: v for k, v in (row['metadata'] or {}).items() if k in image_metrics.EIGHT} for row in rows}


def work(job_id) -> Path:
    return LocalArtifactStore().work_dir(job_id)


class Scripted:
    """A compute worker as the test scripts it, over the worker routes."""

    def __init__(self, r, user: int = ADMIN):
        self.r, self.user = r, user
        self.headers: dict = {}
        self.id = ''
        self.job: Optional[dict] = None

    async def register(self, kinds=(KIND,)) -> 'Scripted':
        raw = secrets.token_urlsafe(32)
        await self.r.database.execute(
            "INSERT INTO api_tokens (user_id, token, name, scope) VALUES ($1, $2, 'worker', 'worker')",
            self.user,
            hash_token(raw),
        )
        self.headers = {'Authorization': f'Bearer {raw}'}
        answer = await self.r.client.post(
            '/api/workers/register',
            json={'name': 'desk', 'kinds': list(kinds)},
            headers=self.headers,
        )
        assert answer.status_code == 200, answer.text
        self.id = answer.json()['worker_id']
        return self

    def path(self, action: str) -> str:
        assert self.job is not None
        return f"/api/workers/{self.id}/jobs/{self.job['id']}/{action}"

    @property
    def lease(self) -> dict:
        assert self.job is not None
        return {'lease_token': self.job['lease_token']}

    @property
    def transfer(self) -> dict:
        """The headers of a file transfer: the lease in X-Fridge-Lease."""
        return {**self.headers, 'X-Fridge-Lease': self.lease['lease_token']}

    async def claim(self) -> Optional[dict]:
        answer = await self.r.client.post(f'/api/workers/{self.id}/claim', json={}, headers=self.headers)
        assert answer.status_code in (200, 204), answer.text
        self.job = answer.json() if answer.status_code == 200 else None
        return self.job

    async def unit(self) -> dict:
        answer = await self.r.client.get(self.path('files/unit.json'), headers=self.transfer)
        assert answer.status_code == 200, answer.text
        return answer.json()

    async def read(self, sample_id: int):
        return await self.r.client.get(self.path(f'media/{sample_id}'), headers=self.transfer)

    async def links(self, ids: list[int]):
        return await self.r.client.post(self.path('links'), json={**self.lease, 'ids': ids}, headers=self.headers)

    async def upload(self, body: bytes):
        return await self.r.client.put(self.path('files/answer.json'), content=body, headers=self.transfer)

    async def complete(self):
        return await self.r.client.post(self.path('complete'), json=self.lease, headers=self.headers)

    async def fail(self, retryable: bool):
        body = {**self.lease, 'error': {'type': 'Lost', 'message': 'the machine went'}, 'retryable': retryable}
        return await self.r.client.post(self.path('fail'), json=body, headers=self.headers)

    async def release(self):
        return await self.r.client.post(self.path('release'), json=self.lease, headers=self.headers)

    async def heartbeat(self):
        return await self.r.client.post(self.path('heartbeat'), json=self.lease, headers=self.headers)

    async def computed(self, unit: dict, through: Optional[int] = None) -> dict:
        """The answer computed from reads through the server, up to `through` (the unit's last id by default)."""
        through = unit['ids'][-1] if through is None else through
        samples = {}
        for sample_id in unit['ids']:
            if sample_id > through:
                break
            read = await self.read(sample_id)
            assert read.status_code == 200, read.text
            with Image.open(io.BytesIO(read.content)) as image:
                image.load()
                samples[str(sample_id)] = {'computed': compute_image_metrics(image)}
        return {'through': through, 'samples': samples}

    async def answer(self, answer: Any):
        body = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        uploaded = await self.upload(body)
        assert uploaded.status_code == 200, uploaded.text
        return await self.complete()


# --- 1.3: no worker, as today ----------------------------------------------------------------------------------------


@pytest.mark.parametrize('kinds', [None, ('map_refit',)])
def test_without_a_worker_for_the_kind_the_run_is_the_servers_and_writes_no_unit(regions_world, kinds):
    async def scenario(r):
        ids = await world(r)
        if kinds is not None:
            await Scripted(r).register(kinds)
        job_id = await start(r)
        slot = runner(r, ('server', 'compute'))
        for _ in range(50):
            job = await job_row(r, job_id)
            assert job['placement'] == 'server' and 'offer' not in (job['checkpoint'] or {})
            assert not work(job_id).exists()
            if job['state'] not in ('queued', 'running'):
                break
            await slot.run_once()
        assert job['state'] == 'succeeded'
        assert 'answers_refused' not in job['result'] and job['result']['computed'] == len(ids)

    regions_world(scenario)


# --- 1, 2, 3.1, 7, 16.1, 16.6: an offer, a worker's answer, the server's write ------------------------------------


def test_a_worker_computes_each_offered_unit_and_the_server_writes_its_numbers(regions_world):
    async def scenario(r):
        ids = await world(r)
        worker = await Scripted(r).register()
        job_id = await start(r)
        slot = runner(r, ('server', 'compute'))
        await slot.run_once()  # the offer: released though the slot takes compute work (3.3)
        job = await job_row(r, job_id)
        assert (job['state'], job['placement'], job['message']) == ('queued', 'compute', 'Offered to a compute worker')
        assert job['checkpoint']['offer']['unit'] == 1 and job['checkpoint']['examined'] == 0
        assert await slot.run_once() is False  # the slot leaves it to compute workers for its seconds (3.2)

        claimed = await worker.claim()
        assert claimed is not None and claimed['id'] == str(job_id)
        assert (await job_row(r, job_id))['message'] == 'A compute worker is computing'
        unit = await worker.unit()
        assert unit['unit'] == 1 and unit['ids'] == ids
        assert unit['seconds'] == image_metrics.WORKER_UNIT_SECONDS
        assert unit['image_seconds'] == image_metrics.unit_deadline()
        assert (unit['memory_wait_seconds'], unit['server_reads']) == (
            image_metrics.MEMORY_WAIT_SECONDS,
            image_metrics.SERVER_READS,
        )
        links = await worker.links(ids)
        assert links.json() == {'links': {str(i): {'via': 'server'} for i in ids}}  # local files
        read = await worker.read(ids[0])
        assert read.content == (r.folder / 'data/p0.png').read_bytes()
        assert read.headers['content-length'] == str(len(read.content))
        answer = await worker.computed(unit)
        done = await worker.answer(answer)
        assert done.json() == {'state': 'queued'}
        job = await job_row(r, job_id)
        assert (job['placement'], job['lease_token']) == ('server', None)
        assert (await numbers(r))[ids[0]] == {}  # nothing written before the server's step

        job = await to_the_end(r, job_id, slot)
        assert job['state'] == 'succeeded' and job['result']['computed'] == len(ids)
        stored = await numbers(r)
        for sample_id in ids:  # exactly what the worker sent
            assert stored[sample_id] == answer['samples'][str(sample_id)]['computed']
        assert not work(job_id).exists()  # the unit's files went after the write
        assert 'answers_refused' not in job['result']

    regions_world(scenario)


def test_an_answer_through_part_of_the_unit_leaves_the_rest_to_the_next_unit(regions_world):
    """7.4: the cursor moves to `through`; what the offer decided after it is not counted, and comes again."""

    async def scenario(r):
        ids = await world(r, 3)
        values = dict.fromkeys(image_metrics.EIGHT, 1.0)
        await r.database.execute('UPDATE samples SET metadata = $2 WHERE id = $1', ids[1], values)  # had the numbers
        worker = await Scripted(r).register()
        job_id = await start(r)
        slot = runner(r)
        await slot.run_once()
        await worker.claim()
        unit = await worker.unit()
        assert unit['ids'] == [ids[0], ids[2]]
        assert (await worker.answer(await worker.computed(unit, through=ids[0]))).status_code == 200
        await slot.run_once()  # the write
        job = await job_row(r, job_id)
        assert job['checkpoint']['cursor'] == ids[0] and job['checkpoint']['examined'] == 1
        assert job['checkpoint']['counts']['had_numbers'] == 0
        await slot.run_once()  # the next unit's offer
        await worker.claim()
        unit = await worker.unit()
        assert unit['unit'] == 2 and unit['ids'] == [ids[2]]
        await worker.answer(await worker.computed(unit))
        job = await to_the_end(r, job_id, slot)
        assert (job['result']['computed'], job['result']['had_numbers']) == (2, 1)
        assert job['progress_done'] == job['progress_total'] == 3

    regions_world(scenario)


# --- 3.2, 4.9, 1.2: an offer nobody claims ---------------------------------------------------------------------------


async def age(r, job_id, seconds: float):
    await r.database.execute(
        """UPDATE jobs SET updated_at = clock_timestamp() - $2::float8 * interval '1 second',
                           available_at = clock_timestamp() - $2::float8 * interval '1 second' WHERE id = $1""",
        job_id,
        seconds,
    )


def test_an_offer_nobody_claims_is_the_servers_after_its_seconds_and_none_is_offered_for_the_pause(regions_world):
    async def scenario(r):
        ids = await world(r, 3)
        seams.one_sample_a_unit(r)
        await Scripted(r).register()
        job_id = await start(r)
        slot = runner(r)  # server only
        await slot.run_once()
        assert (await job_row(r, job_id))['placement'] == 'compute'
        assert await slot.run_once() is False
        await age(r, job_id, image_metrics.OFFER_SECONDS + 1)
        assert await slot.run_once()  # taken back: the offer's end recorded first, alone (17.13)
        job = await job_row(r, job_id)
        assert job['placement'] == 'server' and 'offer' not in job['checkpoint']
        assert job['checkpoint']['cursor'] == 0 and job['checkpoint']['counts']['computed'] == 0
        assert job['message'] == 'Image metrics: 0 of 3 samples examined'
        ended = job['checkpoint']['offer_ended_at']
        now = await r.database.fetchval('SELECT extract(epoch FROM clock_timestamp())::float8')
        assert now - 5 < ended <= now

        real = image_metrics._publish

        async def failing(*args: Any) -> None:
            raise ConnectionError('the unit fails')

        r.monkeypatch.setattr(image_metrics, '_publish', failing)
        await slot.run_once()  # the server's own unit fails: the record stays
        job = await job_row(r, job_id)
        assert (job['failures'], job['checkpoint']['offer_ended_at']) == (1, ended)
        r.monkeypatch.setattr(image_metrics, '_publish', real)
        await r.database.execute('UPDATE jobs SET available_at = clock_timestamp() WHERE id = $1', job_id)
        await slot.run_once()
        job = await job_row(r, job_id)
        assert job['checkpoint']['cursor'] == ids[0] and job['checkpoint']['counts']['computed'] == 1
        await slot.run_once()  # within the pause: the server's
        job = await job_row(r, job_id)
        assert job['placement'] == 'server' and job['checkpoint']['cursor'] == ids[1]
        assert job['checkpoint']['offer_ended_at'] == ended
        r.monkeypatch.setattr(image_metrics, 'OFFER_PAUSE_SECONDS', 0)
        await slot.run_once()
        job = await job_row(r, job_id)
        assert job['placement'] == 'compute' and job['checkpoint']['offer']['unit'] == 2

    regions_world(scenario)


# --- 3.1: an offer is a worker's once --------------------------------------------------------------------------------


def test_a_second_claim_of_one_offer_gives_the_job_to_the_server(regions_world):
    async def scenario(r):
        await world(r, 2)
        first, second = await Scripted(r).register(), await Scripted(r).register()
        job_id = await start(r)
        await runner(r).run_once()
        assert await first.claim() is not None
        await r.database.execute(  # the first worker's machine is gone: its lease runs out
            "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1",
            job_id,
        )
        assert await second.claim() is None  # the expiry puts it back, after the queue's delay
        job = await job_row(r, job_id)
        assert (job['state'], job['failures'], job['placement']) == ('queued', 1, 'compute')
        await r.database.execute('UPDATE jobs SET available_at = clock_timestamp() WHERE id = $1', job_id)
        assert await second.claim() is None
        job = await job_row(r, job_id)
        assert (job['state'], job['placement']) == ('queued', 'server')

    regions_world(scenario)


# --- 4.2, 7.1, 7.3, 16.5: refused answers -----------------------------------------------------------------------------


def wrong(answer: dict, ids: list[int], how: str) -> Any:
    first = answer['samples'][str(ids[0])]['computed']
    if how == 'not the unit id':
        answer['samples']['999999'] = answer['samples'][str(ids[0])]
    elif how == 'a missing id':
        del answer['samples'][str(ids[1])]
    elif how == 'a ninth key':
        first['ninth'] = 1.0
    elif how == 'a missing key':
        del first['entropy']
    elif how == 'a true for a number':
        first['contrast'] = True
    elif how == 'a text for a number':
        first['contrast'] = '1.5'
    elif how == 'through not the units':
        answer['through'] = 999999
    elif how in ('NaN', 'Infinity', '-Infinity'):
        first['brightness'] = {'NaN': math.nan, 'Infinity': math.inf, '-Infinity': -math.inf}[how]
        return json.dumps(answer).encode()  # Python writes the constants as JSON's usual parsers read them
    elif how == 'two kinds in an entry':
        answer['samples'][str(ids[0])]['not_read'] = {'cause': 'missing', 'code': None}
    elif how == 'a code for a missing file':
        answer['samples'][str(ids[0])] = {'not_read': {'cause': 'missing', 'code': 'NoSuchKey'}}
    elif how == 'a fraction of a pixel':
        answer['samples'][str(ids[0])] = {'too_large': {'reason': 'memory', 'pixels': 1.5, 'bytes': None}}
    elif how == 'refused alike':
        for sample_id in ids:
            answer['samples'][str(sample_id)] = {'not_read': {'cause': 'refused', 'code': 'AccessDenied'}}
    elif how == 'not JSON':
        return b'{"through": '
    return answer


WRONG = [
    'not the unit id',
    'a missing id',
    'a ninth key',
    'a missing key',
    'a true for a number',
    'a text for a number',
    'through not the units',
    'NaN',
    'Infinity',
    '-Infinity',
    'two kinds in an entry',
    'a code for a missing file',
    'a fraction of a pixel',
    'refused alike',
    'not JSON',
]


@pytest.mark.parametrize('how', WRONG)
def test_a_wrong_answer_is_refused_writes_nothing_and_the_server_has_the_unit_at_once(regions_world, how):
    async def scenario(r):
        ids = await world(r, 2)
        worker = await Scripted(r).register()
        job_id = await start(r)
        slot = runner(r)
        await slot.run_once()
        await worker.claim()
        answer = wrong(await worker.computed(await worker.unit()), ids, how)
        refused = await worker.answer(answer)
        assert refused.status_code == 422, refused.text
        detail = refused.json()['detail']
        assert detail['code'] == 'answer_refused' and detail['message']
        job = await job_row(r, job_id)
        assert (job['state'], job['placement'], job['lease_token'], job['failures']) == ('queued', 'server', None, 0)
        assert job['checkpoint']['answers_refused'] == {'count': 1, 'last_reason': detail['message']}
        assert await r.database.fetchval('SELECT current_job_id FROM workers WHERE id = $1', worker.id) is None
        assert all(not values for values in (await numbers(r)).values())
        assert (await worker.heartbeat()).status_code == 409  # the worker holds nothing
        job = await to_the_end(r, job_id, slot)
        assert job['state'] == 'succeeded' and job['result']['computed'] == 2
        assert job['result']['answers_refused'] == {'count': 1, 'last_reason': detail['message']}

    regions_world(scenario)


def test_an_answer_over_its_bound_is_not_taken_and_completing_without_one_is_refused(regions_world):
    async def scenario(r):
        await world(r, 1)
        worker = await Scripted(r).register()
        job_id = await start(r)
        await runner(r).run_once()
        await worker.claim()
        bound = image_metrics.ANSWER_BYTES + image_metrics.ANSWER_BYTES_PER_SAMPLE
        assert (await worker.upload(b' ' * (bound + 1))).status_code == 413
        refused = await worker.complete()
        assert refused.status_code == 422 and refused.json()['detail']['message'] == 'no answer was uploaded'
        assert (await job_row(r, job_id))['placement'] == 'server'

    regions_world(scenario)


def test_an_answer_not_identified_as_an_image_is_counted_by_the_samples_media_type(regions_world):
    async def scenario(r):
        await world(r, 0)
        ids = [await sample(r, 'p0.png', 'unknown'), await sample(r, 'p1.png', 'image')]
        for n in range(2):
            (r.folder / f'data/p{n}.png').write_bytes(b'not an image')
        worker = await Scripted(r).register()
        job_id = await start(r)
        slot = runner(r)
        await slot.run_once()
        await worker.claim()
        entry = {'not_read': {'cause': 'unidentified', 'code': None}}
        assert (await worker.answer({'through': ids[1], 'samples': {str(i): entry for i in ids}})).status_code == 200
        job = await to_the_end(r, job_id, slot)
        assert job['result']['not_an_image'] == 1 and job['result']['could_not_be_read']['undecodable'] == 1

    regions_world(scenario)


def test_each_allowed_entry_is_counted_as_the_servers_own(regions_world):
    async def scenario(r):
        ids = await world(r, 4)
        worker = await Scripted(r).register()
        job_id = await start(r)
        slot = runner(r)
        await slot.run_once()
        await worker.claim()
        entries = [
            {'too_large': {'reason': 'time', 'pixels': None, 'bytes': 1234}},
            {'too_large': {'reason': 'memory', 'pixels': 5000, 'bytes': None}},
            {'short_of_memory': {'needed': 900, 'free': 100, 'pixels': 30, 'bytes': None}},
            {'not_read': {'cause': 'refused', 'code': 'AccessDenied'}},
        ]
        answer = {'through': ids[-1], 'samples': {str(i): e for i, e in zip(ids, entries)}}
        assert (await worker.answer(answer)).status_code == 200
        job = await to_the_end(r, job_id, slot)
        result = job['result']
        assert (result['too_large'], result['short_of_memory'], result['could_not_be_read']['refused']) == (2, 1, 1)
        named = result['named']
        assert [(e['id'], e.get('bytes'), e.get('pixels'), e['reason']) for e in named['too_large']] == [
            (ids[0], 1234, None, 'time'),
            (ids[1], None, 5000, 'memory'),
        ]
        assert named['short_of_memory'] == [
            {'id': ids[2], 'filepath': 'p2.png', 'needed': 900, 'free': 100, 'pixels': 30},
        ]

    regions_world(scenario)


# --- 1.1, 1.4, 4.6, 7.8: what an offer starts from, an owner who loses edit, files gone ---------------------------


def test_a_sample_waiting_for_memory_is_where_the_offer_starts_and_its_wait_is_dropped(regions_world):
    async def scenario(r):
        ids = await world(r, 2)
        seams.memory_budget(r, 10**9)
        seams.memory_free(r, 100)  # each picture needs more than is free now, less than the most
        job_id = await start(r)
        slot = runner(r)
        await slot.run_once()  # the server's unit ends before the first sample, which waits
        job = await job_row(r, job_id)
        assert job['checkpoint']['waiting']['id'] == ids[0] and 'waiting for memory' in job['message']
        worker = await Scripted(r).register()
        await slot.run_once()
        job = await job_row(r, job_id)
        assert job['placement'] == 'compute' and 'waiting' not in job['checkpoint']
        await worker.claim()
        assert (await worker.unit())['ids'] == ids

    regions_world(scenario)


def test_no_offer_while_the_run_owes_suspects_each_alone(regions_world):
    """1.1: the suspects the last failed try named are the server's, computed alone first."""

    async def scenario(r):
        ids = await world(r, 2)
        await Scripted(r).register()
        job_id = await start(r)
        await r.database.execute(
            'UPDATE jobs SET error = $2 WHERE id = $1',
            job_id,
            {'type': 'ComputeLost', 'message': 'lost', 'suspects': [ids[1]]},
        )
        await runner(r).run_once()
        job = await job_row(r, job_id)
        assert job['placement'] == 'server' and 'offer' not in job['checkpoint']
        assert job['checkpoint']['ahead'] == [ids[1]] and job['checkpoint']['counts']['computed'] == 1

    regions_world(scenario)


def test_an_owner_who_loses_edit_gets_409_and_the_unit_is_the_servers(regions_world):
    async def scenario(r):
        ids = await world(r, 1)
        await r.share(D, POWER, 'edit')
        worker = await Scripted(r, POWER).register()
        job_id = await start(r)
        slot = runner(r)
        await slot.run_once()
        assert await worker.claim() is not None
        await r.database.execute('DELETE FROM dataset_access WHERE dataset_id = $1 AND user_id = $2', D, POWER)
        assert (await worker.links(ids)).status_code == 409
        assert (await worker.read(ids[0])).status_code == 409
        assert (await worker.upload(b'{}')).status_code == 409
        assert (await worker.complete()).status_code == 409
        assert (await worker.fail(False)).json() == {'state': 'queued'}  # giving the job back stays open
        job = await job_row(r, job_id)
        assert (job['placement'], job['failures']) == ('server', 1)
        await r.database.execute('UPDATE jobs SET available_at = clock_timestamp() WHERE id = $1', job_id)
        assert (await to_the_end(r, job_id, slot))['result']['computed'] == 1

    regions_world(scenario)


def test_an_answered_unit_whose_files_are_gone_is_computed_by_the_server(regions_world):
    async def scenario(r):
        ids = await world(r, 2)
        worker = await Scripted(r).register()
        job_id = await start(r)
        slot = runner(r)
        await slot.run_once()
        await worker.claim()
        assert (await worker.answer(await worker.computed(await worker.unit()))).status_code == 200
        (work(job_id) / 'unit.json').unlink()
        await slot.run_once()  # the offer's end recorded
        job = await job_row(r, job_id)
        assert 'offer' not in job['checkpoint'] and 'offer_ended_at' in job['checkpoint']
        await slot.run_once()
        job = await job_row(r, job_id)
        assert job['checkpoint']['counts']['computed'] == len(ids)  # the server's own unit, from the cursor

    regions_world(scenario)


# --- 4.3, 4.4, 4.7: a worker's failure, release, cancel ---------------------------------------------------------------


@pytest.mark.parametrize('retryable', [False, True])
def test_a_reported_failure_is_one_failed_try_placed_for_the_server(regions_world, retryable):
    async def scenario(r):
        await world(r, 1)
        worker = await Scripted(r).register()
        job_id = await start(r)
        await runner(r).run_once()
        await worker.claim()
        assert (await worker.fail(retryable)).json() == {'state': 'queued'}
        job = await job_row(r, job_id)
        assert (job['state'], job['placement'], job['failures']) == ('queued', 'server', 1)

    regions_world(scenario)


def test_a_release_places_the_unit_for_the_server_with_no_failed_try(regions_world):
    async def scenario(r):
        await world(r, 1)
        worker = await Scripted(r).register()
        job_id = await start(r)
        slot = runner(r)
        await slot.run_once()
        await worker.claim()
        assert (await worker.release()).json() == {'state': 'queued'}
        job = await job_row(r, job_id)
        assert (job['state'], job['placement'], job['failures']) == ('queued', 'server', 0)
        assert (await to_the_end(r, job_id, slot))['result']['computed'] == 1

    regions_world(scenario)


def test_a_cancel_ends_an_unclaimed_offer_at_once_and_a_late_answer_writes_nothing(regions_world):
    async def scenario(r):
        await world(r, 1)
        worker = await Scripted(r).register()
        job_id = await start(r)
        await runner(r).run_once()
        assert (await r.call(ADMIN, 'POST', f'/api/jobs/{job_id}/cancel')).status_code in (200, 202)
        assert (await job_row(r, job_id))['state'] == 'cancelled'

        job_id = await start(r)
        await runner(r).run_once()
        await worker.claim()
        answer = await worker.computed(await worker.unit())
        assert (await r.call(ADMIN, 'POST', f'/api/jobs/{job_id}/cancel')).status_code in (200, 202)
        assert (await worker.heartbeat()).json()['cancel_requested'] is True
        assert (await worker.answer(answer)).json() == {'state': 'cancelled'}
        assert all(not values for values in (await numbers(r)).values())

    regions_world(scenario)


# --- 8: links --------------------------------------------------------------------------------------------------------


async def config(r, bucket: str, **columns: Any) -> None:
    names = ['name', 'bucket_name', *columns]
    await r.database.execute(
        f"INSERT INTO storage_configs ({', '.join(names)}) "
        f"VALUES ({', '.join(f'${n + 1}' for n in range(len(names)))})",
        bucket,
        bucket,
        *columns.values(),
    )


def test_links_are_signed_for_the_objects_own_bucket_and_key_or_say_through_the_server(regions_world, caplog):
    async def scenario(r):
        await world(r, 1)  # p0.png: a local file
        await config(
            r,
            'signed-bucket',
            region='eu-west-2',
            access_key_id='AKIDEXAMPLEONLY',
            secret_access_key_encrypted=encrypt_secret('made-up-secret-key'),
            endpoint_url='http://127.0.0.1:9',
        )
        await config(r, 'open-bucket', is_public_bucket=True, region='us-east-1', endpoint_url='http://127.0.0.1:9')
        await config(r, 'gcs-bucket', storage_type='gcs', endpoint_url='http://127.0.0.1:9')
        signed = await sample(r, 's3://signed-bucket/a/b c.png')
        public = await sample(r, 's3://open-bucket/x.png')
        gcs = await sample(r, 's3://gcs-bucket/y.png')
        local = await r.database.fetchval('SELECT min(id) FROM samples WHERE dataset_id = $1', D)
        worker = await Scripted(r).register()
        job_id = await start(r)
        await runner(r).run_once()
        await worker.claim()
        ids = (await worker.unit())['ids']
        assert sorted(ids) == sorted([local, signed, public, gcs])
        answer = await worker.links(ids)
        assert answer.status_code == 200, answer.text
        links = answer.json()['links']
        assert links[str(local)] == {'via': 'server'} and links[str(gcs)] == {'via': 'server'}
        assert links[str(signed)]['seconds'] == image_metrics.LINK_SECONDS == 600
        address = urlsplit(links[str(signed)]['url'])
        query = parse_qs(address.query)
        assert address.netloc == '127.0.0.1:9' and address.path == '/signed-bucket/a/b%20c.png'
        assert query['X-Amz-Algorithm'] == ['AWS4-HMAC-SHA256'] and query['X-Amz-Expires'] == ['600']
        assert query['X-Amz-Credential'][0].startswith('AKIDEXAMPLEONLY/')
        assert query['X-Amz-Credential'][0].endswith('/eu-west-2/s3/aws4_request')
        plain = urlsplit(links[str(public)]['url'])
        assert (plain.path, plain.query, links[str(public)]['seconds']) == ('/open-bucket/x.png', '', 600)

        r.monkeypatch.setattr(image_metrics, 'LINK_SECONDS', 30)  # read where it is used
        again = (await worker.links([signed, public])).json()
        assert parse_qs(urlsplit(again['links'][str(signed)]['url']).query)['X-Amz-Expires'] == ['30']
        assert again['links'][str(signed)]['seconds'] == again['links'][str(public)]['seconds'] == 30

        outside = await worker.links([signed, 999999])
        assert outside.status_code == 422 and '999999' in outside.text
        assert (await worker.links(list(range(1, 1002)))).status_code == 422
        job = await job_row(r, job_id)
        for column in ('checkpoint', 'args', 'result', 'message', 'error'):
            assert 'X-Amz' not in json.dumps(job[column]) and 'Signature' not in json.dumps(job[column])
        assert 'X-Amz-Signature' not in caplog.text
        await worker.release()
        assert (await worker.links([signed])).status_code == 409  # no live lease

    regions_world(scenario)


def test_a_link_never_lives_past_the_keys_that_signed_it(monkeypatch, tmp_path):
    for name in ('AWS_CONFIG_FILE', 'AWS_SHARED_CREDENTIALS_FILE'):
        monkeypatch.setenv(name, str(tmp_path / 'no-aws-file'))
    monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')
    config = storage.StorageConfig.__new__(storage.StorageConfig)
    config.s3_access_key, config.s3_secret_key, config.s3_region = 'AKIDEXAMPLEONLY', 'made-up', 'us-east-1'
    config.s3_endpoint_url, config.is_public_bucket = 'http://127.0.0.1:9', False
    signer = storage.LinkSigner(config)
    link = signer.link('bucket', 'key.png', 600)
    assert link is not None
    url, seconds = link
    assert seconds == 600 and 'X-Amz-Expires=600' in url

    class Expiring:
        def __init__(self, seconds: float):
            self._expiry_time = datetime.now(timezone.utc) + timedelta(seconds=seconds)

        def get_frozen_credentials(self):
            return None

    signer.credentials = Expiring(100)
    link = signer.link('bucket', 'key.png', 600)
    assert link is not None and 98 <= link[1] <= 100
    signer.credentials = Expiring(0.5)
    assert signer.link('bucket', 'key.png', 600) is None


# --- 9: reads through the server -------------------------------------------------------------------------------------


class StandIn:
    """An S3 client: each key's bytes, or the error storage answers for it."""

    def __init__(self, objects: dict[str, Any]):
        self.objects = objects

    def get_object(self, Bucket: str, Key: str, **_: Any) -> dict:
        found = self.objects[Key]
        if isinstance(found, tuple):
            code, status = found
            error = {'Error': {'Code': code, 'Message': code}, 'ResponseMetadata': {'HTTPStatusCode': status}}
            raise ClientError(error, 'GetObject')
        return {'Body': io.BytesIO(found), 'ContentLength': len(found), 'ContentType': 'image/png'}


def test_reads_through_the_server_stream_the_file_or_say_storages_answer(regions_world):
    async def scenario(r):
        ids = await world(r, 1)
        await config(r, 'stand-in-bucket')
        objects = {
            'ok.png': (r.folder / 'data/p0.png').read_bytes(),
            'gone.png': ('NoSuchKey', 404),
            'denied.png': ('AccessDenied', 403),
            'slow.png': ('SlowDown', 503),
            'keys.png': ('InvalidAccessKeyId', 403),  # any 403 is refused, with storage's code (8.4)
            'expired.png': ('ExpiredToken', 400),  # told by its code, whatever its status: storage as a whole
        }
        client = StandIn(objects)

        async def get_s3_client():
            return client

        async def backend(route, source=None):
            return SimpleNamespace(get_s3_client=get_s3_client)

        r.monkeypatch.setattr(media_read, 'backend_for_route', backend)
        keyed = {key: await sample(r, f's3://stand-in-bucket/{key}') for key in objects}
        missing = await sample(r, 'nowhere.png')
        worker = await Scripted(r).register()
        await start(r)
        await runner(r).run_once()
        await worker.claim()
        assert sorted((await worker.unit())['ids']) == sorted([*ids, *keyed.values(), missing])
        assert (await worker.links(list(keyed.values()))).json()['links'][str(keyed['ok.png'])] == {'via': 'server'}
        read = await worker.read(keyed['ok.png'])
        assert read.status_code == 200 and read.content == objects['ok.png']
        assert read.headers['content-length'] == str(len(objects['ok.png']))
        for key, status, code in (
            ('gone.png', 404, 'missing'),
            ('denied.png', 403, 'refused'),
            ('slow.png', 503, 'storage'),
            ('keys.png', 403, 'refused'),
            ('expired.png', 503, 'storage'),
        ):
            answer = await worker.read(keyed[key])
            assert answer.status_code == status
            assert answer.json()['detail'] == {'code': code, 'storage_code': objects[key][0]}
        answer = await worker.read(missing)
        assert (answer.status_code, answer.json()['detail']) == (404, {'code': 'missing', 'storage_code': None})
        assert (await worker.read(999999)).status_code == 422

    regions_world(scenario)


def test_reads_through_the_server_go_at_most_server_reads_at_once(regions_world):
    async def scenario(r):
        await world(r, 0)
        r.monkeypatch.setattr(image_metrics, 'SERVER_READS', 1)
        objects = {f'{n}.png': bytes([n]) * 2048 for n in range(3)}
        store = seams.object_store(r, 'slow-bucket', objects, slow=dict.fromkeys(objects, 0.3))
        ids = [await sample(r, f's3://slow-bucket/{key}') for key in objects]
        worker = await Scripted(r).register()
        await start(r)
        await runner(r).run_once()
        await worker.claim()
        reads = await asyncio.gather(*(worker.read(sample_id) for sample_id in ids))
        assert [read.content for read in reads] == list(objects.values())
        assert store.most_held == 1
        assert workers._reads()._max_workers == 1
        r.monkeypatch.setattr(image_metrics, 'SERVER_READS', 3)
        assert workers._reads()._max_workers == 3  # a pool made for another number is replaced

    regions_world(scenario)


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='a thread has a priority of its own on Linux')
def test_the_reads_threads_run_at_the_lowest_priority_and_nothing_else_does(monkeypatch):
    """Rule 9.4's lever, the server's: a thread of the reads pool lowers its own priority to the lowest when it starts;
    the threads that made the pool (the API's own) keep theirs."""
    monkeypatch.setattr(image_metrics, 'SERVER_READS', 1)
    before = os.getpriority(os.PRIO_PROCESS, 0)
    pool = workers._reads()
    assert pool.submit(os.getpriority, os.PRIO_PROCESS, 0).result(timeout=30) == 19
    assert os.getpriority(os.PRIO_PROCESS, 0) == before


# --- 7.9: the work folders' cleanup ----------------------------------------------------------------------------------


def test_the_cleanup_keeps_every_unfinished_jobs_work_folder_whatever_its_kind(regions_world):
    async def scenario(r):
        await world(r, 0)
        store = LocalArtifactStore()
        running = await job_queue.enqueue_job(r.database.pool, KIND, dataset_id=D, lane='background')
        refit = await job_queue.enqueue_job(r.database.pool, map_refit.KIND, dataset_id=D, lane='maintenance')
        ended = await job_queue.enqueue_job(r.database.pool, KIND, dataset_id=D, lane='background')
        await r.database.execute("UPDATE jobs SET state = 'cancelled', finished_at = now() WHERE id = $1", ended['id'])
        for job in (running, refit, ended):
            staged = store.staging_dir(job['id'], uuid.uuid4())
            staged.mkdir(parents=True)
            (staged / 'answer.json').write_text('{}')
            (store.work_dir(job['id']) / 'unit.json').write_text('{}')
        await map_refit.sweep(r.database.pool, store)
        assert store.work_dir(running['id']).is_dir() and store.work_dir(refit['id']).is_dir()
        assert not store.work_dir(ended['id']).exists()

    regions_world(scenario)


# --- 16.8, 3.5: the kinds ---------------------------------------------------------------------------------------------


def test_a_worker_registers_for_both_kinds_and_its_claim_takes_the_kinds_policy(regions_world):
    async def scenario(r):
        await world(r, 1)
        assert workers.COMPUTE_KINDS == ('map_refit', 'image_metrics')
        assert workers.REMOTE_KINDS[KIND].policy is image_metrics.POLICY
        assert job_queue.RUNNABLE_KINDS['compute'] == {'map_refit', 'image_metrics'}
        worker = await Scripted(r).register(('map_refit', KIND))
        capabilities = await r.database.fetchval('SELECT capabilities FROM workers WHERE id = $1', worker.id)
        assert capabilities['kinds'] == ['image_metrics', 'map_refit']
        job_id = await start(r)
        await runner(r).run_once()
        await worker.claim()
        job = await job_row(r, job_id)
        assert (job['max_failures'], job['retry_seconds']) == (image_metrics.POLICY.max_failures, 5)

    regions_world(scenario)


def test_no_offer_to_a_power_user_who_cannot_edit_the_dataset_nor_to_a_silent_or_busy_worker(regions_world):
    """1.2, 10.2: the free worker that may take the run is compute_launcher.free_workers' for the kind."""

    async def scenario(r):
        ids = await world(r, 4)
        seams.one_sample_a_unit(r)
        worker = await Scripted(r, POWER).register()  # D is private: its owner may not edit it
        job_id = await start(r)
        slot = runner(r)

        async def unit_by(placement: str, cursor: int) -> None:
            await slot.run_once()
            job = await job_row(r, job_id)
            assert (job['placement'], job['checkpoint']['cursor']) == (placement, cursor)

        await unit_by('server', ids[0])
        await r.database.execute('UPDATE workers SET user_id = $2 WHERE id = $1', worker.id, ADMIN)
        await r.database.execute(
            "UPDATE workers SET heartbeat_at = clock_timestamp() - interval '61 seconds' WHERE id = $1",
            worker.id,
        )
        await unit_by('server', ids[1])
        await r.database.execute(
            'UPDATE workers SET heartbeat_at = clock_timestamp(), current_job_id = $2 WHERE id = $1',
            worker.id,
            job_id,
        )
        await unit_by('server', ids[2])
        await r.database.execute('UPDATE workers SET current_job_id = NULL WHERE id = $1', worker.id)
        await unit_by('compute', ids[2])  # offered, the cursor where it was

    regions_world(scenario)
