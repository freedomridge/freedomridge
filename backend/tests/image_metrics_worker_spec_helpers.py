"""The shared world of the spec tests of contract g14b (a compute worker computes image metrics). Written from the
contract (DRAFT 4, its section 16 with review 4's lines), not from the code.

The tests: test_image_metrics_worker_spec_offer.py (when a unit is offered, and to whom: T1 to T3, T5, T18, T29,
T31), test_image_metrics_worker_spec_endings.py (every ending of an offer and the queue's hold: T4, T6, T7, T9 to T13,
T23, T24), test_image_metrics_worker_spec_answer.py (the answer and its check: T14 to T17, T27, T28),
test_image_metrics_worker_spec_reads.py (links and reads through the server: T19, T20, T34),
test_image_metrics_worker_spec_sdk.py (the real SDK worker: T2's numbers, T21, T22, T25, T26, T30, T33, T34's bound)
and test_image_metrics_worker_spec_queue.py (the queue's other kinds, rule 3.6's count, the files' life: T8, T32,
T35, and the pins of section 12).

The world is the image metrics spec tests' (test_image_metrics_spec.py: a database of its own per test, the whole app
in the test's process, users signed in with API tokens, files under a data root of the test's own). What is added:

- A compute worker's owner connects with a worker token (`worker_token`). A scripted worker (`ScriptedWorker`)
  speaks the worker routes over HTTP only, with section 16's shapes: register, claim, download `unit.json`, links,
  reads through the server, upload `answer.json`, complete, fail, release, heartbeat. It answers what a test tells it:
  a right answer computed with the SDK's own `fridge.compute_image_metrics`, a partial one, chosen entries, or a raw
  file.
- A server runner slot for runs (`runner`), its placements as JOB_RUNNER_PLACEMENTS names them; its time slice ends
  after one step, so each `run_once` is one step of the run.
- Time: the 60 seconds of an offer pass by moving the job's `updated_at` and `available_at` back (`hold_passes`, rule
  16.7); the 10 minutes after an offer that ended without an accepted answer pass by setting
  `image_metrics.OFFER_PAUSE_SECONDS` and waiting on the database's clock (`pause_passes`), for the wait of the one
  offer that needs them passed and no longer. No test sleeps through either.
- Storage that signs (`signing_store`): a storage configuration of the database (`s3`, `minio`, `gcs`, or a public
  bucket) with made-up keys, whose server-side S3 client is the real boto3 client with `get_object` answered by a
  stand-in (so the server's own reads, and its reads for a worker, read the test's bytes and nothing leaves the
  machine; signing never needs the network). The environment's own route with keys that expire (`env_store`): a
  credential process of the test's own, in a config file of the test's own (nothing under the home folder is read).
- What a link reaches (`LinkStore`): the stand-in that answers a link as storage would, after checking its SigV4
  signature with the configuration's made-up secret and its expiry, by a script of answers a test gives.
- The real SDK worker (`sdk_worker`): `python -m fridge.worker`'s `main` in a thread of the test, its HTTP calls
  answered here (the app for the server's address, `LinkStore` for a link's host, a connect timeout for an
  unreachable host; nothing reaches a network), every call recorded. Its seams are the contract's own (17.3, 17.4,
  17.15), on `fridge.image_metrics_worker` (`worker_module`): its two memory numbers (`worker_memory`), its two
  computing steps (`worker_steps`, stood in by the module-level functions of image_metrics_worker_spec_faults.py,
  which a computing process imports without the whole app) and its links' connect timeout.

Where the contract left a point open, the spec writer asked (g14b-spec-notes.md, questions Q1 to Q19), and the
contract's section 17 settled each; the tests hold those answers.
"""

import asyncio
import hashlib
import hmac
import importlib
import io
import json
import logging
import secrets
import shlex
import signal
import sys
import threading
import time
import urllib.parse
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Optional, Sequence
from uuid import UUID

import fridge
import httpx
import pytest
import requests
from botocore.exceptions import ClientError
from PIL import Image, UnidentifiedImageError

from backend import image_metrics, main, storage
from backend.crypto import encrypt_secret, hash_token
from backend.job_heartbeat import heartbeat_connector
from backend.job_runner import ServerWorker
from backend.map_artifacts import LocalArtifactStore
from backend.routers import workers
from backend.tests import image_metrics_seams as seams
from backend.tests import test_image_metrics_spec as spec
from backend.tests.image_metrics_worker_spec_faults import DOOMED
from backend.tests.test_access_rule_spec import ADMIN
from backend.tests.test_image_metrics_spec import METRICS, Outcome, read_result
from backend.tests.test_regions_spec import Regions

KIND = 'image_metrics'
REFIT = 'map_refit'
# Section 16.6, word for word.
OFFERED = 'Offered to a compute worker'
COMPUTING = 'A compute worker is computing'
# Section 16.5's code.
ANSWER_REFUSED = 'answer_refused'
# Rule 3.2's 60 seconds (16.7: image_metrics.OFFER_SECONDS = 60), passed in a test by moving the job's times back.
OFFER_SECONDS = 60
# A runner's placements, as JOB_RUNNER_PLACEMENTS names them.
ONE_MACHINE = ('server', 'compute')
SERVER_ONLY = ('server',)
UNFINISHED = ('queued', 'running')
FINAL = ('succeeded', 'failed', 'cancelled')
# Made-up keys and places: no real account, no real host (`.invalid` never resolves).
KEY_ID = 'AKIDG14BSPECNOTREAL0'
SECRET = 'g14bSpecMadeUpSecretKeyNotRealAtAll00000'
REGION = 'eu-west-2'
OBJECTS_HOST = 'objects.invalid:9000'
OBJECTS_ENDPOINT = f'http://{OBJECTS_HOST}'
UNREACHABLE_HOST = 'unreachable.invalid:9000'
UNREACHABLE_ENDPOINT = f'http://{UNREACHABLE_HOST}'
# The words of the 12-hour rule (g22 rule 8, g25 rule 2): never shown for a run (rule 11.2).
TWELVE_HOURS = ('cancelled if none starts it', 'hours')
# The line the SDK worker prints when it falls back to map re-fits alone (10.3, 17.5), word for word.
FALLBACK_LINE = 'This server takes no image metrics from workers; taking map re-fits only.'


def worker_module() -> Any:
    """The SDK's worker module for this kind (17.3, 17.4, 17.15: `fridge.image_metrics_worker`, with
    `memory_most`, `memory_free`, `compute_step`, `alone_step` and `LINK_CONNECT_SECONDS`). A
    ModuleNotFoundError before the change: the first new thing."""
    return importlib.import_module('fridge.image_metrics_worker')


def worker_memory(r: Regions, *, most: int, free: int) -> None:
    """From now until the test ends, the SDK worker's two memory numbers (17.3: called at each admission) are
    `most` and `free`, whatever the machine has."""
    module = worker_module()
    r.monkeypatch.setattr(module, 'memory_most', lambda: most)
    r.monkeypatch.setattr(module, 'memory_free', lambda: free)


def worker_steps(r: Regions, compute: Any, alone: Any) -> None:
    """From now until the test ends, the SDK worker hands its computings to `compute` and `alone` (17.4: module-level
    functions, pickled by reference into the computing processes)."""
    module = worker_module()
    r.monkeypatch.setattr(module, 'compute_step', compute)
    r.monkeypatch.setattr(module, 'alone_step', alone)


