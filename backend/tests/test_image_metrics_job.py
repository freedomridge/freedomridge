"""Image metrics computed by a job on the server (backend/image_metrics.py): the builder's own tests, for what the
contract's spec tests cannot hold from outside (contract g14, 9.14) and what the build needs. The API with real
tokens on a database of its own per test (the region tests' world), and the job run by a runner's slot in the test's
process (job_runner.ServerWorker), which records how a job ended. S3 is a stand-in client, behind a real storage
configuration of the database, that records every object it is asked for."""

import asyncio
import io
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from botocore.exceptions import ClientError, EndpointConnectionError
from PIL import Image

from backend import image_metrics, image_metrics_compute, job_queue, media_read
from backend.job_heartbeat import heartbeat_connector
from backend.job_runner import ServerWorker
from backend.storage import StorageRoute
from backend.tests import image_metrics_seams as seams
from backend.tests import test_regions_spec
from backend.tests.test_access_rule_spec import ADMIN

database = test_regions_spec.database
regions_world = test_regions_spec.regions_world
ROOT = Path(__file__).resolve().parents[2]
D = 1401
BUCKET = 'images'
# Retried at once, three tries: a storage failure ends the run within the test.
FAST = job_queue.JobPolicy(max_unit_seconds=60, max_failures=3, retry_seconds=0.01, max_retry_seconds=0.01)


def png(size: tuple[int, int] = (24, 16), colour: tuple[int, int, int] = (90, 140, 200)) -> bytes:
    output = io.BytesIO()
    Image.new('RGB', size, colour).save(output, format='PNG')
    return output.getvalue()


def client_error(code: str, status: int) -> ClientError:
    return ClientError(
        {'Error': {'Code': code, 'Message': code}, 'ResponseMetadata': {'HTTPStatusCode': status}},
        'GetObject',
    )


class StandInS3:
    """An S3 client: each key's bytes, or the error storage answers for it; every object asked for is recorded."""

    def __init__(self, objects: dict[str, Any]):
        self.objects = objects
        self.asked: list[tuple[str, str]] = []

    def get_object(self, Bucket: str, Key: str, **_: Any) -> dict:
        self.asked.append((Bucket, Key))
        found = self.objects[Key]
        if isinstance(found, BaseException):
            raise found
        return {'Body': io.BytesIO(found), 'ContentType': 'image/png'}


async def world(r, objects: dict[str, Any], paths: list[str], s3: Any = None) -> Any:
    """Dataset D with a sample for each path, a storage configuration serving BUCKET to every dataset, and the
    stand-in client for it (a StandInS3 of `objects`, or `s3`)."""
    await r.dataset(D)
    await r.database.execute("INSERT INTO storage_configs (name, bucket_name) VALUES ('images', $1)", BUCKET)
    for path in paths:
        kind = 'unknown' if path.endswith('.tif') else 'image'
        await r.database.execute(
            'INSERT INTO samples (dataset_id, filepath, media_type) VALUES ($1, $2, $3)',
            D,
            path,
            kind,
        )
    s3 = s3 or StandInS3(objects)

    async def get_s3_client():
        return s3

    async def backend(route, source=None):
        return SimpleNamespace(get_s3_client=get_s3_client)

    r.monkeypatch.setattr(media_read, 'backend_for_route', backend)
    return s3


async def start(r, **body: Any) -> str:
    answer = await r.call(ADMIN, 'POST', f'/api/datasets/{D}/image-metrics', json=body, params={'wait': 'false'})
    assert answer.status_code == 202, answer.text
    return answer.json()['job_id']


async def run(r, job_id: str, policy: job_queue.JobPolicy = FAST) -> dict:
    """The run, by a runner's slot, until it ends; its job row then."""
    pool = r.database.pool
    worker = ServerWorker(
        pool,
        {image_metrics.KIND: image_metrics.handler(pool)},
        heartbeat_connect=heartbeat_connector(r.url),
        policies={image_metrics.KIND: policy},
    )
    for _ in range(100_000):
        await worker.run_once()
        job = dict(await r.database.fetchrow('SELECT * FROM jobs WHERE id = $1', job_id))
        if job['state'] not in ('queued', 'running'):
            return job
    raise AssertionError('the run did not end')


async def metrics_of(r) -> dict[str, dict]:
    rows = await r.database.fetch('SELECT filepath, metadata FROM samples WHERE dataset_id = $1', D)
    return {
        row['filepath']: {k: v for k, v in (row['metadata'] or {}).items() if k in image_metrics.EIGHT} for row in rows
    }


# --- Rule 2.3: a sample's failure against storage as a whole (9.14) ---------------------------------------------------


def test_a_missing_object_is_missing_and_one_refusal_among_good_reads_is_refused(regions_world):
    async def scenario(r):
        s3 = await world(
            r,
            {
                'a.png': png(),
                'gone.png': client_error('NoSuchKey', 404),
                'denied.png': client_error('AccessDenied', 403),
            },
            [f's3://{BUCKET}/a.png', f's3://{BUCKET}/gone.png', f's3://{BUCKET}/denied.png'],
        )
        job = await run(r, await start(r))
        assert job['state'] == 'succeeded', job['error']
        result = job['result']
        assert (result['computed'], result['gone']) == (1, 0)
        assert result['could_not_be_read'] == {**dict.fromkeys(image_metrics.CAUSES, 0), 'missing': 1, 'refused': 1}
        named = {entry['filepath']: entry['cause'] for entry in result['named']['could_not_be_read']}
        assert named == {f's3://{BUCKET}/gone.png': 'missing', f's3://{BUCKET}/denied.png': 'refused'}
        stored = await metrics_of(r)
        assert set(stored[f's3://{BUCKET}/a.png']) == set(image_metrics.EIGHT)
        assert stored[f's3://{BUCKET}/gone.png'] == stored[f's3://{BUCKET}/denied.png'] == {}
        assert sorted(s3.asked) == sorted((BUCKET, key) for key in ('a.png', 'gone.png', 'denied.png'))

    regions_world(scenario)


