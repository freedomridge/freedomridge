"""An image is too large for time only when its own computing used the time; one that ran out of time without using it
is short of time (docs/architecture/JOBS.md, "Too large for time, or short of time"). The builder's own tests, on the
server's runner and in the SDK's compute worker.

Nothing here depends on the machine's load. A starved step is a real one that is asleep or stopped, judged by the real
reading: it uses nothing, whatever else runs. Of a step that is to have used its time the reading is stood in
(`processor_seconds`, on the module of the side tested: the backend's for the runner, the SDK's for the worker), as a
real spin may get less than three quarters of a busy processor. And only the picture that is to run out of time has a
short limit; any other step has a minute (`only_the_long_one_runs_out`, on the server `only_faults_run_out`), which is a
ceiling and not a wait.

Every test has a ceiling (`within`), and the computing processes it started are ended whatever became of it
(`nothing_left`: SIGKILL, which ends a stopped one too)."""

import asyncio
import copy
import functools
import multiprocessing
import os
import re
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any, Callable

import pytest
from fridge import image_metrics_compute as sdk_compute
from fridge import image_metrics_worker
from fridge import worker as sdk_worker

from backend import compute_launcher, image_metrics, job_queue
from backend import image_metrics_compute as server_compute
from backend.job_heartbeat import heartbeat_connector
from backend.job_runner import ServerWorker
from backend.tests import image_metrics_seams as seams
from backend.tests import image_metrics_short_of_time_steps_build as steps
from backend.tests import test_image_metrics_job as job_built
from backend.tests import test_image_metrics_worker_build as built
from backend.tests import test_image_metrics_worker_sdk_build as sdk_built
from backend.tests import test_regions_spec

database = test_regions_spec.database
regions_world = test_regions_spec.regions_world
sdk = sdk_built.sdk

CEILING = 240.0  # of one test, only to fail clearly
PATIENT = 60.0  # a step that is not to run out of time
# The server's limit here. Three quarters of it, 3 s, are far more than the 0.6 s of processor time in which a
# computing process of the server's starts.
SERVER_LIMIT = 4.0
WORKER_LIMIT = 2.0  # an image's on the worker, whose processes start in some hundredths of a second
PIXELS = steps.LONG[0] * steps.LONG[1]
# The server's slot: no try of a unit is the last one, and the unit's limit is far away.
POLICY = job_queue.JobPolicy(max_unit_seconds=300, max_failures=1000, retry_seconds=0.01, max_retry_seconds=0.01)


@pytest.fixture(autouse=True)
def nothing_left():
    yield
    image_metrics_worker.end_processes()
    image_metrics.end_processes()
    children = multiprocessing.active_children()
    for child in children:
        child.kill()
    for child in children:
        child.join(10)


@pytest.fixture
def within(regions_world) -> Callable:
    """`regions_world`, its scenario ended after CEILING."""

    def run(scenario) -> None:
        async def bounded(r) -> None:
            async with asyncio.timeout(CEILING):
                await scenario(r)

        regions_world(bounded)

    return run


def reading(monkeypatch, compute: Any, used: Any, able: bool = True) -> None:
    """What stands in for the reading on the module `compute`: the seconds `used` (or a function of the process's id),
    on a platform that gives a reading or, not `able`, on one that does not."""
    monkeypatch.setattr(compute, 'processor_seconds', used if callable(used) else lambda pid: used)
    monkeypatch.setattr(compute, 'can_read_processor_seconds', lambda: able)


def no_reading_is_taken(monkeypatch, compute: Any) -> None:
    def refuse(*_: Any) -> None:
        raise AssertionError('the processor time was read of an image that did not reach its limit')

    monkeypatch.setattr(compute, 'processor_seconds', refuse)
    monkeypatch.setattr(compute, 'can_read_processor_seconds', refuse)


def ends_at(compute: Any, gate) -> Callable:
    """`processor_seconds` at the very moment the process ends by itself: it lets the step waiting at `gate` go on
    (steps.alone_ends_at_the_gate), waits until its process is gone, and reads."""
    real = compute.processor_seconds

    def read(pid: int) -> Any:
        gate.touch()
        ends = time.monotonic() + PATIENT
        while os.path.exists(f'/proc/{pid}') and time.monotonic() < ends:
            time.sleep(0.01)
        return real(pid)

    return read