def doomed_png(colour: tuple[int, int, int] = (90, 30, 150), size: tuple[int, int] = (8, 8)) -> bytes:
    """A PNG of a flat colour carrying DOOMED in a text chunk: the image the stand-in steps act a fault out on."""
    from PIL import PngImagePlugin

    info = PngImagePlugin.PngInfo()
    info.add_text('g14b', DOOMED.decode())
    buffer = io.BytesIO()
    Image.new('RGB', size, colour).save(buffer, format='PNG', pnginfo=info)
    data = buffer.getvalue()
    assert DOOMED in data
    return data


def pinned(module: Any, name: str) -> Any:
    """A name section 16 pins, read from its module (an AttributeError before the change: the first new thing)."""
    return getattr(module, name)


async def until(check: Callable[[], Any], what: str, *, seconds: float = 30.0, every: float = 0.05) -> Any:
    """Waits until `check()` (a coroutine function or a plain one) gives something true, at most `seconds`: a
    condition with a deadline, never a fixed sleep."""
    deadline = time.monotonic() + seconds
    while True:
        found = check()
        if asyncio.iscoroutine(found):
            found = await found
        if found:
            return found
        assert time.monotonic() < deadline, f'waited {seconds:g} s for {what}'
        await asyncio.sleep(every)


# --- Files and rows ---


def models_dir(r: Regions) -> LocalArtifactStore:
    """From now until the test ends, the work folders (map_artifacts: FRIDGE_UMAP_MODEL_DIR) are under the test's own
    folder, for the runner, the routes and the cleanup alike. The store over them."""
    root = r.folder / 'models'
    root.mkdir(exist_ok=True)
    r.monkeypatch.setenv('FRIDGE_UMAP_MODEL_DIR', str(root))
    return LocalArtifactStore(root)


def work_dir(job_id: str) -> Path:
    """The job's work folder (16.1: where `unit.json` is)."""
    return LocalArtifactStore().work_dir(job_id)


def unit_path(job_id: str) -> Path:
    return work_dir(job_id) / 'unit.json'


def files_named(job_id: str, name: str) -> list[Path]:
    """Every file of that name anywhere in the job's work folder (a staged answer is in a lease's folder)."""
    folder = work_dir(job_id)
    return sorted(folder.rglob(name)) if folder.is_dir() else []


async def job_row(r: Regions, job_id: str) -> dict[str, Any]:
    found = await r.database.fetchrow(
        'SELECT jobs.*, controls.cancel_requested FROM jobs JOIN job_controls controls ON controls.job_id = jobs.id '
        'WHERE jobs.id = $1',
        UUID(job_id),
    )
    assert found is not None, job_id
    return dict(found)


async def shown(r: Regions, job_id: str) -> dict[str, Any]:
    """GET /api/jobs/{id}, as its submitter (the admin) reads it."""
    return await spec.job(r, job_id)


async def message(r: Regions, job_id: str) -> Optional[str]:
    """The job's message as GET /api/jobs/{id} shows it (`progress.message`, the Jobs panel's line)."""
    return (await shown(r, job_id))['progress']['message']


async def db_now(r: Regions) -> datetime:
    return await r.database.fetchval('SELECT clock_timestamp()')


async def assert_offered(r: Regions, job_id: str, unit: Optional[int] = None) -> dict[str, Any]:
    """The run's step is offered (rule 2.2): queued, placed for compute, its message 16.6's, `unit.json` in its work
    folder (16.1). The file's content; with `unit`, its offer number is that."""
    row = await job_row(r, job_id)
    assert (row['state'], row['placement']) == ('queued', 'compute'), row
    assert await message(r, job_id) == OFFERED, await shown(r, job_id)
    path = unit_path(job_id)
    assert path.is_file(), f'no unit.json in {work_dir(job_id)}'
    content = json.loads(path.read_text())
    assert isinstance(content, dict), content
    if unit is not None:
        assert content.get('unit') == unit, content
    return content


async def assert_not_offered(r: Regions, job_id: str) -> None:
    """No offer stands: the job is not placed for compute, and its message is not the offer's."""
    row = await job_row(r, job_id)
    assert row['placement'] == 'server' or row['state'] in FINAL, row
    assert await message(r, job_id) != OFFERED, await shown(r, job_id)


async def hold_passes(r: Regions, job_id: str, seconds: float = OFFER_SECONDS + 1) -> None:
    """The job's `updated_at` and `available_at` moved `seconds` into the past, as if that long had gone by (16.7: the
    only way a test passes an offer's 60 seconds)."""
    await r.database.execute(
        """UPDATE jobs SET updated_at = updated_at - $2::float8 * interval '1 second',
               available_at = available_at - $2::float8 * interval '1 second'
           WHERE id = $1""",
        UUID(job_id),
        float(seconds),
    )


async def ready_now(r: Regions, job_id: str) -> None:
    """A job put back with the queue's retry delay made ready now (the queue's own delay, not an offer's hold)."""
    await r.database.execute(
        'UPDATE jobs SET available_at = LEAST(available_at, clock_timestamp()) WHERE id = $1',
        UUID(job_id),
    )


@asynccontextmanager
async def pause_passes(r: Regions, job_id: str, seconds: float = 0.3) -> AsyncIterator[None]:
    """For the block only, the pause after an offer that ended without an accepted answer (rule 4.9) is `seconds`
    (16.7: image_metrics.OFFER_PAUSE_SECONDS), waited out first on the database's clock, counted from the job's last
    publication (which is after the server's unit that started the pause). The block is the wait for the one offer
    the pause was shortened for; when it ends, the real pause is back, so an offer that ends later without an accepted
    answer forbids the next one for the whole of the test, however long the server's steps take."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(image_metrics, 'OFFER_PAUSE_SECONDS', seconds)
        since = (await job_row(r, job_id))['updated_at']
        await until(
            lambda: r.database.fetchval(
                "SELECT clock_timestamp() > $1::timestamptz + $2::float8 * interval '1 second'",
                since,
                seconds + 0.05,
            ),
            'the pause after an offer to pass on the database clock',
            seconds=seconds + 30,
        )
        yield


# --- The result ---


def whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def outcome_of(result: Any) -> tuple[Outcome, Optional[dict[str, Any]]]:
    """A run's result: g14's eleven keys exactly (read_result), and 16.5's `answers_refused` only where an answer was
    refused, then exactly {count, last_reason}, the count a whole number above 0 and the reason a text."""
    refused = None
    if isinstance(result, dict) and 'answers_refused' in result:
        result = dict(result)
        refused = result.pop('answers_refused')
        assert isinstance(refused, dict) and set(refused) == {'count', 'last_reason'}, refused
        assert whole(refused['count']) and refused['count'] > 0, refused
        assert isinstance(refused['last_reason'], str) and refused['last_reason'], refused
    return read_result(result), refused


async def ended(r: Regions, job_id: str) -> tuple[Outcome, Optional[dict[str, Any]]]:
    """The succeeded run's result, as outcome_of reads it."""
    found = await shown(r, job_id)
    assert found['state'] == 'succeeded', found
    return outcome_of(found['result'])


# The signing and HTTP libraries, whose own DEBUG records are not held (8.6: the signing library writes what it signs
# at its own DEBUG level, as for every request the server already signs, and the server never switches that on).
LIBRARIES = ('botocore', 'boto3', 'urllib3', 's3transfer')


def logged(records: list[logging.LogRecord]) -> str:
    """What 8.6 calls logged: every record of INFO or above from any logger, and every record at any level from a
    logger that is not one of the signing and HTTP libraries'."""
    held = [
        record for record in records if record.levelno >= logging.INFO or record.name.split('.')[0] not in LIBRARIES
    ]
    return '\n'.join(f'{record.name} {record.getMessage()}' for record in held)


# --- Worker tokens, and the scripted worker ---