@pytest.mark.parametrize(
    'answers',
    [
        pytest.param(
            {'a.png': client_error('AccessDenied', 403), 'b.png': client_error('AccessDenied', 403)},
            id='all',
        ),
        pytest.param({'a.png': client_error('InternalError', 500), 'b.png': png()}, id='5xx'),
        pytest.param({'a.png': client_error('SlowDown', 503), 'b.png': png()}, id='throttling'),
        pytest.param({'a.png': client_error('InvalidAccessKeyId', 403), 'b.png': png()}, id='credentials'),
        pytest.param({'a.png': client_error('ExpiredToken', 400), 'b.png': png()}, id='expired-token'),
        pytest.param({'a.png': EndpointConnectionError(endpoint_url='https://s3'), 'b.png': png()}, id='connection'),
    ],
)
def test_storage_as_a_whole_is_tried_again_then_fails_the_run_counting_no_sample(regions_world, answers):
    async def scenario(r):
        await world(r, answers, [f's3://{BUCKET}/a.png', f's3://{BUCKET}/b.png'])
        job = await run(r, await start(r))
        assert job['state'] == 'failed'
        assert job['attempt'] == FAST.max_failures  # tried again as the queue retries, up to its limit
        assert job['error']['type'] == 'StorageUnavailable'
        first = answers['a.png']
        said = first.response['Error']['Code'] if isinstance(first, ClientError) else 'no answer'
        assert said in job['error']['message']  # what storage answered
        assert job['checkpoint'] == {} and job['result'] is None  # no sample counted, unreadable or otherwise
        assert all(values == {} for values in (await metrics_of(r)).values())
        assert not await r.database.fetchval(
            'SELECT count(*) FROM dataset_fields WHERE dataset_id = $1 AND field_name = ANY($2::text[])',
            D,
            list(image_metrics.EIGHT),
        )

    regions_world(scenario)


# --- 9.3: every path the media route refuses is not_allowed, and nothing is fetched for it ----------------------------


def test_paths_the_media_route_refuses_are_not_allowed_and_never_fetched(regions_world, tmp_path):
    async def scenario(r):
        root = tmp_path / 'root'
        root.mkdir()
        (root / 'inside.png').write_bytes(png())
        (tmp_path / 'outside.png').write_bytes(png())
        seams.data_root(r, root)
        paths = [
            str(root / 'inside.png'),
            'inside.png',  # relative: under the data root
            str(tmp_path / 'outside.png'),
            str(root / '..' / 'outside.png'),  # climbing out
            's3://elsewhere/a.png',  # a bucket no storage configuration covers
            f's3://{BUCKET}/../a.png',  # a key that climbs out of the cache folder
            'https://example.com/a.png',
        ]
        s3 = await world(r, {'a.png': png()}, paths)
        job = await run(r, await start(r))
        assert job['state'] == 'succeeded', job['error']
        result = job['result']
        assert result['computed'] == 2
        assert result['could_not_be_read'] == {
            **dict.fromkeys(image_metrics.CAUSES, 0),
            'not_allowed': 4,
            'remote_path': 1,
        }
        assert s3.asked == []  # nothing fetched for a bucket or key the media route refuses

    regions_world(scenario)


# --- 2.12: the registration and its description go with the unit's write ----------------------------------------------


def test_a_failure_after_a_units_registration_leaves_no_values_and_no_description(regions_world, tmp_path):
    async def scenario(r):
        seams.data_root(r, tmp_path)
        (tmp_path / 'a.png').write_bytes(png())
        await r.dataset(D)
        await r.database.execute(
            "INSERT INTO samples (dataset_id, filepath, media_type) VALUES ($1, $2, 'image')",
            D,
            str(tmp_path / 'a.png'),
        )
        registered = []
        real = image_metrics._describe

        async def describe_then_fail(connection, dataset_id, inserted):
            await real(connection, dataset_id, inserted)
            registered.append(
                await connection.fetchval(
                    "SELECT count(*) FROM dataset_fields WHERE dataset_id = $1 AND description IS NOT NULL",
                    dataset_id,
                ),
            )
            raise RuntimeError('a fault after the registration')

        r.monkeypatch.setattr(image_metrics, '_describe', describe_then_fail)
        job = await run(r, await start(r))
        assert registered == [8]  # the unit had registered and described the eight in its transaction
        assert job['state'] == 'failed' and 'a fault after the registration' in job['error']['message']
        assert (await metrics_of(r))[str(tmp_path / 'a.png')] == {}
        assert not await r.database.fetchval('SELECT count(*) FROM dataset_fields WHERE dataset_id = $1', D)

    regions_world(scenario)


# --- What the build needs ---------------------------------------------------------------------------------------------