# --- The server's runner ---------------------------------------------------------------------------------------------


def only_faults_run_out(monkeypatch) -> None:
    """The unit's deadline is SERVER_LIMIT, and a step done alone has what is left of it only where a fault was put
    into it."""
    alone = image_metrics._alone

    async def patient(step: str, source: Any, fault: Any, seconds: float) -> tuple[str, Any]:
        return await alone(step, source, fault, seconds if fault else PATIENT)

    monkeypatch.setattr(image_metrics, '_alone', patient)
    monkeypatch.setattr(image_metrics, 'unit_deadline', lambda: SERVER_LIMIT)


def sleeps(monkeypatch, name: str) -> None:
    monkeypatch.setitem(image_metrics.COMPUTE_FAULTS, name, image_metrics.Fault('hang'))


def test_starved_images_are_short_of_time_and_a_later_run_computes_them(within, tmp_path, caplog):
    """Two images whose computing sleeps, in the pool and alone: each is judged when it was the first of its unit,
    neither is called too large, the others are computed, and the run ends. A run after it takes them again."""

    async def scenario(r):
        ids = await job_built.local_world(r, tmp_path, ['a.png', 'one.png', 'two.png', 'b.png'])
        only_faults_run_out(r.monkeypatch)
        starved = ('one.png', 'two.png')
        for name in starved:
            sleeps(r.monkeypatch, name)
        done = await job_built.run(r, await job_built.start(r), POLICY)
        assert done['state'] == 'succeeded', done['error']
        result = done['result']
        assert (result['computed'], result['too_large'], result['short_of_time']) == (2, 0, 2), result
        assert result['named']['short_of_time'] == [
            {'id': ids[name], 'filepath': str(tmp_path / name), 'pixels': 24 * 16} for name in starved
        ]
        assert result['named']['too_large'] == []
        assert done['message'] == 'Image metrics: 2 computed, 2 left alone'
        stored = await job_built.metrics_of(r)
        assert all(stored[str(tmp_path / name)] == {} for name in starved)
        # Each time one of them reached its limit there is a line with its id, the seconds it had used and the limit.
        lines = [record.getMessage() for record in caplog.records if record.name == image_metrics.logger.name]
        said = [re.search(r'sample (\d+) reached its limit of 4 s: it had used (\d+\.\d\d) s', line) for line in lines]
        assert {int(line[1]) for line in said if line} == {ids[name] for name in starved}, lines
        assert all(line and float(line[2]) < 0.75 * SERVER_LIMIT for line in said), lines

        for name in starved:
            r.monkeypatch.delitem(image_metrics.COMPUTE_FAULTS, name)
        again = (await job_built.run(r, await job_built.start(r), POLICY))['result']
        assert (again['computed'], again['had_numbers']) == (2, 2)
        assert (again['short_of_time'], again['named']['short_of_time']) == (0, [])

    within(scenario)


def one_unit(r) -> ServerWorker:
    """A runner's slot whose time slice is one unit."""
    pool = r.database.pool
    return ServerWorker(
        pool,
        {image_metrics.KIND: image_metrics.handler(pool)},
        heartbeat_connect=heartbeat_connector(r.url),
        policies={image_metrics.KIND: POLICY},
        step_budget_seconds=0.001,
    )


def test_a_run_begun_before_images_were_counted_short_of_time_goes_on_and_ends_with_the_count(within, tmp_path):
    async def scenario(r):
        ids = await job_built.local_world(r, tmp_path, ['a.png', 'slow.png', 'b.png'])
        seams.one_sample_a_unit(r)
        job_id = await job_built.start(r)
        slot = one_unit(r)
        while not (await job_built.job_row(r, job_id))['progress_done']:
            await slot.run_once()
        # The checkpoint as the release before this one left it: no such count, no such list.
        before = await r.database.fetchval(
            """UPDATE jobs SET checkpoint = checkpoint #- '{counts,short_of_time}' #- '{named,short_of_time}'
               WHERE id = $1 RETURNING checkpoint""",
            job_id,
        )
        assert before['counts']['computed'] == 1
        assert 'short_of_time' not in before['counts'] and 'short_of_time' not in before['named']
        only_faults_run_out(r.monkeypatch)
        sleeps(r.monkeypatch, 'slow.png')
        done = await job_built.run(r, job_id, POLICY)
        assert done['state'] == 'succeeded', done['error']
        assert (done['result']['computed'], done['result']['short_of_time']) == (2, 1)
        assert [entry['id'] for entry in done['result']['named']['short_of_time']] == [ids['slow.png']]

    within(scenario)