async def worker_token(r: Regions, user_id: int) -> str:
    """A worker token (scope 'worker') of the user, as Settings makes one. The raw token."""
    raw = secrets.token_urlsafe(32)
    await r.database.execute(
        "INSERT INTO api_tokens (user_id, token, name, scope) VALUES ($1, $2, 'g14b worker', 'worker')",
        user_id,
        hash_token(raw),
    )
    return raw


class StorageAsAWhole(Exception):
    """Storage answered a read as a whole (rule 5.8): a server error, a slow-down."""

    def __init__(self, status: int, code: Optional[str]):
        super().__init__(f'{status} {code}')
        self.status, self.code = status, code


def entry_of(data: bytes) -> dict[str, Any]:
    """Section 16.2's entry for an image's bytes, as a worker computes it with the SDK's own function (rule 5.6)."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            values = fridge.compute_image_metrics(image)
    except UnidentifiedImageError:
        return {'not_read': {'cause': 'unidentified', 'code': None}}
    except Exception:
        return {'not_read': {'cause': 'undecodable', 'code': None}}
    return {'computed': {name: float(values[name]) for name in METRICS}}


def answer_file(through: int, entries: dict[int, dict[str, Any]]) -> bytes:
    """Section 16.2's answer file."""
    return json.dumps({'through': through, 'samples': {str(key): value for key, value in entries.items()}}).encode()


def computed(values: Optional[dict[str, Any]] = None, **changed: Any) -> dict[str, Any]:
    """A `computed` entry: the eight keys (each 1.25 unless given), with `changed` over them."""
    numbers: dict[str, Any] = dict.fromkeys(METRICS, 1.25) if values is None else dict(values)
    numbers.update(changed)
    return {'computed': numbers}


class ScriptedWorker:
    """A compute worker that speaks the worker routes over HTTP only (section 16's shapes) and answers what a test
    tells it. Its owner connects with a worker token of their own."""

    def __init__(self, r: Regions, owner: int = ADMIN, kinds: Sequence[str] = (KIND,), name: str = 'scripted'):
        self.r, self.owner, self.kinds, self.name = r, owner, list(kinds), name
        self.token: Optional[str] = None
        self.id: Optional[str] = None
        # What a link reaches: (status, body, storage's code), given by the test (LinkStore.answer).
        self.fetch: Optional[Callable[[str], tuple[int, bytes, Optional[str]]]] = None

    @property
    def headers(self) -> dict[str, str]:
        assert self.token is not None, 'register first'
        return {'Authorization': f'Bearer {self.token}'}

    def leased(self, job: dict[str, Any]) -> dict[str, str]:
        return {**self.headers, 'X-Fridge-Lease': job['lease_token']}

    def path(self, job: dict[str, Any], action: str) -> str:
        return f"/api/workers/{self.id}/jobs/{job['id']}/{action}"

    async def register_response(self) -> httpx.Response:
        if self.token is None:
            self.token = await worker_token(self.r, self.owner)
        return await self.r.client.post(
            '/api/workers/register',
            json={'name': self.name, 'kinds': self.kinds},
            headers=self.headers,
        )

    async def register(self) -> 'ScriptedWorker':
        """Registered for its kinds (16.8: two may be named), which must be accepted."""
        response = await self.register_response()
        assert response.status_code == 200, (self.kinds, response.status_code, response.text)
        self.id = response.json()['worker_id']
        return self

    async def claim_response(self) -> httpx.Response:
        return await self.r.client.post(f'/api/workers/{self.id}/claim', json={}, headers=self.headers)

    async def claim(self) -> Optional[dict[str, Any]]:
        """The job its claim gets (with its lease), or None (204)."""
        response = await self.claim_response()
        assert response.status_code in (200, 204), (response.status_code, response.text)
        return response.json() if response.status_code == 200 else None

    async def claimed(self, job_id: str) -> dict[str, Any]:
        """Its claim, which must get that run."""
        job = await self.claim()
        assert job is not None and job['id'] == job_id and job['kind'] == KIND, job
        return job

    async def unit_response(self, job: dict[str, Any]) -> httpx.Response:
        return await self.r.client.get(self.path(job, 'files/unit.json'), headers=self.leased(job))

    async def unit(self, job: dict[str, Any]) -> dict[str, Any]:
        """The unit's file (16.1), downloaded through the existing files route."""
        response = await self.unit_response(job)
        assert response.status_code == 200, (response.status_code, response.text)
        content = json.loads(response.content)
        assert isinstance(content, dict) and isinstance(content.get('ids'), list), content
        return content

    async def links(self, job: dict[str, Any], ids: Sequence[int]) -> httpx.Response:
        return await self.r.client.post(
            self.path(job, 'links'),
            json={'lease_token': job['lease_token'], 'ids': list(ids)},
            headers=self.headers,
        )

    async def read(self, job: dict[str, Any], sample_id: int) -> httpx.Response:
        return await self.r.client.get(self.path(job, f'media/{sample_id}'), headers=self.leased(job))

    async def upload(self, job: dict[str, Any], data: bytes, name: str = 'answer.json') -> httpx.Response:
        return await self.r.client.put(
            f"{self.path(job, f'files/{name}')}?offset=0",
            content=data,
            headers=self.leased(job),
        )

    async def complete(self, job: dict[str, Any]) -> httpx.Response:
        """`complete` with the lease alone: the answer is the uploaded file (rule 5.1)."""
        return await self.r.client.post(
            self.path(job, 'complete'),
            json={'lease_token': job['lease_token']},
            headers=self.headers,
        )

    async def fail(
        self,
        job: dict[str, Any],
        *,
        retryable: bool,
        error_type: str = 'WorkerError',
        text: str = 'lost',
    ) -> httpx.Response:
        return await self.r.client.post(
            self.path(job, 'fail'),
            json={
                'lease_token': job['lease_token'],
                'error': {'type': error_type, 'message': text},
                'retryable': retryable,
            },
            headers=self.headers,
        )

    async def release(self, job: dict[str, Any]) -> httpx.Response:
        return await self.r.client.post(
            self.path(job, 'release'),
            json={'lease_token': job['lease_token']},
            headers=self.headers,
        )

    async def heartbeat(self, job: dict[str, Any], text: Optional[str] = None) -> httpx.Response:
        body: dict[str, Any] = {'lease_token': job['lease_token']}
        if text is not None:
            body['message'] = text
        return await self.r.client.post(self.path(job, 'heartbeat'), json=body, headers=self.headers)

    async def contents(self, job: dict[str, Any], ids: Sequence[int]) -> dict[int, Any]:
        """Each id's bytes as the worker reads them (links asked 256 at a time, rule 8.1; a link read with `fetch`, an
        id the links answer `via: server` read through the server), or its not-read entry. StorageAsAWhole for a
        server error or a slow-down (rule 5.8)."""
        found: dict[int, Any] = {}
        for start in range(0, len(ids), 256):
            batch = list(ids[start : start + 256])
            answered = await self.links(job, batch)
            assert answered.status_code == 200, (answered.status_code, answered.text)
            links = answered.json()['links']
            for sample_id in batch:
                link = links[str(sample_id)]
                if link.get('via') == 'server':
                    response = await self.read(job, sample_id)
                    status, body = response.status_code, response.content
                    code = response.json()['detail'].get('storage_code') if status in (403, 404, 503) else None
                else:
                    assert self.fetch is not None, ('a link the test gave no store for', link)
                    status, body, code = self.fetch(link['url'])
                if status == 200:
                    found[sample_id] = body
                elif status == 404:
                    found[sample_id] = {'not_read': {'cause': 'missing', 'code': None}}
                elif status == 403:
                    found[sample_id] = {'not_read': {'cause': 'refused', 'code': code}}
                else:
                    raise StorageAsAWhole(status, code)
        return found

    async def right(self, job: dict[str, Any], ids: Sequence[int]) -> dict[int, dict[str, Any]]:
        """The right entry of each id, computed as a worker computes it."""
        return {
            sample_id: entry_of(value) if isinstance(value, bytes) else value
            for sample_id, value in (await self.contents(job, ids)).items()
        }

    async def answer(
        self,
        job: dict[str, Any],
        *,
        through: Optional[int] = None,
        entries: Optional[dict[int, dict[str, Any]]] = None,
        raw: Optional[bytes] = None,
    ) -> httpx.Response:
        """Downloads the unit, answers it and completes: `raw`, that file as it is; else the unit's ids up to
        `through` (its last id by default), each `entries[id]` where given and its right entry otherwise. The
        response of `complete`."""
        if raw is None:
            ids = list((await self.unit(job))['ids'])
            through = ids[-1] if through is None else through
            wanted = [sample_id for sample_id in ids if sample_id <= through]
            given = dict(entries or {})
            reading = [sample_id for sample_id in wanted if sample_id not in given]
            found = await self.right(job, reading) if reading else {}
            raw = answer_file(through, {sample_id: given.get(sample_id) or found[sample_id] for sample_id in wanted})
        uploaded = await self.upload(job, raw)
        assert uploaded.status_code in (200, 413), (uploaded.status_code, uploaded.text)
        return await self.complete(job)

    async def answers(self, job: dict[str, Any], **plan: Any) -> None:
        """`answer`, which must be accepted."""
        response = await self.answer(job, **plan)
        assert response.status_code == 200, (response.status_code, response.text)

    async def silent(self, seconds: float = 120) -> None:
        """Last heard from `seconds` ago: no longer a free worker (Words: heard from in the last 60 seconds)."""
        await self.r.database.execute(
            "UPDATE workers SET heartbeat_at = clock_timestamp() - $2::float8 * interval '1 second' WHERE id = $1",
            self.id,
            float(seconds),
        )

    async def heard_now(self) -> None:
        await self.r.database.execute('UPDATE workers SET heartbeat_at = clock_timestamp() WHERE id = $1', self.id)

    async def holds(self) -> Optional[UUID]:
        """The job the server records it holds (workers.current_job_id)."""
        return await self.r.database.fetchval('SELECT current_job_id FROM workers WHERE id = $1', self.id)