def test_a_run_fills_in_what_is_missing_describes_new_fields_and_counts_what_it_left(regions_world, tmp_path):
    async def scenario(r):
        seams.data_root(r, tmp_path)
        seams.memory_budget(r, 26 * 40 * 40)  # an image of more than 1,600 pixels is too large here
        seams.statistics_wait(r, 0.05)  # no statistics job runs in this test
        (tmp_path / 'small.png').write_bytes(png())
        (tmp_path / 'big.png').write_bytes(png((50, 50)))
        (tmp_path / 'notes.tif').write_bytes(b'not an image')
        (tmp_path / 'broken.png').write_bytes(png()[:40])
        await r.dataset(D)
        await r.database.execute(
            "INSERT INTO samples (dataset_id, filepath, media_type, metadata) VALUES "
            "($1, $2, 'image', '{\"brightness\": 0.5}'), ($1, $3, 'image', '{}'), ($1, $4, 'unknown', '{}'), "
            "($1, $5, 'image', '{}'), ($1, $6, 'video', '{}'), ($1, $7, 'image', '{}')",
            D,
            str(tmp_path / 'small.png'),
            str(tmp_path / 'big.png'),
            str(tmp_path / 'notes.tif'),
            str(tmp_path / 'broken.png'),
            str(tmp_path / 'clip.mp4'),
            str(tmp_path / 'absent.png'),
        )
        job = await run(r, await start(r))
        assert job['state'] == 'succeeded', job['error']
        result = job['result']
        assert result['computed'] == 1 and result['too_large'] == 1 and result['not_an_image'] == 1
        assert result['could_not_be_read'] == {
            **dict.fromkeys(image_metrics.CAUSES, 0),
            'undecodable': 1,
            'missing': 1,
        }
        assert (result['gone'], result['video_or_audio'], result['ranges']) == (0, 1, 'next_pass')
        assert result['named']['too_large'] == [
            {
                'id': result['named']['too_large'][0]['id'],
                'filepath': str(tmp_path / 'big.png'),
                'pixels': 2500,
                'reason': 'memory',
            },
        ]
        assert job['progress_done'] == job['progress_total'] == 5
        small = (await metrics_of(r))[str(tmp_path / 'small.png')]
        assert small['brightness'] == 0.5  # the number that was there stays; the seven missing are written
        assert set(small) == set(image_metrics.EIGHT)
        described = await r.database.fetch(
            'SELECT field_name, description, unit FROM dataset_fields WHERE dataset_id = $1',
            D,
        )
        from fridge.core.dataset import COMPUTED_FIELD_DESCRIPTIONS

        # The seven it wrote, each registered by the run with the SDK's description; brightness, which the sample
        # held, was written by nothing that registers here (SQL), so it has no record.
        assert {row['field_name']: (row['description'], row['unit']) for row in described} == {
            name: COMPUTED_FIELD_DESCRIPTIONS[name] for name in image_metrics.EIGHT if name != 'brightness'
        }

    regions_world(scenario)


# --- 2.5: the job runner reads storage as the backend does ------------------------------------------------------------


def test_the_job_runner_gets_the_backends_storage_settings():
    compose = yaml.safe_load((ROOT / 'docker-compose.prod.yml').read_text())
    backend, runner = compose['services']['backend'], compose['services']['job-runner']
    storage = {
        name: value
        for name, value in backend['environment'].items()
        if name.startswith(('STORAGE_', 'S3_', 'AWS_'))
        and name not in ('STORAGE_ENCRYPTION_KEY', 'S3_LOCAL_CACHE_PATH')
    }
    assert {'STORAGE_TYPE', 'S3_BUCKET', 'S3_REGION'} <= set(storage)
    assert {name: runner['environment'].get(name) for name in storage} == storage
    assert runner['environment']['FRIDGE_DATA_ROOT'] == backend['environment']['FRIDGE_DATA_ROOT']


@pytest.mark.parametrize('compose_file', ['docker-compose.prod.yml', 'docker-compose.try.yml'])
def test_every_service_says_its_cpu_shares_and_the_job_runners_default_is_the_lowest(compose_file):
    """10.14, 10.17: the runner is a quarter of the page's weight on either of docker's conversions only where every
    service says its shares; the runner's are its own setting, whose default is below every other service's. The
    server's file and the one the launcher runs on one machine alike."""
    services = yaml.safe_load((ROOT / compose_file).read_text())['services']
    assert [name for name, service in services.items() if 'cpu_shares' not in service] == []
    setting = str(services['job-runner']['cpu_shares'])
    assert setting == '${JOB_RUNNER_CPU_SHARES:-170}'
    default = int(setting.removeprefix('${JOB_RUNNER_CPU_SHARES:-').removesuffix('}'))
    others = {name: service['cpu_shares'] for name, service in services.items() if name != 'job-runner'}
    assert {'backend', 'frontend', 'db'} <= set(others)
    assert set(others.values()) == {1024}
    assert 2 <= default < min(others.values())


# --- 10.7: a sample that takes its computing process down, or outlasts a unit, does not fail the run ------------------


async def local_world(r, folder: Path, names: list[str]) -> dict[str, int]:
    """Dataset D with a local image for each name under the data root `folder`; sample ids by name."""
    seams.data_root(r, folder)
    seams.statistics_wait(r, 0.05)  # no statistics job runs in these tests
    await r.dataset(D)
    ids = {}
    for index, name in enumerate(names):
        (folder / name).write_bytes(png(colour=(20 + index * 7 % 200, 140, 200)))
        ids[name] = await r.database.fetchval(
            "INSERT INTO samples (dataset_id, filepath, media_type) VALUES ($1, $2, 'image') RETURNING id",
            D,
            str(folder / name),
        )
    return ids


def slot(r, policy: job_queue.JobPolicy) -> ServerWorker:
    pool = r.database.pool
    return ServerWorker(
        pool,
        {image_metrics.KIND: image_metrics.handler(pool)},
        heartbeat_connect=heartbeat_connector(r.url),
        policies={image_metrics.KIND: policy},
    )


def test_on_its_deadline_a_unit_ends_its_computing_processes_and_names_the_suspects(regions_world, tmp_path):
    async def scenario(r):
        ids = await local_world(r, tmp_path, ['a.png', 'slow.png', 'b.png'])
        seams.unit_time_limit(r, 3, 'slow.png')  # its deadline: 2.4 s
        # The fault sleeps; the reading stands in for a computing that used the time.
        r.monkeypatch.setattr(image_metrics_compute, 'processor_seconds', lambda pid: 2.4)
        policy = image_metrics.POLICY
        assert image_metrics.unit_deadline() < policy.max_unit_seconds
        ended: list = []
        real = image_metrics.end_processes

        def recorded():
            executor = image_metrics._executor
            ended.extend((getattr(executor, '_processes', None) or {}).values())
            real()

        r.monkeypatch.setattr(image_metrics, 'end_processes', recorded)
        job_id = await start(r)
        worker = slot(r, job_queue.JobPolicy(max_unit_seconds=3, max_failures=3, retry_seconds=0.01))
        await worker.run_once()  # the first unit: the slow image outlasts its deadline
        job = dict(await r.database.fetchrow('SELECT * FROM jobs WHERE id = $1', job_id))
        assert job['state'] == 'queued' and job['failures'] == 1, job
        assert job['error']['code'] == 'unit_deadline'
        assert ids['slow.png'] in job['error']['suspects']
        assert ended, 'the computing processes were ended'
        for process in ended:
            process.join(10)
            assert not process.is_alive()  # nothing goes on computing the abandoned unit's image
        done = await run(r, job_id, job_queue.JobPolicy(max_unit_seconds=3, max_failures=3, retry_seconds=0.01))
        assert done['state'] == 'succeeded', done['error']
        result = done['result']
        assert (result['computed'], result['too_large']) == (2, 1)
        [entry] = result['named']['too_large']
        assert (entry['id'], entry['reason'], entry['pixels']) == (ids['slow.png'], 'time', 24 * 16)

    regions_world(scenario)