def test_an_image_that_does_not_reach_its_limit_costs_the_server_no_reading(within, tmp_path):
    async def scenario(r):
        await job_built.local_world(r, tmp_path, ['a.png', 'b.png'])
        no_reading_is_taken(r.monkeypatch, server_compute)
        done = await job_built.run(r, await job_built.start(r), POLICY)
        assert done['state'] == 'succeeded', done['error']
        result = done['result']
        assert (result['computed'], result['short_of_time'], result['named']['short_of_time']) == (2, 0, [])

    within(scenario)


def suspect(monkeypatch, folder, seconds: float) -> dict:
    """The outcome of the LONG picture computed alone by the server, `seconds` left of its unit's deadline."""
    monkeypatch.setattr(image_metrics, 'memory_most', lambda: 10**9)
    monkeypatch.setattr(image_metrics, 'memory_free', lambda: 10**9)
    path = folder / 'long.png'
    path.write_bytes(sdk_built.png(steps.LONG))
    sample: Any = {'id': 7, 'filepath': str(path), 'media_type': 'image'}

    async def scenario() -> dict:
        unit = image_metrics._Unit(None, 1)
        async with asyncio.timeout(CEILING):
            return await unit._alone(sample, str(path), 0, time.monotonic() + seconds)

    return asyncio.run(scenario())


@pytest.mark.parametrize(
    'able, used, outcome',
    [
        pytest.param(True, 0.75 * SERVER_LIMIT, {'kind': 'too_large', 'reason': 'time'}, id='three-quarters'),
        pytest.param(True, 0.75 * SERVER_LIMIT - 0.01, {'kind': 'short_of_time'}, id='just-under'),
        pytest.param(False, None, {'kind': 'too_large', 'reason': 'time'}, id='no-reading-on-this-platform'),
    ],
)
def test_the_server_compares_what_was_used_with_the_whole_limit(monkeypatch, tmp_path, caplog, able, used, outcome):
    """The step had a tenth of a second left of the unit's deadline; what it is compared with is the whole of it."""
    only_faults_run_out(monkeypatch)
    sleeps(monkeypatch, 'long.png')
    reading(monkeypatch, server_compute, used, able)
    assert suspect(monkeypatch, tmp_path, 0.1) == {**outcome, 'pixels': PIXELS}
    (line,) = [record.getMessage() for record in caplog.records if record.name == image_metrics.logger.name]
    assert 'sample 7 reached its limit of 4 s' in line
    assert ('there is no reading' if used is None else f'it had used {used:.2f} s') in line


def test_a_header_that_ran_out_is_named_with_the_files_length(monkeypatch, tmp_path):
    outcome = suspect(monkeypatch, tmp_path, 0.0)  # nothing left: no process starts in no time
    assert outcome == {'kind': 'short_of_time', 'bytes': (tmp_path / 'long.png').stat().st_size}


def test_judging_an_image_at_its_limit_does_not_load_the_sdk_into_the_runner(tmp_path):
    """In a process of its own, as the runner is: the image is judged by the real reading, and no module of the SDK is
    loaded there (its computing processes load it)."""
    path = tmp_path / 'long.png'
    path.write_bytes(sdk_built.png(steps.LONG))
    script = (
        'import asyncio, sys, time\n'
        'from backend import image_metrics\n'
        "sample = {'id': 1, 'filepath': sys.argv[1], 'media_type': 'image'}\n"
        'async def judge():\n'
        '    return await image_metrics._Unit(None, 1)._alone(sample, sys.argv[1], 0, time.monotonic())\n'
        "print(asyncio.run(judge())['kind'], sorted(m for m in sys.modules if m.split('.')[0] == 'fridge'))\n"
    )
    ran = subprocess.run(
        [sys.executable, '-c', script, str(path)],
        cwd=job_built.ROOT,
        capture_output=True,
        text=True,
        timeout=CEILING,
    )
    assert (ran.returncode, ran.stdout.strip()) == (0, 'short_of_time []'), ran.stderr