async def scripted(
    r: Regions,
    owner: int = ADMIN,
    kinds: Sequence[str] = (KIND,),
    name: str = 'scripted',
) -> ScriptedWorker:
    """A scripted worker, registered."""
    return await ScriptedWorker(r, owner, kinds, name).register()


def refused_detail(response: httpx.Response) -> str:
    """Section 16.5: a refused answer is 422 with detail {code: answer_refused, message}. The message."""
    assert response.status_code == 422, (response.status_code, response.text)
    detail = response.json()['detail']
    assert isinstance(detail, dict) and detail.get('code') == ANSWER_REFUSED, detail
    assert isinstance(detail.get('message'), str) and detail['message'], detail
    return detail['message']


# --- The server's runner ---


def runner(r: Regions, placements: tuple[str, ...] = ONE_MACHINE, *, budget: float = 1e-6) -> ServerWorker:
    """A runner slot of the app's own for runs, taking `placements` (JOB_RUNNER_PLACEMENTS), with the handler and
    POLICY of the kind's module as they are when it is made; its time slice ends after one step."""
    module = spec.kind_module()
    return ServerWorker(
        r.database.pool,
        {KIND: module.handler(r.database.pool)},
        heartbeat_connect=heartbeat_connector(r.url),
        policies={KIND: module.POLICY},
        placements=placements,
        step_budget_seconds=budget,
    )


async def step(slot: ServerWorker) -> bool:
    """One claim of the slot and the step it runs: whether it claimed anything."""
    return bool(await slot.run_once())


async def offered_now(r: Regions, job_id: str) -> bool:
    """Whether an offer stands: queued, placed for compute, its unit's file there."""
    row = await job_row(r, job_id)
    return (row['state'], row['placement']) == ('queued', 'compute') and unit_path(job_id).is_file()


async def step_until(
    r: Regions,
    slot: ServerWorker,
    job_id: str,
    check: Callable[[], Any],
    what: str,
    *,
    steps: int = 4,
    no_offer: bool = False,
) -> Any:
    """Steps the run until `check()` (a coroutine function or a plain one) gives something true, at most `steps`
    steps, each a claim of the slot (a run queued for the server made ready now first); with `no_offer`, no step may
    leave an offer. 17.14: a server's turn may be several calls of the handler (recording an ended offer, then its
    unit; writing an answer, then the next unit; a written unit's files gone only after), and a test never counts
    them: it waits for the state, with a bound. What `check` gave."""

    async def checked() -> Any:
        found = check()
        return await found if asyncio.iscoroutine(found) else found

    for _ in range(steps):
        row = await job_row(r, job_id)
        if row['state'] in FINAL:
            break
        if (row['state'], row['placement']) == ('queued', 'server'):
            await ready_now(r, job_id)
        assert await step(slot), ('the slot claimed nothing', await shown(r, job_id))
        found = await checked()
        if found:
            return found
        if no_offer:
            assert not await offered_now(r, job_id), ('an offer, waiting for ' + what, await shown(r, job_id))
    found = await checked()  # the run may have ended meanwhile
    assert found, (f'{what} did not come within {steps} steps', await shown(r, job_id))
    return found


async def offer_made(r: Regions, slot: ServerWorker, job_id: str, unit: Optional[int] = None) -> dict[str, Any]:
    """Steps of the slot until the run is offered (step_until, at most four). The unit's file."""
    await step_until(r, slot, job_id, lambda: offered_now(r, job_id), 'an offer')
    return await assert_offered(r, job_id, unit)


async def holds_some_numbers(r: Regions, sample_ids: Sequence[int]) -> bool:
    """Whether every one of these samples holds the eight numbers."""
    for sample_id in sample_ids:
        if set(await spec.stored(r, sample_id)) != set(METRICS):
            return False
    return True


async def server_unit(r: Regions, slot: ServerWorker, job_id: str) -> None:
    """One step of the slot, which must claim the run and leave no offer (the server's; however many calls its turn
    takes is not counted)."""
    await ready_now(r, job_id)
    assert await step(slot), await shown(r, job_id)
    await assert_not_offered(r, job_id)


async def run_to_end(
    r: Regions,
    slot: ServerWorker,
    job_id: str,
    *,
    worker: Optional[ScriptedWorker] = None,
    on_offer: Optional[Callable[[dict[str, Any]], Any]] = None,
    seconds: float = 240,
) -> str:
    """Steps the run until it ends: a deferred run is made ready now; an offer is claimed by `worker` and handed to
    `on_offer(job)` (which answers it), or, without them, must not occur. Its state then."""
    deadline = time.monotonic() + seconds
    while True:
        row = await job_row(r, job_id)
        if row['state'] in FINAL:
            return row['state']
        assert time.monotonic() < deadline, ('the run did not end in time', await shown(r, job_id))
        if row['state'] == 'queued' and row['placement'] == 'compute':
            assert worker is not None and on_offer is not None, ('an offer no test asked for', row)
            job = await worker.claimed(job_id)
            outcome = on_offer(job)
            if asyncio.iscoroutine(outcome):
                await outcome
            continue
        if row['state'] == 'queued':
            await ready_now(r, job_id)
        if not await step(slot):
            await asyncio.sleep(0.05)