def test_the_suspects_of_a_failed_try_are_computed_first_each_alone(regions_world, tmp_path):
    async def scenario(r):
        names = ['a.png', 'b.png', 'killed.png', 'c.png']
        ids = await local_world(r, tmp_path, names)
        seams.computing_killed(r, 'killed.png', times=1)  # alone, it computes
        calls: list[tuple[str, str]] = []
        alone, pooled = image_metrics._alone, image_metrics._Unit._pooled

        async def recorded_alone(step, source, fault, seconds):
            calls.append(('alone', Path(source).name))
            return await alone(step, source, fault, seconds)

        async def recorded_pooled(self, sample, step, source):
            calls.append(('pool', Path(source).name))
            return await pooled(self, sample, step, source)

        r.monkeypatch.setattr(image_metrics, '_alone', recorded_alone)
        r.monkeypatch.setattr(image_metrics._Unit, '_pooled', recorded_pooled)
        job_id = await start(r)
        worker = slot(r, FAST)
        await worker.run_once()
        failed = dict(await r.database.fetchrow('SELECT * FROM jobs WHERE id = $1', job_id))
        assert failed['error']['code'] == 'computing_lost' and failed['failures'] == 1
        suspects = failed['error']['suspects']
        assert ids['killed.png'] in suspects
        before = len(calls)
        done = await run(r, job_id)
        assert done['state'] == 'succeeded', done['error']
        after = calls[before:]
        # Every suspect alone (its header, then its computing, each in a process of its own), before anything else.
        alone_first = [name for kind, name in after[: 2 * len(suspects)] if kind == 'alone']
        by_id = {ids[name]: name for name in names}
        assert alone_first == [by_id[i] for i in sorted(suspects) for _ in ('header', 'compute')]
        assert done['result']['computed'] == len(names)  # each counted once
        stored = await metrics_of(r)
        assert all(set(stored[str(tmp_path / name)]) == set(image_metrics.EIGHT) for name in names)

    regions_world(scenario)


def test_samples_that_fail_alone_are_counted_and_two_failed_tries_in_a_row_never_come(regions_world, tmp_path):
    """Eight images whose computing crashes its process and one whose computing raises MemoryError, among four good
    ones, under a policy that fails the run at its second failed try in a row: each lost process costs one failed try,
    and the unit of suspects after it publishes, which resets the count, so however many such images a dataset holds
    the count never reaches two (and the app's limit is six)."""

    async def scenario(r):
        bad = [f'crash-{index}.png' for index in range(8)]
        names = ['good-0.png', *bad, 'memory.png', 'good-1.png', 'good-2.png', 'good-3.png']
        ids = await local_world(r, tmp_path, names)
        for name in bad:
            seams.computing_crashes(r, name)
        seams.computing_raises_memory_error(r, 'memory.png')
        job_id = await start(r)
        done = await run(r, job_id, job_queue.JobPolicy(max_unit_seconds=60, max_failures=2, retry_seconds=0.01))
        assert done['state'] == 'succeeded', done['error']
        result = done['result']
        assert result['computed'] == 4
        assert result['could_not_be_read']['undecodable'] == len(bad)
        assert result['too_large'] == 1
        assert result['named']['too_large'] == [
            {'id': ids['memory.png'], 'filepath': str(tmp_path / 'memory.png'), 'pixels': 24 * 16, 'reason': 'memory'},
        ]
        assert {entry['id'] for entry in result['named']['could_not_be_read']} == {ids[name] for name in bad}
        assert done['progress_done'] == done['progress_total'] == len(names)

    regions_world(scenario)


# --- 10.5: the order of 1.3's refusals --------------------------------------------------------------------------------


def test_an_unfinished_field_job_is_answered_before_the_fields_types(regions_world):
    async def scenario(r):
        await r.dataset(D)
        # A clone onto brightness, asked for as a job: its target's record is there at once, with the source's type.
        await r.database.execute(
            "INSERT INTO dataset_fields (dataset_id, field_name, field_type, origin) VALUES ($1, 'brightness', "
            "'string', 'metadata')",
            D,
        )
        job = await job_queue.enqueue_job(
            r.database.pool,
            'bulk_mutation',
            dataset_id=D,
            args={'operation': 'clone', 'field_name': 'label', 'new_name': 'brightness'},
        )
        answer = await r.call(ADMIN, 'POST', f'/api/datasets/{D}/image-metrics', json={}, params={'wait': 'false'})
        assert answer.status_code == 409, answer.text
        assert (answer.json()['code'], answer.json()['job_id']) == ('field_job_unfinished', str(job['id']))
        await r.database.execute("UPDATE jobs SET state = 'succeeded', finished_at = now() WHERE id = $1", job['id'])
        answer = await r.call(ADMIN, 'POST', f'/api/datasets/{D}/image-metrics', json={}, params={'wait': 'false'})
        assert (answer.status_code, answer.json()['code']) == (422, 'value_does_not_fit')

    regions_world(scenario)


# --- 10.2, 10.10: an object's bytes are taken before they are read; a read that outlasts a unit -----------------------