ENDINGS = ['answers', 'killed', 'crashes']


@pytest.mark.parametrize('ending', ENDINGS)
def test_a_process_that_ends_by_itself_at_its_limit_is_read_as_any_other_on_the_server(monkeypatch, tmp_path, ending):
    """On a platform that gives the reading, none means that the process has ended: nothing is said of time."""
    only_faults_run_out(monkeypatch)
    sleeps(monkeypatch, 'long.png')  # for its short limit: what is computed stands in below
    gate = tmp_path / 'gate'
    step = functools.partial(steps.alone_ends_at_the_gate, str(gate), ending)
    monkeypatch.setattr(server_compute, 'alone', step)
    reading(monkeypatch, server_compute, ends_at(server_compute, gate))
    outcome = suspect(monkeypatch, tmp_path, 0.1)
    assert gate.exists()  # it was at its limit
    if ending == 'answers':
        status, values = sdk_compute.compute(str(tmp_path / 'long.png'))
        assert (status, outcome) == ('ok', {'kind': 'computed', 'values': values})
    elif ending == 'killed':
        assert outcome == {'kind': 'too_large', 'pixels': PIXELS, 'reason': 'memory'}
    else:
        assert outcome == {'kind': 'could_not_be_read', 'cause': 'undecodable'}


# --- The SDK's compute worker ----------------------------------------------------------------------------------------


def only_the_long_one_runs_out(r) -> None:
    """The unit gives an image WORKER_LIMIT, and only the LONG picture's computing is held to it (the server's own
    units keep the server's limit)."""
    write = image_metrics._write_unit
    r.monkeypatch.setattr(
        image_metrics,
        '_write_unit',
        lambda job_id, unit: write(job_id, {**unit, 'image_seconds': WORKER_LIMIT}),
    )

    def limited(method: Callable) -> Callable:
        def run(self: Any, step: Any, data: bytes) -> Any:
            unit = copy.copy(self)  # the same unit but for its limit
            if step in ('header', sdk_compute.header) or steps.size(data) != steps.LONG:
                unit.image_seconds = PATIENT
            return method(unit, step, data)

        return run

    for name in ('_pooled', '_alone'):
        r.monkeypatch.setattr(image_metrics_worker._Unit, name, limited(getattr(image_metrics_worker._Unit, name)))


async def three(r, compute: Callable, alone: Callable = sdk_compute.alone) -> list[int]:
    """Three samples, the second the LONG picture; the worker's two computing steps are `compute` and `alone`."""
    await built.world(r, 0)
    ids = []
    for name, size in (('before', (24, 16)), ('long', steps.LONG), ('after', (25, 16))):
        (r.folder / f'data/{name}.png').write_bytes(sdk_built.png(size))
        ids.append(await built.sample(r, f'{name}.png'))
    only_the_long_one_runs_out(r)
    r.monkeypatch.setattr(image_metrics_worker, 'compute_step', compute)
    r.monkeypatch.setattr(image_metrics_worker, 'alone_step', alone)
    return ids


SLEEPS = functools.partial(steps.compute_waits, 'sleeps')
ALONE_SLEEPS = functools.partial(steps.alone_waits, 'sleeps')


async def the_run(r, sdk) -> dict:
    """A run through the SDK's worker, while it is offered units, and the server's steps, to its end."""
    client = await sdk.make(r)
    worker_id = await sdk_built.register(client)
    job = await sdk_built.through_the_end(r, await built.start(r), built.runner(r), client, worker_id)
    assert job['state'] == 'succeeded', job['error']
    return job