async def started(r: Regions, dataset_id: int, *, recompute: bool = False) -> str:
    """A run asked for through the route, answered at once: its job id."""
    return await spec.asked(r, dataset_id, recompute=recompute)


async def server_slots(r: Regions, placements: tuple[str, ...]) -> None:
    """The `workers` rows of three live slots of the server's runner that take `placements`, and the runner's own
    setting to match (g22's signal, as lane_order_spec_helpers.server_slots writes it)."""
    r.monkeypatch.setenv('JOB_RUNNER_PLACEMENTS', ','.join(placements))
    for slot in range(3):
        await r.database.execute(
            """INSERT INTO workers (id, placement, name, hostname, capabilities)
               VALUES ($1, 'server', $1, 'runner-host', $2)""",
            f'runner-host:g14b:{slot}',
            {'kinds': [KIND], 'placements': list(placements)},
        )


# --- Storage that signs ---

# Storage's answers by code, with AWS's statuses (ExpiredToken: 400, as AWS sends it, 8.4). A scripted answer may
# name another status after '@' (`ExpiredToken@403`).
S3_ERRORS = {
    'NoSuchKey': 404,
    'AccessDenied': 403,
    'InvalidAccessKeyId': 403,
    'SignatureDoesNotMatch': 403,
    'ExpiredToken': 400,
    'SlowDown': 503,
    'InternalError': 500,
}


def code_and_status(answer: str) -> tuple[str, int]:
    """('Code', status) of a scripted answer: `Code`, or `Code@status`."""
    code, _, status = answer.partition('@')
    return code, int(status) if status else S3_ERRORS[code]


def error_xml(code: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<Error><Code>{code}</Code><Message>stand-in answer {code}</Message></Error>'
    ).encode()


class _Body:
    """An object's body as boto3 gives it (read, iter_chunks, iteration, close), counted while it is read."""

    def __init__(self, store: 'SigningStore', key: str, data: bytes):
        self.store, self.key, self.data = store, key, data
        self.position = 0
        self.done = False

    def _end(self) -> None:
        if not self.done:
            self.done = True
            self.store.ended_read()

    def read(self, amt: Optional[int] = None) -> bytes:
        if self.position == 0 and not self.done:
            if self.store.hold is not None:
                # Held until the test lets go, and never past the store's own deadline.
                self.store.hold.wait(max(0.0, self.store.hold_until - time.monotonic()))
            if self.store.slow:
                time.sleep(self.store.slow)
        size = len(self.data) - self.position if amt is None else amt
        self.store.read_sizes.append(size)
        chunk = self.data[self.position : self.position + size]
        self.position += len(chunk)
        if not chunk:
            self._end()
        return chunk

    def iter_chunks(self, chunk_size: int = 1024) -> Any:
        while True:
            chunk = self.read(chunk_size)
            if not chunk:
                return
            yield chunk

    def __iter__(self) -> Any:
        return self.iter_chunks()

    def close(self) -> None:
        self._end()


class _ServerClient:
    """The server's S3 client for a signing store: the real boto3 client (it signs), with `get_object` answered from
    the store's objects."""

    def __init__(self, real: Any, store: 'SigningStore'):
        self._real, self._store = real, store

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    def get_object(self, Bucket: str, Key: str, Range: Optional[str] = None, **_: Any) -> dict[str, Any]:
        store = self._store
        store.server_reads.append(Key)
        with store.lock:
            scripted = store.server_script.get(Key)
            code = scripted.pop(0) if scripted else None
        code = code or store.server_refuses.get(Key) or store.server_refuses.get('*')
        if code is None and Key not in store.objects:
            code = 'NoSuchKey'
        if code is not None:
            name, status = code_and_status(code)
            error = {'Code': name, 'Message': f'stand-in {name}'}
            raise ClientError({'Error': error, 'ResponseMetadata': {'HTTPStatusCode': status}}, 'GetObject')
        data = store.objects[Key]
        answer: dict[str, Any] = {'ContentType': 'image/png'}
        if Range is not None:
            first, last = (int(part) for part in Range.removeprefix('bytes=').split('-'))
            last = min(last, len(data) - 1)
            answer['ContentRange'] = f'bytes {first}-{last}/{len(data)}'
            data = data[first : last + 1]
        answer['ContentLength'] = len(data)
        store.began_read()
        answer['Body'] = _Body(store, Key, data)
        return answer


@dataclass
class SigningStore:
    """A storage configuration with made-up keys (or the environment's own route), and the stand-in the server's own
    reads of it answer from."""

    bucket: str
    objects: dict[str, bytes]
    secret: Optional[str]
    region: str
    key_id: Optional[str]
    config_id: Optional[int] = None
    # Codes the server's own reads answer, by key ('*': every key); `server_script`, a key's next answers first (a
    # code, or None for its bytes), used up in turn.
    server_refuses: dict[str, str] = field(default_factory=dict)
    server_script: dict[str, list[Optional[str]]] = field(default_factory=dict)
    server_reads: list[str] = field(default_factory=list)
    read_sizes: list[int] = field(default_factory=list)
    # Set: every body's first read waits for it, at most until `hold_until` (time.monotonic()) (T34: reads held while
    # the page is asked). `slow`: seconds every body's first read takes.
    hold: Optional[threading.Event] = None
    hold_until: float = 0.0
    slow: float = 0.0
    in_flight: int = 0
    most_in_flight: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def began_read(self) -> None:
        with self.lock:
            self.in_flight += 1
            self.most_in_flight = max(self.most_in_flight, self.in_flight)

    def ended_read(self) -> None:
        with self.lock:
            self.in_flight -= 1

    def hold_reads(self, seconds: float = 60.0) -> threading.Event:
        """From now on every body's first read waits until the returned event is set (or `seconds` have gone)."""
        self.hold = threading.Event()
        self.hold_until = time.monotonic() + seconds
        return self.hold


def _serve_through_stand_in(r: Regions, store: SigningStore, bucket_name: Optional[str]) -> None:
    """The server's S3 clients made for `bucket_name`'s configuration (None: the environment's own route) are the
    real clients with `get_object` answered by the store."""
    original = storage.StorageBackend._new_s3_client

    def made(backend: Any) -> Any:
        client = original(backend)
        if backend.config.s3_bucket == (bucket_name or store.bucket):
            return _ServerClient(client, store)
        return client

    r.monkeypatch.setattr(storage.StorageBackend, '_new_s3_client', made)
    # A configuration's backend (with its client, and whatever it makes from its keys and keeps, a signer included) is
    # kept by id for the process; ids restart in each test's database, so the cache starts empty for this test.
    r.monkeypatch.setattr(storage, '_backend_cache', {})


async def signing_store(
    r: Regions,
    bucket: str,
    objects: dict[str, bytes],
    *,
    storage_type: str = 'minio',
    endpoint: Optional[str] = OBJECTS_ENDPOINT,
    region: str = REGION,
    public: bool = False,
    bucket_name: Optional[str] = None,
    patterns: Sequence[str] = (),
) -> SigningStore:
    """A storage configuration of the database that serves `bucket` (its own bucket_name, or `bucket_name` with
    `patterns` covering `bucket`), its keys made up; the server's own reads of it answer from `objects` by key."""
    store = SigningStore(bucket, dict(objects), None if public else SECRET, region, None if public else KEY_ID)
    store.config_id = await r.database.fetchval(
        """INSERT INTO storage_configs (name, storage_type, bucket_name, region, access_key_id,
               secret_access_key_encrypted, endpoint_url, is_public_bucket, bucket_patterns)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) RETURNING id""",
        f'g14b {bucket}',
        storage_type,
        bucket_name or bucket,
        region,
        store.key_id,
        None if public else encrypt_secret(SECRET),
        endpoint,
        public,
        list(patterns),
    )
    _serve_through_stand_in(r, store, bucket_name or bucket)
    return store