async def object_world(r, folder: Path, local: list[str], stored: list[str]) -> dict[str, int]:
    """Dataset D with a local image for each name of `local` under the data root and an `s3://shelf/<name>` sample
    for each of `stored`; sample ids by name, in that order."""
    seams.data_root(r, folder)
    seams.statistics_wait(r, 0.05)
    await r.dataset(D)
    ids = {}
    for name in [*local, *stored]:
        path = str(folder / name) if name in local else f's3://shelf/{name}'
        if name in local:
            (folder / name).write_bytes(png())
        ids[name] = await r.database.fetchval(
            "INSERT INTO samples (dataset_id, filepath, media_type) VALUES ($1, $2, 'image') RETURNING id",
            D,
            path,
        )
    return ids


def test_a_lost_process_then_the_deadline_during_a_read_keeps_every_suspect(regions_world, tmp_path):
    async def scenario(r):
        ids = await object_world(r, tmp_path, ['killed.png'], ['slow.png', 'fine.png'])
        store = seams.object_store(r, 'shelf', {'slow.png': png(), 'fine.png': png()}, slow={'slow.png': 60})
        seams.computing_killed(r, 'killed.png')
        seams.unit_limit(r, 3)  # its deadline: 2.4 s
        policy = job_queue.JobPolicy(max_unit_seconds=3, max_failures=3, retry_seconds=0.01)
        job_id = await start(r)
        await slot(r, policy).run_once()  # the first unit: a process lost, then the deadline with the read going on
        failed = dict(await r.database.fetchrow('SELECT * FROM jobs WHERE id = $1', job_id))
        assert failed['error']['code'] == 'unit_deadline'
        assert {ids['killed.png'], ids['slow.png']} <= set(failed['error']['suspects'])  # lost ∪ reading
        done = await run(r, job_id, policy)
        assert done['state'] == 'succeeded', done['error']
        result = done['result']
        assert result['named']['too_large'] == [
            {
                'id': ids['killed.png'],
                'filepath': str(tmp_path / 'killed.png'),
                'pixels': 24 * 16,
                'reason': 'memory',
            },
        ]
        # Its read past the deadline: judged when it was the first suspect of its unit, the other suspects kept.
        assert result['named']['short_of_time'] == [
            {'id': ids['slow.png'], 'filepath': 's3://shelf/slow.png', 'bytes': len(png())},
        ]
        assert (result['computed'], result['too_large'], result['short_of_time']) == (1, 1, 1)
        assert ('fine.png', None) in store.reads

    regions_world(scenario)


def test_bytes_given_back_and_read_again_leave_the_budget_at_zero(regions_world, tmp_path):
    async def scenario(r):
        big = png((60, 60))
        huge = b'\x89PNG' + bytes(100_000)  # never read, so never decoded
        ids = await object_world(r, tmp_path, [], ['one.png', 'two.png', 'huge.png'])
        store = seams.object_store(r, 'shelf', {'one.png': big, 'two.png': big, 'huge.png': huge})
        # The two objects' bytes fit together, and one whole need fits only alone; huge.png's bytes alone do not fit.
        whole = 60 * 60 * image_metrics.BYTES_PER_PIXEL + 2 * len(big)
        seams.memory_budget(r, whole + 2 * len(big) + 1)
        assert 2 * len(huge) > whole + 2 * len(big) + 1
        units: list = []
        made = image_metrics._Unit.__init__

        def recorded(self, pool, dataset_id, free=None):
            made(self, pool, dataset_id, free)
            units.append(self)

        r.monkeypatch.setattr(image_metrics._Unit, '__init__', recorded)
        done = await run(r, await start(r))
        assert done['state'] == 'succeeded', done['error']
        assert done['result']['computed'] == 2
        assert done['result']['named']['too_large'] == [
            {
                'id': ids['huge.png'],
                'filepath': 's3://shelf/huge.png',
                'bytes': len(huge),
                'reason': 'memory',
            },
        ]
        assert all(unit.budget.used == 0 for unit in units)  # every byte taken was given back
        assert 'huge.png' not in {key for key, _ in store.reads}  # too large to read: not read at all
        assert {'one.png', 'two.png'} <= {key for key, _ in store.reads}  # (one of them again, if it gave way)
        assert store.most_held <= 2

    regions_world(scenario)


# --- 10.1: the most and free now; a sample short of memory waits, its clock in the checkpoint -------------------------

GB = 1024**3


def test_the_most_and_free_now_with_and_without_a_container_limit(monkeypatch, tmp_path):
    from backend import map_refit

    monkeypatch.setattr(map_refit, 'host_memory', lambda: (64 * GB, 40 * GB))
    kept = int(map_refit.KEEP_FREE_FRACTION * 64 * GB)  # the fifth kept free
    for folder in (None, str(tmp_path)):  # outside cgroup v2, then a cgroup without a limit
        (tmp_path / 'memory.max').write_text('max\n')
        monkeypatch.setattr(map_refit, '_cgroup_folder', lambda pid, folder=folder: folder)
        assert (image_metrics.memory_most(), image_metrics.memory_free()) == (64 * GB - kept, 40 * GB - kept)
        # Without a limit the most is the machine's less the fifth: a sample of 30 GB waits for memory.
        unit = image_metrics._Unit(None, D)
        assert unit._memory(30 * GB, {'pixels': 1}) == {
            'kind': 'wait',
            'needed': 30 * GB,
            'free': 40 * GB - kept,
            'pixels': 1,
        }
    # A container limit of 8 GB, 3 GB used of which 1 GB is page cache: the most is the limit, free now what it leaves.
    (tmp_path / 'memory.max').write_text(f'{8 * GB}\n')
    (tmp_path / 'memory.current').write_text(f'{3 * GB}\n')
    (tmp_path / 'memory.stat').write_text(f'anon {2 * GB}\nactive_file {GB // 2}\ninactive_file {GB // 2}\n')
    assert (image_metrics.memory_most(), image_metrics.memory_free()) == (8 * GB, 6 * GB)
    unit = image_metrics._Unit(None, D)
    assert unit._memory(30 * GB, {'pixels': 1}) == {'kind': 'too_large', 'pixels': 1, 'reason': 'memory'}  # at once
    assert unit._memory(7 * GB, {'bytes': 2}) == {'kind': 'wait', 'needed': 7 * GB, 'free': 6 * GB, 'bytes': 2}
    assert unit._memory(6 * GB, {'pixels': 1}) is None
    # A busy server: free now is zero and below, and the most stays.
    monkeypatch.setattr(map_refit, 'host_memory', lambda: (64 * GB, 10 * GB))
    assert image_metrics.memory_free() < 0 and image_metrics.memory_most() == 8 * GB
    unit = image_metrics._Unit(None, D)
    assert unit._memory(GB, {'pixels': 1}) == {'kind': 'wait', 'needed': GB, 'free': 0, 'pixels': 1}


