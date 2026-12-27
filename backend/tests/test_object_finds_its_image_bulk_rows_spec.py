"""A bulk job reads what it changes and not, once a unit, what is left of the dataset. Written from the contract of "an
object finds its image by the image's id alone" (its rules 2b and 3b) and from what the release before does, not from
the change.

A bulk delete of images with their objects and a bulk tag, run to their end by a runner slot in the units the job makes
itself, at two sizes: 4,000 images with 8,000 objects, and twice that. The job of twice the size may read twice the
rows. One size does not tell: a job whose every unit reads what is left of its dataset, or all of it, looks cheap at
12,000 samples (twelve units) and reads four times as much at 24,000 (twenty-four).

Counted and placed as in test_object_finds_its_image_rows_spec.py: rows of `samples` from the server's counters, a
large dataset analysed beside the two measured ones, which the statistics have not seen (or have: the second state,
which was right before and must not get worse). A try that the runner puts back (a lock held for a
moment, a unit out of its time on a loaded machine) is made again, as the runner makes it, and what it read counts.

A job stops being run once it has read more than its bound: its verdict is known then, and before this piece the rest
would take minutes."""

import asyncio
import dataclasses
import os
from typing import Any, NamedTuple

import pytest

from backend import bulk_jobs
from backend.routers import datasets
from backend.tests import test_bulk_jobs
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_job_runner import make_worker
from backend.tests.test_object_finds_its_image_rows_spec import (
    NOT_SEEN,
    SEEN,
    begin,
    lay,
    place,
    rows_read,
    states,
)

registry_database = registry_helpers.registry_database
USER = registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)

SMALLER, LARGER = 1, 3  # the two measured datasets; 2 is the large one the statistics know
IMAGES = {SMALLER: 4_000, LARGER: 8_000}
EACH = 2
FIRST_IMAGE = {SMALLER: 1_000_001, LARGER: 3_000_001}
FIRST_OBJECT = {SMALLER: 2_000_001, LARGER: 4_000_001}
SESSIONS = 3  # the pool's
LIMIT = 600  # seconds a test may take, to fail clearly: 36,000 samples are laid, and deleted or tagged
TIMES = 2.5  # the most the job of twice the size may read, in the smaller one's rows
NO_WAITS = dataclasses.replace(bulk_jobs.POLICY, retry_seconds=0.001)

BY_FILTER, BY_IDS = 'by a filter', 'by their ids'
both_ways = pytest.mark.parametrize('asked', [BY_FILTER, BY_IDS])
DELETE, TAG = 'delete', 'tag'
# The most rows a job may read for each of its samples. One statement of a unit that still reads what is left of its
# dataset adds six at the smaller size and thirteen at the larger, to a delete; to a tag eleven and twenty-three.
MOST = {
    (DELETE, BY_FILTER): {NOT_SEEN: 12, SEEN: 10},  # the release before reads 5,550 and 12,090; seen, 9.1 and 8.0
    (DELETE, BY_IDS): {NOT_SEEN: 9, SEEN: 7},  # 5,550 and 12,720; seen, 5.8 and 5.9
    (TAG, BY_FILTER): {NOT_SEEN: 9, SEEN: 7},  # 49 and 97; seen, 6.1 and 5.5
    (TAG, BY_IDS): {NOT_SEEN: 5, SEEN: 4},  # 36 and 72; seen, 3 and 3
}
THE_IMAGES = {'field': 'media_type', 'operator': '!=', 'value': 'object'}


def run(registry_database, scenario):
    async def bounded(database):
        async with asyncio.timeout(LIMIT):
            await scenario(database)

    registry_database(bounded, pool_size=SESSIONS)


class Run(NamedTuple):
    samples: int  # the dataset's before the job: each is deleted, or tagged
    read: int
    units: int
    job: dict[str, Any]

    def __str__(self):
        ended = f'{self.job["state"]} after' if self.job['state'] not in ('queued', 'running') else 'stopped after'
        return f'{self.read:,} rows of samples read for {self.samples:,} samples, {ended} {self.units} units'


async def run_job(database, job_id, samples, most) -> Run:
    """The job run by a runner slot, a unit at a time, to its end or until it has read more than `most` rows."""
    before = await rows_read(database)
    for units in range(1, 1_000):
        await database.execute(
            "UPDATE jobs SET available_at = clock_timestamp() WHERE id = $1 AND state = 'queued'",
            job_id,
        )
        worker = await make_worker(
            database,
            {bulk_jobs.KIND: bulk_jobs.handler(database.pool)},
            policies={bulk_jobs.KIND: NO_WAITS},
            step_budget_seconds=1e-6,
        )
        assert await worker.run_once(), 'the slot found no bulk job to run'
        read = await rows_read(database) - before
        job = dict(await database.fetchrow('SELECT state, result, error FROM jobs WHERE id = $1', job_id))
        if read > most or job['state'] not in ('queued', 'running'):
            return Run(samples, read, units, job)
        await asyncio.sleep(0)
    pytest.fail('The job did not end in 1,000 units')