def env_store(r: Regions, bucket: str, objects: dict[str, bytes], *, expires_in: float) -> SigningStore:
    """The environment's own route (storage.ENV_ROUTE: no configuration row covers `bucket`, the env-var backend
    serves its own bucket) with keys that expire `expires_in` seconds after each time they are fetched, as a role's
    temporary keys do: boto3's own credential chain finds them through a credential process named in an AWS config
    file of the test's own. Nothing under the home folder is read, and nothing is asked of any network."""
    secret = SECRET
    script = r.folder / 'g14b_credentials.py'
    script.write_text(
        'import datetime, json\n'
        'expires = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=%r)\n'
        'print(json.dumps({"Version": 1, "AccessKeyId": %r, "SecretAccessKey": %r,\n'
        '    "SessionToken": "g14b-spec-session-token-not-real",\n'
        '    "Expiration": expires.strftime("%%Y-%%m-%%dT%%H:%%M:%%SZ")}))\n' % (expires_in, KEY_ID, secret),
    )
    config = r.folder / 'g14b_aws_config'
    config.write_text(
        f'[default]\nregion = {REGION}\n'
        f'credential_process = {shlex.quote(sys.executable)} {shlex.quote(str(script))}\n',
    )
    empty = r.folder / 'g14b_aws_credentials'
    empty.write_text('')
    for name in (
        'AWS_ACCESS_KEY_ID',
        'AWS_SECRET_ACCESS_KEY',
        'AWS_SESSION_TOKEN',
        'AWS_PROFILE',
        'AWS_DEFAULT_PROFILE',
        'AWS_ROLE_ARN',
        'AWS_WEB_IDENTITY_TOKEN_FILE',
        'AWS_CONTAINER_CREDENTIALS_RELATIVE_URI',
        'AWS_CONTAINER_CREDENTIALS_FULL_URI',
    ):
        r.monkeypatch.delenv(name, raising=False)
    r.monkeypatch.setenv('AWS_CONFIG_FILE', str(config))
    r.monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', str(empty))
    r.monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')
    r.monkeypatch.setenv('FRIDGE_CONFIG', str(empty))
    import boto3

    r.monkeypatch.setattr(boto3, 'DEFAULT_SESSION', None)
    backend = storage.storage
    # The environment's route is one object for the process, and it keeps what it makes from its keys once made: its
    # S3 client, the making under way, and its signer for links (`_signer`, absent before the change). Each is reset
    # for this test, so this test's keys are the ones used, and put back when it ends, so they outlive it in no other.
    r.monkeypatch.setattr(backend, '_s3_client', None)
    r.monkeypatch.setattr(backend, '_making', None)
    r.monkeypatch.setattr(backend, '_signer', None, raising=False)
    for name, value in (
        ('storage_type', 's3'),
        ('s3_bucket', bucket),
        ('s3_region', REGION),
        ('s3_access_key', None),
        ('s3_secret_key', None),
        ('s3_endpoint_url', OBJECTS_ENDPOINT),
        ('is_public_bucket', False),
    ):
        r.monkeypatch.setattr(backend.config, name, value)
    store = SigningStore(bucket, dict(objects), secret, REGION, KEY_ID)
    _serve_through_stand_in(r, store, None)
    return store


# --- Links ---


def _signing_key(secret: str, date: str, region: str, service: str) -> bytes:
    key = ('AWS4' + secret).encode()
    for part in (date, region, service, 'aws4_request'):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    return key


def _host(parts: urllib.parse.SplitResult) -> str:
    default = {'http': 80, 'https': 443}.get(parts.scheme)
    if parts.port is not None and parts.port == default:
        return parts.hostname or ''
    return parts.netloc


def bucket_and_key(url: str, bucket: str) -> tuple[str, str]:
    """(bucket, key) a link addresses, path-style (`host/bucket/key`) or virtual-hosted (`bucket.host/key`)."""
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.unquote(parts.path).lstrip('/')
    if (parts.hostname or '').startswith(f'{bucket}.'):
        return bucket, path
    found, _, key = path.partition('/')
    return found, key


@dataclass(frozen=True)
class Signed:
    key_id: str
    date: str
    region: str
    service: str
    signed_at: datetime
    expires: int
    token: Optional[str]