BIG_NEED = 60 * 60 * image_metrics.BYTES_PER_PIXEL  # a 60x60 image's need; a 24x16 one needs 9,984 bytes
FREE = 50_000


async def job_row(r, job_id: str) -> dict:
    return dict(await r.database.fetchrow('SELECT * FROM jobs WHERE id = $1', job_id))


async def wait_began(r, job_id: str, seconds: float) -> None:
    """The waiting sample's clock, in the checkpoint, moved back to `seconds` ago."""
    await r.database.execute(
        "UPDATE jobs SET checkpoint = jsonb_set(checkpoint, '{waiting,since}', to_jsonb($2::float8)) WHERE id = $1",
        job_id,
        time.time() - seconds,
    )


def test_a_sample_short_of_memory_waits_with_its_clock_in_the_checkpoint_then_is_counted(regions_world, tmp_path):
    async def scenario(r):
        ids = await local_world(r, tmp_path, ['a.png', 'big.png', 'c.png'])
        (tmp_path / 'big.png').write_bytes(png((60, 60)))
        seams.memory_budget(r, 10**9)
        seams.memory_free(r, FREE)  # a and c fit, together too; big needs more than is free, less than the most
        seams.memory_wait(r, 30)
        job_id = await start(r)
        before = time.time()
        await slot(r, FAST).run_once()  # the first unit ends just before big; the run gives its slot up
        job = await job_row(r, job_id)
        assert job['state'] == 'queued' and job['failures'] == 0
        waiting = job['checkpoint']['waiting']
        assert {key: waiting[key] for key in ('id', 'needed', 'free', 'pixels', 'fit')} == {
            'id': ids['big.png'],
            'needed': BIG_NEED,
            'free': FREE,
            'pixels': 3600,
            'fit': False,
        }
        assert before <= waiting['since'] <= time.time()
        assert job['checkpoint']['cursor'] == ids['big.png'] - 1
        assert job['progress_done'] == 1  # a only: big and c, read beside it, are not counted while it waits
        assert job['message'] == (
            f'Image metrics: 1 of 3 samples examined; waiting for memory for sample {ids["big.png"]}: it needs 1 MiB; '
            '0 MiB were free when it began to wait'
        )
        stored = await metrics_of(r)
        assert set(stored[str(tmp_path / 'a.png')]) == set(image_metrics.EIGHT)
        assert stored[str(tmp_path / 'big.png')] == stored[str(tmp_path / 'c.png')] == {}
        # The clock is the checkpoint's: moved back past the wait there, the next look, by a new runner's slot, finds
        # it run out, counts big short of memory, and the run goes on; its message no longer says it waits.
        await wait_began(r, job_id, 31)
        await asyncio.sleep(0.05)  # past the deferral's 0.01 s
        assert await slot(r, FAST).run_once()  # it claimed the run
        assert 'waiting for memory' not in (await job_row(r, job_id))['message']
        done = await run(r, job_id)
        assert done['state'] == 'succeeded', done['error']
        assert 'waiting for memory' not in done['message']
        result = done['result']
        assert (result['computed'], result['short_of_memory'], result['too_large']) == (2, 1, 0)
        assert result['named']['short_of_memory'] == [
            {
                'id': ids['big.png'],
                'filepath': str(tmp_path / 'big.png'),
                'needed': BIG_NEED,
                'free': FREE,
                'pixels': 3600,
            },
        ]
        assert 'waiting' not in done['checkpoint']
        stored = await metrics_of(r)
        assert stored[str(tmp_path / 'big.png')] == {}
        assert set(stored[str(tmp_path / 'c.png')]) == set(image_metrics.EIGHT)  # counted once, by the next unit

    regions_world(scenario)


async def a_fit(r, worker_id: str, *, live: bool = True) -> None:
    """A map fit's job row, running under `worker_id`, its lease live or run out."""
    await r.database.execute(
        """INSERT INTO jobs (id, kind, state, lease_token, lease_expires_at, worker_id, started_at)
           VALUES (gen_random_uuid(), 'map_refit', 'running', gen_random_uuid(),
                   clock_timestamp() + CASE WHEN $2 THEN interval '1 hour' ELSE interval '-1 minute' END, $1,
                   clock_timestamp())""",
        worker_id,
        live,
    )