async def placed(database, state):
    await database.execute(
        "INSERT INTO datasets (id, name, is_global, everyone_level) VALUES ($1, 'larger', TRUE, 3)",
        LARGER,
    )
    await begin(database, alone=15_000)
    for dataset_id, images in IMAGES.items():
        await lay(database, dataset_id, images, EACH, FIRST_IMAGE[dataset_id], FIRST_OBJECT[dataset_id])
    await place(database, state, SMALLER, LARGER)


def target(dataset_id, how, *, objects_too) -> dict[str, Any]:
    """What a request sends to name the dataset's images, or all of its samples."""
    if how == BY_FILTER:
        return {'filters': {} if objects_too else THE_IMAGES}
    images = IMAGES[dataset_id]
    ids = list(range(FIRST_IMAGE[dataset_id], FIRST_IMAGE[dataset_id] + images))
    if objects_too:
        ids += range(FIRST_OBJECT[dataset_id], FIRST_OBJECT[dataset_id] + images * EACH)
    return {'sample_ids': ids}


def require(state, runs: list[Run], most):
    """Each job read at most `most` rows for each of its samples, and the larger one about twice the smaller's."""
    smaller, larger = runs
    said = f'{state}: {smaller}; {larger}'
    print(f'{said}: {larger.read / smaller.read:.2f} times as many')
    over = [f'{one.read / one.samples:.1f} rows for each of {one.samples:,} samples' for one in runs]
    assert all(one.read <= most * one.samples for one in runs), f'at most {most} rows a sample, and not {over}: {said}'
    assert [one.job['state'] for one in runs] == ['succeeded'] * 2, runs
    assert larger.read <= TIMES * smaller.read, f'twice the samples may read {TIMES} times the rows at most: {said}'


@states
@both_ways
def test_3b_a_bulk_delete_of_twice_the_images_reads_twice_the_rows(registry_database, state, asked):
    """The images go with their objects. A sample is looked at to be found, to size its unit, to lock it, once more
    under the lock, and to delete it: six rows a sample, and nine by a filter, which passes the objects as well. At
    most nine and twelve; once the statistics have seen the datasets, a little above what the release before reads."""
    most = MOST[DELETE, asked][state]

    async def scenario(database):
        await placed(database, state)
        runs = []
        for dataset_id, images in IMAGES.items():
            request = datasets.BulkTargetRequest(**target(dataset_id, asked, objects_too=False))
            job_id = test_bulk_jobs.submitted(await datasets.bulk_delete_samples(dataset_id, request, USER))
            samples = images * (1 + EACH)
            done = await run_job(database, job_id, samples, most * samples)
            runs.append(done)
            if done.job['state'] == 'succeeded':
                counts = {key: done.job['result'][key] for key in ('deleted_count', 'objects_deleted')}
                assert counts == {'deleted_count': images, 'objects_deleted': images * EACH}
                assert not await database.fetchval('SELECT count(*) FROM samples WHERE dataset_id = $1', dataset_id)
        require(state, runs, most)

    run(registry_database, scenario)


@states
@both_ways
def test_3b_a_bulk_tag_of_twice_the_samples_reads_twice_the_rows(registry_database, state, asked):
    """Every image and object is tagged. Each is locked, looked at under the lock, and written: three rows a sample.
    By a filter each is found first, once or twice. At most five, and nine by a filter; once the statistics have seen
    the datasets, a little above what the release before reads."""
    most = MOST[TAG, asked][state]

    async def scenario(database):
        await placed(database, state)
        runs = []
        for dataset_id, images in IMAGES.items():
            request = datasets.BulkTagRequest(
                add_tags=['checked'],
                background=True,
                **target(dataset_id, asked, objects_too=True),
            )
            job_id = test_bulk_jobs.submitted(await datasets.bulk_tag_samples(dataset_id, request, USER))
            samples = images * (1 + EACH)
            done = await run_job(database, job_id, samples, most * samples)
            runs.append(done)
            if done.job['state'] == 'succeeded':
                assert done.job['result']['updated_count'] == samples
                tagged = "SELECT count(*) FROM samples WHERE dataset_id = $1 AND tags = '{checked}'"
                assert await database.fetchval(tagged, dataset_id) == samples
        require(state, runs, most)

    run(registry_database, scenario)