def sigv4(url: str, secret: str) -> Signed:
    """A presigned address's query parameters, its SigV4 signature checked with `secret` (AWS's query-string
    authentication: the canonical request of a GET signing the host alone, the payload unsigned)."""
    parts = urllib.parse.urlsplit(url)
    pairs = [pair.partition('=') for pair in parts.query.split('&') if pair]
    params = {urllib.parse.unquote(key): urllib.parse.unquote(value) for key, _, value in pairs}
    assert params.get('X-Amz-Algorithm') == 'AWS4-HMAC-SHA256', url
    assert params.get('X-Amz-SignedHeaders') == 'host', url
    key_id, date, region, service, terminal = params['X-Amz-Credential'].split('/')
    assert terminal == 'aws4_request', url
    signed = sorted((key, value) for key, _, value in pairs if key != 'X-Amz-Signature')
    canonical = '\n'.join(
        [
            'GET',
            parts.path or '/',
            '&'.join(f'{key}={value}' for key, value in signed),
            f'host:{_host(parts)}',
            '',
            'host',
            'UNSIGNED-PAYLOAD',
        ],
    )
    scope = f'{date}/{region}/{service}/aws4_request'
    to_sign = '\n'.join(
        ['AWS4-HMAC-SHA256', params['X-Amz-Date'], scope, hashlib.sha256(canonical.encode()).hexdigest()],
    )
    expected = hmac.new(_signing_key(secret, date, region, service), to_sign.encode(), hashlib.sha256).hexdigest()
    assert hmac.compare_digest(expected, params['X-Amz-Signature']), ('the signature does not verify', url)
    signed_at = datetime.strptime(params['X-Amz-Date'], '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc)
    return Signed(
        key_id,
        date,
        region,
        service,
        signed_at,
        int(params['X-Amz-Expires']),
        params.get('X-Amz-Security-Token'),
    )


@dataclass
class LinkStore:
    """What a link reaches: storage answering signed (or, for a public bucket, plain) addresses of `bucket`. Each
    answer is checked first: a signature that does not verify with the made-up secret, or an address past its
    X-Amz-Expires, is answered as S3 does (403) and recorded in `bad`. `script` gives a key's next answers (a code
    of S3_ERRORS, `Code@status`, or None for its bytes), used up in turn; `every`, the answer of every key."""

    bucket: str
    objects: dict[str, bytes]
    secret: Optional[str]
    script: dict[str, list[Optional[str]]] = field(default_factory=dict)
    every: Optional[str] = None
    delay: float = 0.0
    # The length a key's answer states (Content-Length) where it is not its bytes' (rule 5.5: judged before reading).
    lengths: dict[str, int] = field(default_factory=dict)
    fetches: list[tuple[str, float, str]] = field(default_factory=list)
    bad: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def answer(self, url: str) -> tuple[int, bytes, Optional[str]]:
        """(status, body, storage's code) for a GET of `url`."""
        bucket, key = bucket_and_key(url, self.bucket)
        with self.lock:
            self.fetches.append((key, time.monotonic(), url))
            scripted = self.script.get(key)
            code = scripted.pop(0) if scripted else self.every
        if self.secret is not None:
            try:
                signed = sigv4(url, self.secret)
            except AssertionError as error:
                self.bad.append(f'{url}: {error}')
                return 403, error_xml('SignatureDoesNotMatch'), 'SignatureDoesNotMatch'
            if datetime.now(timezone.utc) > signed.signed_at + timedelta(seconds=signed.expires):
                self.bad.append(f'{url}: used past its expiry')
                return 403, error_xml('AccessDenied'), 'AccessDenied'
        if self.delay:
            time.sleep(self.delay)
        if bucket != self.bucket:
            return 403, error_xml('AccessDenied'), 'AccessDenied'
        if code is None and key not in self.objects:
            code = 'NoSuchKey'
        if code is not None:
            name, status = code_and_status(code)
            return status, error_xml(name), name
        return 200, self.objects[key], None

    def count(self, key: str) -> int:
        return sum(1 for fetched, _, _ in self.fetches if fetched == key)


# --- The real SDK worker, in a thread of the test ---


@dataclass
class Call:
    """One HTTP call the SDK worker made, as the transport saw it."""

    method: str
    url: str
    path: str
    status: int
    sent: bytes
    answer: bytes
    began: float
    ended: float
    timeout: Any = None


class Transport:
    """requests.Session.request for the test: the server's address (host `test`) is answered by `app` on the test's
    event loop; a link's host by its LinkStore; an unreachable host times out connecting; anything else is refused
    as a connection error. Nothing reaches a network. Every call is recorded."""

    def __init__(self, app: Any, loop: asyncio.AbstractEventLoop):
        self.app, self.loop = app, loop
        self.stores: dict[str, LinkStore] = {}
        self.unreachable: dict[str, float] = {}  # host -> seconds a connect attempt waits before it times out
        self.attempts: dict[str, int] = {}
        # (began, timed out) by time.monotonic(), and the connect timeout the worker asked for.
        self.unreachable_tries: list[tuple[float, float, Any]] = []
        self.calls: list[Call] = []
        self.stopping = threading.Event()
        self.lock = threading.Lock()
        self.in_flight: dict[str, int] = {}
        self.most_in_flight: dict[str, int] = {}

    def _count(self, kind: str, change: int) -> None:
        with self.lock:
            self.in_flight[kind] = self.in_flight.get(kind, 0) + change
            self.most_in_flight[kind] = max(self.most_in_flight.get(kind, 0), self.in_flight[kind])

    def __call__(self, session: requests.Session, method: str, url: str, **kwargs: Any) -> requests.Response:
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
        assert prepared.url is not None
        parts = urllib.parse.urlsplit(prepared.url)
        host = parts.netloc
        began = time.monotonic()
        body = prepared.body
        sent = body if isinstance(body, bytes) else body.encode() if isinstance(body, str) else b''
        if host == 'test':
            status, headers, content = self._app(prepared, parts)
        else:
            status, headers, content = self._elsewhere(prepared.url, host, kwargs.get('timeout'))
        with self.lock:
            self.calls.append(
                Call(
                    (prepared.method or method).upper(),
                    prepared.url,
                    parts.path,
                    status,
                    sent,
                    content,
                    began,
                    time.monotonic(),
                    kwargs.get('timeout'),
                ),
            )
        response = requests.Response()
        response.status_code = status
        response.headers.update(headers)
        response._content = content
        response._content_consumed = True
        response.raw = io.BytesIO(content)
        response.encoding = 'utf-8'
        response.reason = 'OK' if status < 400 else 'Error'
        response.url = prepared.url
        response.request = prepared
        return response

    def _app(self, prepared: requests.PreparedRequest, parts: urllib.parse.SplitResult) -> tuple[int, dict, bytes]:
        if self.stopping.is_set() and prepared.method == 'POST' and parts.path.endswith('/claim'):
            # The test is over: the worker is told its token is no longer good, and stops (main: SystemExit).
            return 401, {'content-type': 'application/json'}, b'{"detail": "the test is over"}'
        kind = 'media' if '/media/' in parts.path else 'other'
        self._count(kind, 1)
        try:
            body = prepared.body
            content = body if isinstance(body, (bytes, str)) else None
            headers = {
                key: value.decode() if isinstance(value, bytes) else value for key, value in prepared.headers.items()
            }

            async def call() -> httpx.Response:
                transport = httpx.ASGITransport(app=self.app)
                async with httpx.AsyncClient(transport=transport, base_url='http://test') as api:
                    return await api.request(
                        prepared.method or 'GET',
                        prepared.url or '',
                        content=content,
                        headers=headers,
                    )

            answer = asyncio.run_coroutine_threadsafe(call(), self.loop).result(timeout=180)
        finally:
            self._count(kind, -1)
        return answer.status_code, dict(answer.headers), answer.content

    def _elsewhere(self, url: str, host: str, timeout: Any) -> tuple[int, dict, bytes]:
        for suffix, store in self.stores.items():
            if host == suffix or host.endswith('.' + suffix):
                status, body, _ = store.answer(url)
                stated = store.lengths.get(bucket_and_key(url, store.bucket)[1], len(body)) if status == 200 else None
                headers = {'content-length': str(len(body) if stated is None else stated)}
                headers['content-type'] = 'image/png' if status == 200 else 'application/xml'
                return status, headers, body
        if host in self.unreachable or any(host.endswith('.' + name) for name in self.unreachable):
            began = time.monotonic()
            connect = timeout[0] if isinstance(timeout, tuple) else timeout
            waits = self.unreachable.get(host, max(self.unreachable.values()))
            time.sleep(min(waits, float(connect)) if connect else waits)
            with self.lock:
                self.attempts[host] = self.attempts.get(host, 0) + 1
                self.unreachable_tries.append((began, time.monotonic(), connect))
            raise requests.exceptions.ConnectTimeout(f'stand-in: {host} cannot be reached')
        raise requests.exceptions.ConnectionError(f'stand-in: no network in this test ({host})')

    def of(self, ending: str, method: str = 'POST') -> list[Call]:
        """The calls to a path ending so (`/complete`, `/fail`, `/links`), in order."""
        return [call for call in self.calls if call.method == method and call.path.endswith(ending)]

    def printed(self) -> str:
        """Every address and body that went by, as text, for the checks that a link never shows."""
        return '\n'.join(f'{call.url}\n{call.sent.decode(errors="replace")}' for call in self.calls)


@dataclass
class SdkRun:
    transport: Transport
    task: 'asyncio.Task[Optional[str]]'
    worker_id: Optional[str] = None
    job_id: str = ''


def _main_in_thread(argv: list[str]) -> Optional[str]:
    """`python -m fridge.worker` with `argv`, in this thread: its SystemExit's text, or None."""
    from fridge import worker as sdk

    try:
        sdk.main(argv)
    except SystemExit as stopped:
        return str(stopped.code)
    return None


def _signals_from_the_main_thread_only(r: Regions) -> None:
    """The worker's main() sets a SIGTERM handler, which only the main thread may: from the worker's thread in a test
    that call does nothing."""
    original = signal.signal

    def only_in_main(signum: Any, handler: Any) -> Any:
        if threading.current_thread() is threading.main_thread():
            return original(signum, handler)
        return signal.getsignal(signum)

    r.monkeypatch.setattr(signal, 'signal', only_in_main)


def sdk_transport(r: Regions, app: Any = None) -> Transport:
    """From now until the test ends, every requests call of the process goes through a Transport (the app's own
    routes for the server's address `http://test`)."""
    transport = Transport(app or main.app, asyncio.get_running_loop())

    def request(session: requests.Session, method: str, url: str, **kwargs: Any) -> requests.Response:
        return transport(session, method, url, **kwargs)

    r.monkeypatch.setattr(requests.Session, 'request', request)
    return transport


@asynccontextmanager
async def sdk_worker(
    r: Regions,
    *,
    owner: int = ADMIN,
    argv: Sequence[str] = ('--kinds', f'{REFIT},{KIND}'),
    stores: Optional[dict[str, LinkStore]] = None,
    unreachable: Optional[dict[str, float]] = None,
    wait_registered: bool = True,
    app: Any = None,
) -> AsyncIterator[SdkRun]:
    """The real SDK worker (`python -m fridge.worker`'s main, with `argv`) running in a thread for the block, as its
    owner's worker token, against the app; links' hosts answered by `stores` (by host), `unreachable` hosts timing
    out after their seconds. Its leases renewed every 0.2 s, its claims waiting 1 s. With `wait_registered`, the
    block starts once it has registered. On leaving, its next claim is refused (401) and it stops."""
    from fridge import worker as sdk
    from fridge.core.client import Client

    raw = await worker_token(r, owner)
    r.monkeypatch.setenv('FRIDGE_WORKER_DIR', str(r.folder / 'sdk-worker'))
    r.monkeypatch.setattr(workers, 'JOB_HEARTBEAT_SECONDS', 0.2)
    r.monkeypatch.setattr(sdk, 'CLAIM_WAIT_SECONDS', 1)
    r.monkeypatch.setattr(sdk, 'RETRY_SECONDS', 0.2)
    _signals_from_the_main_thread_only(r)
    transport = sdk_transport(r, app)
    transport.stores.update(stores or {})
    transport.unreachable.update(unreachable or {})
    client = Client(base_url='http://test/api', api_token=raw)
    r.monkeypatch.setattr(sdk, 'get_client', lambda: client)
    known = {row['id'] for row in await r.database.fetch('SELECT id FROM workers')}
    task: 'asyncio.Task[Optional[str]]' = asyncio.ensure_future(asyncio.to_thread(_main_in_thread, list(argv)))
    run = SdkRun(transport, task)
    try:
        if wait_registered:

            async def registered() -> Optional[str]:
                if task.done():
                    raise AssertionError(('the SDK worker stopped before it registered', task.result()))
                rows = await r.database.fetch(
                    "SELECT id FROM workers WHERE placement = 'compute' AND user_id = $1",
                    owner,
                )
                fresh = [row['id'] for row in rows if row['id'] not in known]
                return fresh[0] if fresh else None

            run.worker_id = await until(registered, 'the SDK worker to register', seconds=60)
        yield run
    finally:
        transport.stopping.set()
        await asyncio.wait({task}, timeout=90)
        assert task.done(), 'the SDK worker did not stop within 90 s of its claims being refused'


async def run_with_sdk(r: Regions, run: SdkRun, job_id: str, *, seconds: float = 300) -> str:
    """Waits for the run to end while the SDK worker and a live runner work on it (spec.upkeep(runs_too=True)); its
    state."""

    async def over() -> Optional[str]:
        if run.task.done():
            raise AssertionError(('the SDK worker stopped during the run', run.task.result()))
        state = (await job_row(r, job_id))['state']
        return state if state in FINAL else None

    return await until(over, 'the run to end with the SDK worker', seconds=seconds, every=0.2)


def answered_ids(transport: Transport) -> list[int]:
    """Every sample id of the answers the SDK worker uploaded and `complete` accepted, in order."""
    found: list[int] = []
    uploads = [call for call in transport.calls if call.method == 'PUT' and call.path.endswith('/files/answer.json')]
    for done in transport.of('/complete'):
        if done.status != 200:
            continue
        before = [upload for upload in uploads if upload.began <= done.began]
        assert before, 'a complete with no answer uploaded before it'
        answer = json.loads(before[-1].sent)
        found.extend(int(key) for key in answer['samples'])
    return found


# --- Images ---


def png_of(colour: tuple[int, int, int] = (60, 120, 180), size: tuple[int, int] = (8, 8)) -> bytes:
    buffer = io.BytesIO()
    Image.new('RGB', size, colour).save(buffer, format='PNG')
    return buffer.getvalue()


def noise_png(seed: int, size: tuple[int, int] = (24, 16)) -> bytes:
    """A small PNG of deterministic noise (so the eight numbers differ from image to image)."""
    import random

    data = random.Random(seed).randbytes(size[0] * size[1] * 3)
    buffer = io.BytesIO()
    Image.frombytes('RGB', size, data).save(buffer, format='PNG')
    return buffer.getvalue()


def write_images(root: Path, names: Sequence[str]) -> dict[str, str]:
    """Noise PNGs written under `root`, by name: their paths."""
    paths = {}
    for index, name in enumerate(names):
        path = root / name
        path.write_bytes(noise_png(index + 1))
        paths[name] = str(path)
    return paths


def numbers_of(data: bytes) -> dict[str, float]:
    with Image.open(io.BytesIO(data)) as image:
        image.load()
        return dict(fridge.compute_image_metrics(image))


async def stored_text(r: Regions, sample_id: int) -> dict[str, Optional[str]]:
    """The eight keys as the database spells them (bit for bit)."""
    columns = ', '.join(f"(metadata -> '{name}')::text AS {name}" for name in METRICS)
    row = await r.database.fetchrow(f'SELECT {columns} FROM samples WHERE id = $1', sample_id)
    assert row is not None, sample_id
    return {name: row[name] for name in METRICS}


async def holds_numbers(r: Regions, sample_id: int, expected: dict[str, float]) -> None:
    """The sample holds exactly these eight numbers, each stored exactly so."""
    found = await spec.stored(r, sample_id)
    assert set(found) == set(METRICS), (sample_id, found)
    for name in METRICS:
        assert float(found[name]) == expected[name], (sample_id, name, found[name], expected[name])


async def image_farm(
    r: Regions,
    names: Sequence[str],
    *,
    metadata: Optional[dict[str, dict[str, Any]]] = None,
    name: str = 'g14b',
) -> spec.Farm:
    """A dataset of local samples, added in the order of `names`, their files written in a folder of the dataset's
    own under the data root: a `.txt` name holds text (ingest marks it `unknown`), a name starting `lost` has no
    file, any other a small noise PNG (the same bytes for the same place in `names`, whatever the dataset). The
    server's memory budget is the image metrics spec's small one."""
    root, _ = spec.roots(r)
    folder = root / name
    folder.mkdir(exist_ok=True)
    seams.memory_budget(r, spec.SMALL_BUDGET)
    dataset_id = await spec.new_dataset(r, name)
    paths: dict[str, str] = {}
    for index, item in enumerate(names):
        path = folder / item
        if item.endswith('.txt'):
            path.write_text('These are notes, not an image.\n')
        elif not item.startswith('lost'):
            path.write_bytes(noise_png(index + 1))
        paths[item] = str(path)
    extra = metadata or {}
    ids = await spec.add_samples(
        r,
        dataset_id,
        [{'filepath': paths[item], 'metadata': extra.get(item, {})} for item in names],
    )
    return spec.Farm(dataset_id, dict(zip(names, ids)), paths, folder)


async def object_farm(r: Regions, bucket: str, keys: Sequence[str], *, name: str = 'g14b-objects') -> spec.Farm:
    """A dataset of `s3://<bucket>/<key>` samples, in the order of `keys` (by key)."""
    spec.roots(r)
    seams.memory_budget(r, spec.SMALL_BUDGET)
    dataset_id = await spec.new_dataset(r, name)
    paths = {key: f's3://{bucket}/{key}' for key in keys}
    ids = await spec.add_samples(r, dataset_id, [{'filepath': paths[key], 'metadata': {}} for key in keys])
    return spec.Farm(dataset_id, dict(zip(keys, ids)), paths, r.folder)