def test_a_map_fit_running_here_restarts_the_wait_and_a_remote_or_dead_one_does_not(regions_world, tmp_path):
    async def scenario(r):
        ids = await local_world(r, tmp_path, ['big.png', 'c.png'])
        (tmp_path / 'big.png').write_bytes(png((60, 60)))
        seams.memory_budget(r, 10**9)
        seams.memory_free(r, FREE)
        seams.memory_wait(r, 30)
        job_id = await start(r)

        async def look() -> dict:
            await asyncio.sleep(0.05)  # past the deferral's 0.01 s, or 0.02 after two in a row
            assert await slot(r, FAST).run_once()  # it claimed the run
            job = await job_row(r, job_id)
            assert job['state'] == 'queued' and job['result'] is None, job  # still waiting, nothing counted
            return job['checkpoint']['waiting']

        await look()  # the wait begins
        await wait_began(r, job_id, 25)
        # A fit under a runner here, whose host is named compute-01: the clock is held, and saved so.
        await a_fit(r, f'compute-01:{uuid.uuid4()}')
        waiting = await look()
        assert waiting['fit'] is True and time.time() - waiting['since'] >= 25
        await wait_began(r, job_id, 31)  # past the wait, but a fit runs: it does not run out
        assert (await look())['fit'] is True
        # The fit ends: the next look starts the whole wait again (not the five seconds a pause would leave). What was
        # free when the wait began stays what the checkpoint and the message say (10.17 B), though more is free now.
        await r.database.execute("DELETE FROM jobs WHERE kind = 'map_refit'")
        seams.memory_free(r, FREE + 10_000)  # still less than big needs
        ended = time.time()
        waiting = await look()
        assert waiting['fit'] is False and waiting['since'] >= ended
        assert waiting['free'] == FREE
        assert (await job_row(r, job_id))['message'].endswith('0 MiB were free when it began to wait')
        # A remote worker's fit (its id is `compute-` and a UUID) and a dead runner's (its lease run out) hold nothing.
        await a_fit(r, f'compute-{uuid.uuid4()}')
        await a_fit(r, f'host:{uuid.uuid4()}', live=False)
        await wait_began(r, job_id, 31)
        done = await run(r, job_id)
        assert done['state'] == 'succeeded', done['error']
        assert (done['result']['short_of_memory'], done['result']['computed']) == (1, 1)
        assert [entry['id'] for entry in done['result']['named']['short_of_memory']] == [ids['big.png']]

    regions_world(scenario)


def test_each_sample_short_of_memory_waits_its_own_wait_by_its_pixels_or_its_bytes(regions_world, tmp_path):
    async def scenario(r):
        huge = b'\x89PNG' + bytes(100_000)  # never read: its bytes alone need more than is free
        ids = await object_world(r, tmp_path, ['big.png', 'a.png'], ['blob.png', 'fine.png'])
        (tmp_path / 'big.png').write_bytes(png((60, 60)))
        store = seams.object_store(r, 'shelf', {'blob.png': huge, 'fine.png': png()})
        seams.memory_budget(r, 10**9)
        seams.memory_free(r, FREE)
        seams.memory_wait(r, 0.3)
        began = time.monotonic()
        done = await run(r, await start(r))
        assert done['state'] == 'succeeded', done['error']
        assert time.monotonic() - began >= 0.6  # no shortcut from one to the next
        result = done['result']
        assert (result['computed'], result['short_of_memory']) == (2, 2)
        assert result['named']['short_of_memory'] == [
            {
                'id': ids['big.png'],
                'filepath': str(tmp_path / 'big.png'),
                'needed': BIG_NEED,
                'free': FREE,
                'pixels': 3600,
            },
            {
                'id': ids['blob.png'],
                'filepath': 's3://shelf/blob.png',
                'needed': 2 * len(huge),
                'free': FREE,
                'bytes': len(huge),
            },
        ]
        assert 'blob.png' not in {key for key, _ in store.reads}
        assert done['progress_done'] == done['progress_total'] == 4

    regions_world(scenario)


# --- 10.13: an open given up has its body closed; a length storage never gave -----------------------------------------


class HeldBody:
    def __init__(self, data: bytes):
        self.data, self.closed, self.read_whole = data, False, False

    def read(self, amt: Any = None) -> bytes:
        self.read_whole = True
        return self.data

    def close(self) -> None:
        self.closed = True


class HeldOpen:
    """An S3 client whose answers come only once `go` is set, with the object's length or without one; every body it
    gave is kept."""

    def __init__(self, data: bytes, length: bool = True):
        self.data, self.length = data, length
        self.go = threading.Event()
        self.bodies: list[HeldBody] = []

    def get_object(self, Bucket: str, Key: str, **_: Any) -> dict:
        self.go.wait(60)
        body = HeldBody(self.data)
        self.bodies.append(body)
        return {'Body': body, 'ContentLength': len(self.data)} if self.length else {'Body': body}


async def all_closed(client: HeldOpen, count: int) -> bool:
    """Whether `count` bodies came and were all closed, within some seconds (they end in their threads)."""
    for _ in range(200):
        if len(client.bodies) == count and all(body.closed for body in client.bodies):
            return True
        await asyncio.sleep(0.05)
    return False


def test_an_open_given_up_has_its_body_closed_when_the_call_ends(monkeypatch):
    monkeypatch.setattr(image_metrics, 'memory_most', lambda: GB)
    monkeypatch.setattr(image_metrics, 'memory_free', lambda: GB)
    target = media_read.S3Object(BUCKET, 'held.png', StorageRoute(None, None))

    async def scenario():
        unit = image_metrics._Unit(None, D)
        client = HeldOpen(png())
        try:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(unit._open(1, client, target, first=True), 0.2)
            assert client.bodies == [] and unit.reading == set()
        finally:
            client.go.set()
        assert await all_closed(client, 1)
        assert not client.bodies[0].read_whole
        # One that ended just before it was given up, and one given up before it began.
        ended = image_metrics._Opening()
        length, body = ended.open(client, BUCKET, 'held.png')
        assert (length, body.closed) == (len(png()), False)
        ended.give_up()
        assert body.closed
        early = image_metrics._Opening()
        early.give_up()
        assert early.open(client, BUCKET, 'held.png') == (len(png()), None) and client.bodies[-1].closed

    asyncio.run(scenario())