def test_a_starved_image_ends_the_answer_and_a_unit_that_begins_with_it_goes_back_to_the_server(within, sdk, capsys):
    """The LONG picture's computing is stopped in the pool, and asleep alone. The first unit is answered up to the
    picture before it; the next begins with it and is given back, which is no failed try: the run was one below the
    most it may have, and goes on. The server records the offer's end as it does any other's, so the run offers no
    unit for the pause though the worker is free, and computes the rest itself."""

    async def scenario(r):
        ids = await three(r, functools.partial(steps.compute_waits, 'stops'), ALONE_SLEEPS)
        client = await sdk.make(r)
        worker_id = await sdk_built.register(client)
        job_id = await built.start(r)
        slot = built.runner(r)

        assert await sdk_built.take_unit(r, slot, client, worker_id) is not None
        await slot.run_once()  # the server writes the answer
        checkpoint = (await built.job_row(r, job_id))['checkpoint']
        counts = checkpoint['counts']
        assert (checkpoint['cursor'], checkpoint['examined']) == (ids[0], 1), checkpoint
        assert (counts['computed'], counts['too_large']) == (1, 0), counts

        await slot.run_once()  # the next unit, offered at once
        assert (await built.job_row(r, job_id))['placement'] == 'compute'
        nearly = image_metrics.POLICY.max_failures - 1
        await r.database.execute('UPDATE jobs SET failures = $2 WHERE id = $1', job_id, nearly)
        claimed = await asyncio.to_thread(client.claim_worker_job, worker_id, 0)
        assert claimed is not None
        await asyncio.to_thread(sdk_worker.do_job, client, worker_id, claimed)
        job = await built.job_row(r, job_id)
        given_back = (job['state'], job['placement'], job['failures'], job['error'])
        assert given_back == ('queued', 'server', nearly, None)

        await slot.run_once()
        job = await built.job_row(r, job_id)
        now = await r.database.fetchval('SELECT extract(epoch FROM clock_timestamp())::float8')
        assert 'offer' not in job['checkpoint']
        assert now - 60 < job['checkpoint']['offer_ended_at'] <= now  # the pause's start
        assert await compute_launcher.free_workers(r.database.pool, [job], (image_metrics.KIND,))
        job = await sdk_built.through_the_end(r, job_id, slot, client, worker_id)
        assert job['state'] == 'succeeded', job['error']
        assert (job['result']['computed'], job['result']['too_large']) == (3, 0), job['result']
        assert job['checkpoint']['offers'] == 2  # none in the pause

        printed, said = capsys.readouterr()
        assert f'the computing of sample {ids[1]} got too little processor time on this machine; given back' in said
        assert 'cancelled' not in printed + said  # it was not
        limits = re.findall(r'sample (\d+) reached its limit of 2 s: (.*)', said)
        assert [int(sample_id) for sample_id, _ in limits] == [ids[1]] * 4, said  # in the pool and alone, twice
        used = [float(seconds) for seconds in re.findall(r'it had used (\d+\.\d\d) s of processor time', said)]
        assert len(used) == 2 and max(used) < 0.75 * WORKER_LIMIT, said

    within(scenario)


@pytest.mark.parametrize(
    'used, too_large, offers',
    [
        pytest.param(0.75 * WORKER_LIMIT, 1, 1, id='three-quarters'),
        pytest.param(0.75 * WORKER_LIMIT - 0.01, 0, 2, id='just-under'),
    ],
)
def test_the_worker_names_an_image_that_used_its_time_and_no_other(within, sdk, used, too_large, offers):
    """Named by the worker, in its one unit, with its pixels, the others computed; or left to the server, which
    computes it."""

    async def scenario(r):
        ids = await three(r, SLEEPS, ALONE_SLEEPS)
        reading(r.monkeypatch, sdk_compute, used)
        job = await the_run(r, sdk)
        named = [(entry['id'], entry['reason'], entry['pixels']) for entry in job['result']['named']['too_large']]
        assert named == [(ids[1], 'time', PIXELS)] * too_large
        assert (job['result']['computed'], job['checkpoint']['offers']) == (3 - too_large, offers)

    within(scenario)