def test_an_answer_without_a_length_is_read_then_judged(monkeypatch):
    data = png((60, 60))
    sample = {'id': 1, 'filepath': f's3://{BUCKET}/x.png', 'media_type': 'image'}
    target = media_read.S3Object(BUCKET, 'x.png', StorageRoute(None, None))

    async def outcome(budget: int, length: bool) -> tuple[dict, HeldBody]:
        monkeypatch.setattr(image_metrics, 'memory_most', lambda: budget)
        monkeypatch.setattr(image_metrics, 'memory_free', lambda: budget)
        client = HeldOpen(data, length)
        client.go.set()
        unit = image_metrics._Unit(None, D)
        got = await unit._pooled_object(sample, client, target)  # type: ignore[arg-type]
        assert unit.budget.used == 0
        return got, client.bodies[0]

    async def scenario():
        small = 2 * len(data) - 1  # less than its bytes alone
        got, body = await outcome(small, True)  # its length comes first: not read
        assert got == {'kind': 'too_large', 'bytes': len(data), 'reason': 'memory'}
        assert not body.read_whole and body.closed
        got, body = await outcome(small, False)  # no length (not 0): read, then judged by its pixels and bytes
        assert got == {'kind': 'too_large', 'pixels': 3600, 'reason': 'memory'}
        assert body.read_whole and body.closed
        got, body = await outcome(BIG_NEED + 2 * len(data), False)  # room for it: computed
        assert got['kind'] == 'computed' and body.closed

    try:
        asyncio.run(scenario())
    finally:
        image_metrics.end_processes()


def test_a_suspect_whose_answer_never_came_is_short_of_time_with_no_length(regions_world):
    async def scenario(r):
        client = HeldOpen(png())  # no answer comes within the test's units
        ids = {}
        await world(r, {}, [f's3://{BUCKET}/held.png'], s3=client)
        ids['held'] = await r.database.fetchval('SELECT id FROM samples WHERE dataset_id = $1', D)
        seams.unit_limit(r, 3)  # its deadline: 2.4 s
        policy = job_queue.JobPolicy(max_unit_seconds=3, max_failures=3, retry_seconds=0.01)
        try:
            done = await run(r, await start(r), policy)
        finally:
            client.go.set()
        assert done['state'] == 'succeeded', done['error']
        assert done['result']['named']['short_of_time'] == [
            {'id': ids['held'], 'filepath': f's3://{BUCKET}/held.png', 'bytes': None},
        ]
        assert done['result']['too_large'] == 0
        # The opens the deadlines gave up (the ordinary unit's and the suspect's) close their bodies when they end.
        assert await all_closed(client, 2)

    regions_world(scenario)


# --- 10.16, 10.17: the waiting message's words; a sample over the size guard is not waited for; one cgroup limit ------


def test_only_the_waiting_message_says_waiting_for_memory_with_what_was_free_when_it_began():
    checkpoint = {'examined': 4, 'waiting': {'id': 1234, 'needed': 2 * 2**20 + 1, 'free': 2**20 + 5}}
    assert image_metrics._waiting_message(checkpoint, 9) == (
        'Image metrics: 4 of 9 samples examined; waiting for memory for sample 1234: it needs 3 MiB; '
        '1 MiB were free when it began to wait'
    )
    assert 'waiting for memory' not in image_metrics._progress_message(4, 9)


def test_a_sample_over_the_size_guard_is_not_waited_for_and_one_over_the_most_is_too_large(regions_world, tmp_path):
    async def scenario(r):
        from PIL import Image

        ids = await local_world(r, tmp_path, ['guarded.png', 'huge.png', 'fine.png'])
        (tmp_path / 'guarded.png').write_bytes(png((60, 60)))  # needs 93,600 bytes: between the two numbers
        (tmp_path / 'huge.png').write_bytes(png((100, 100)))  # needs 260,000: over the most
        r.monkeypatch.setattr(Image, 'MAX_IMAGE_PIXELS', 1000)  # the guard: 2,000 pixels; fine.png has 384
        r.monkeypatch.setattr(image_metrics, 'memory_most', lambda: 200_000)
        seams.memory_free(r, FREE)
        seams.memory_wait(r, 60)
        began = time.monotonic()
        done = await run(r, await start(r))
        assert done['state'] == 'succeeded', done['error']
        assert time.monotonic() - began < 30  # nothing waited
        result = done['result']
        assert (result['computed'], result['short_of_memory'], result['too_large']) == (1, 0, 1)
        assert result['could_not_be_read']['size_guard'] == 1
        assert result['named']['could_not_be_read'] == [
            {'id': ids['guarded.png'], 'filepath': str(tmp_path / 'guarded.png'), 'cause': 'size_guard'},
        ]
        assert result['named']['too_large'] == [
            {'id': ids['huge.png'], 'filepath': str(tmp_path / 'huge.png'), 'pixels': 10_000, 'reason': 'memory'},
        ]

    regions_world(scenario)


def test_one_cgroup_limit_is_read_by_the_fits_headroom_and_the_runs_most(monkeypatch, tmp_path):
    from backend import map_refit

    monkeypatch.setattr(map_refit, '_cgroup_folder', lambda pid: str(tmp_path))
    for written, limit in (('max\n', None), ('not a number\n', None), (f'{8 * GB}\n', 8 * GB)):
        (tmp_path / 'memory.max').write_text(written)
        assert map_refit.cgroup_limit() == limit
    monkeypatch.setattr(map_refit, '_cgroup_folder', lambda pid: None)  # outside cgroup v2
    assert map_refit.cgroup_limit() is None
    # Both read the one function.
    monkeypatch.setattr(map_refit, '_cgroup_folder', lambda pid: str(tmp_path))
    (tmp_path / 'memory.current').write_text(f'{GB}\n')
    (tmp_path / 'memory.stat').write_text('active_file 0\ninactive_file 0\n')
    monkeypatch.setattr(map_refit, 'host_memory', lambda: (64 * GB, 40 * GB))
    monkeypatch.setattr(map_refit, 'cgroup_limit', lambda: 2 * GB)
    assert map_refit.cgroup_headroom() == GB
    assert image_metrics.memory_most() == 2 * GB
    monkeypatch.setattr(map_refit, 'cgroup_limit', lambda: None)
    assert map_refit.cgroup_headroom() is None
    assert image_metrics.memory_most() == 64 * GB - int(map_refit.KEEP_FREE_FRACTION * 64 * GB)