def test_where_the_platform_gives_no_reading_the_worker_names_the_image_at_its_first_limit(within, sdk, capsys):
    """As before there was a reading, and with no further try: alone, the picture would be computed."""

    async def scenario(r):
        ids = await three(r, SLEEPS)
        reading(r.monkeypatch, sdk_compute, None, able=False)
        job = await the_run(r, sdk)
        named = [(entry['id'], entry['reason'], entry['pixels']) for entry in job['result']['named']['too_large']]
        assert (named, job['result']['computed']) == ([(ids[1], 'time', PIXELS)], 2)
        limits = re.findall(r'sample (\d+) reached its limit of 2 s: (.*)', capsys.readouterr().err)
        assert limits == [(str(ids[1]), 'there is no reading of the processor time it used')]

    within(scenario)


@pytest.mark.parametrize('ending', ENDINGS)
def test_a_process_that_ends_by_itself_at_its_limit_is_read_as_any_other_on_the_worker(within, sdk, ending):
    async def scenario(r):
        gate = r.folder / 'gate'
        ids = await three(r, SLEEPS, functools.partial(steps.alone_ends_at_the_gate, str(gate), ending))
        reading(r.monkeypatch, sdk_compute, ends_at(sdk_compute, gate))
        job = await the_run(r, sdk)
        result = job['result']
        assert gate.exists() and job['checkpoint']['offers'] == 1  # it was at its limit, and the worker answered it
        assert result['computed'] == (3 if ending == 'answers' else 2), result
        assert [(entry['id'], entry['reason']) for entry in result['named']['too_large']] == (
            [(ids[1], 'memory')] if ending == 'killed' else []
        )
        assert [(entry['id'], entry['cause']) for entry in result['named']['could_not_be_read']] == (
            [(ids[1], 'undecodable')] if ending == 'crashes' else []
        )

    within(scenario)


def test_an_image_that_does_not_reach_its_limit_costs_the_worker_no_reading(within, sdk, capsys):
    async def scenario(r):
        await built.world(r, 3)
        no_reading_is_taken(r.monkeypatch, sdk_compute)
        job = await the_run(r, sdk)
        assert (job['result']['computed'], job['checkpoint']['offers']) == (3, 1)
        assert 'reached its limit' not in capsys.readouterr().err

    within(scenario)


def worker_unit(ids: list[int]) -> Any:
    unit = {'ids': ids, 'seconds': PATIENT, 'image_seconds': PATIENT, 'memory_wait_seconds': 0, 'server_reads': 1}
    lease = SimpleNamespace(ended=False, message=None)
    return image_metrics_worker._Unit(None, 'desk', {'id': 'job', 'lease_token': 'lease'}, unit, lease)


def test_no_sample_is_begun_once_one_is_starved_and_the_answer_ends_before_the_lowest_of_them(monkeypatch):
    """Three samples are begun at once here. The first is answered, and the fourth begun in its place; the third is
    starved, then the second; only then can another end, and give its place to a fifth."""
    monkeypatch.setattr(image_metrics_worker, '_cpus', lambda: 1)
    begun: list[int] = []

    def sample(self: Any, sample_id: int) -> dict:
        begun.append(sample_id)
        ends = time.monotonic() + PATIENT
        while sample_id in (2, 4) and not self.starved and time.monotonic() < ends:
            time.sleep(0.01)
        if sample_id in (2, 3):
            self.starved.append(sample_id)
            return {}
        return {'computed': {'of': sample_id}}

    monkeypatch.setattr(image_metrics_worker._Unit, '_sample', sample)
    assert worker_unit(list(range(1, 21))).run() == {'through': 1, 'samples': {'1': {'computed': {'of': 1}}}}
    assert set(begun) <= {1, 2, 3, 4}


def test_a_unit_whose_first_sample_is_starved_has_no_answer(monkeypatch):
    def sample(self: Any, sample_id: int) -> dict:
        if sample_id == 1:
            self.starved.append(sample_id)
        return {}

    monkeypatch.setattr(image_metrics_worker._Unit, '_sample', sample)
    with pytest.raises(image_metrics_worker.Starved, match='the computing of sample 1 got too little processor time'):
        worker_unit([1, 2, 3]).run()
