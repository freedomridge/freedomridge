"""An open page follows a field's kind: the builder's own tests of the fields digest (backend/fields_digest.py). It
stays through writes of values, update-mode writes and statistics runs, and moves with each fact a field's kind is made
of; the active-jobs answer carries it and every field-stats answer its header, the same for every reader; the header is
read before the answer, never after it. The spec's tests are written apart, from the contract.

The last test measures the digest's cost on the active-jobs answer and prints the digest's plans; it runs only with
FRIDGE_MEASURE_FIELDS_DIGEST=1 (pytest -s shows what it prints)."""

import asyncio
import json
import os
import time
from statistics import median
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock

import pytest

from backend import access, field_types, job_queue, statistics
from backend.fields_digest import _DIGEST, digest_and_marker, fields_digest
from backend.label_fields import DISCOVERY_SQL, DISCOVERY_TYPES, discover_fields
from backend.routers import datasets, jobs
from backend.tests.statistics_helpers import run_refresh
from backend.tests.test_access_rule_spec import ADMIN, OTHER_POWER, POWER, world  # noqa: F401
from backend.tests.test_field_registry_postgres import USER, ingest, registry_database  # noqa: F401
from backend.tests.test_local_fields_writes import mirror
from backend.tests.test_sidebar_on_open import client

if TYPE_CHECKING:
    # Named as text in a cast below.
    from fastapi import Request  # noqa: F401

needs_database = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')
LIST_FIELD = 'g26_pests'


def metadata(letter: str, score: float) -> dict:
    return {
        'weeds': {'type': 'class_probabilities', 'probPath': f'probs-{letter}.png', 'classes': 2},
        'boxes': [{'label': 'car', 'bbox': [0.1, 0.1, 0.3, 0.3]}],
        'note': f'note {letter}',
        'score': score,
    }


def samples(prefix: str, score: float, tags: list, pests: list) -> list:
    return [
        {
            'filepath': f'{prefix}-{letter}.jpg',
            'metadata': metadata(letter, score),
            'tags': tags,
            'array_fields': {LIST_FIELD: pests},
        }
        for letter in 'ab'
    ]


async def add(rows: list, **options) -> None:
    await datasets.add_samples(1, {'samples': rows, **options}, user=USER)


def names(response) -> set:
    return {field['name'] for field in json.loads(response.body)}


@needs_database
def test_the_digest_stays_through_values_writes_update_mode_writes_and_statistics(
    registry_database,  # noqa: F811
    monkeypatch,
):
    async def scenario(database):
        await datasets.create_array_field(1, datasets.CreateArrayFieldRequest(field_name=LIST_FIELD), user=USER)
        await add(samples('first', 1.5, ['a'], ['aphid']))
        await run_refresh(database, 1)
        before = await fields_digest(database, 1)
        seen = []

        async def step(what: str) -> None:
            seen.append((what, await fields_digest(database, 1)))

        await datasets._get_dataset_field_stats_impl(1, None)  # the sidebar's own reading and discovery
        await step('the sidebar read the fields')
        await add(samples('second', 7, ['b'], ['mite']))
        await step('a write of values')
        await run_refresh(database, 1)
        await step('a statistics run')
        await run_refresh(database, 1)
        await step('a second statistics run')
        sample_id = await database.fetchval("SELECT id FROM samples WHERE dataset_id = 1 AND filepath = 'first-a.jpg'")
        await datasets.update_sample(1, sample_id, datasets.SampleUpdate(tags=['checked']), user=USER)
        await step('a tag edit')
        await add(samples('first', 9, ['c'], ['beetle']), on_duplicate='update', replace_tags=True)
        # The update-mode write took the list field's, the tags' and the media types' statistics away (counted again).
        statistics_rows = await database.fetchval(
            'SELECT count(*) FROM dataset_field_stats WHERE dataset_id = 1 AND field_name = ANY($1::text[])',
            [LIST_FIELD, 'tags', 'media_type'],
        )
        assert statistics_rows == 0
        await step('an update-mode write of the same samples, its list field and replaced tags')
        await run_refresh(database, 1)
        await step('the statistics run after it')
        assert [what for what, digest in seen if digest != before] == [], seen

    registry_database(scenario)


@needs_database
def test_the_digest_moves_with_each_fact_of_a_fields_kind(registry_database):  # noqa: F811
    async def scenario(database):
        await ingest([{**metadata('a', 1), 'shape': {'x': 1}}])
        await run_refresh(database, 1)
        seen = [await fields_digest(database, 1)]

        async def moved(what: str) -> str:
            now = await fields_digest(database, 1)
            assert now not in seen, what
            seen.append(now)
            return now

        async def score(column: str, value) -> None:
            await database.execute(
                f"UPDATE dataset_fields SET {column} = $1 WHERE dataset_id = 1 AND field_name = 'score'",
                value,
            )

        await ingest([{'extra': 1}], prefix='new-field')
        await moved('a write that brings a new field')
        async with database.pool.acquire() as connection:
            await field_types.change_record(connection, 1, 'extra', 'string')
        await moved("a field's type changed")
        await score('display_type', 'enum')
        unpromoted = await moved('a display type set')
        await score('is_promoted', True)
        await moved('a field promoted')
        await score('is_promoted', False)
        assert await fields_digest(database, 1) == unpromoted  # demoted: the facts, and the digest, as before

        await ingest([{'shape': {'label': 'round'}}], prefix='shape')  # the classifications' record gains it
        await moved('an overlay record gaining a name by a write')

        # Trial C: class probabilities become a classification; the write adds the field to the classifications'
        # record, and the statistics take it out of the probabilities'.
        await ingest([{**metadata('a', 1), 'weeds': {'label': 'weed'}}], on_duplicate='update')
        await moved('an overlay record gaining a name by an update-mode write')
        await run_refresh(database, 1)
        assert 'weeds' not in await database.fetchval(
            'SELECT unique_values FROM dataset_field_stats WHERE dataset_id = 1 AND field_name = $1',
            '__probability_fields__',
        )
        await moved('an overlay record losing a name by a statistics run')

        # A mirror's own `@local.` field.
        first, *_ = await mirror(database)
        own = await fields_digest(database, 2)
        await datasets.update_sample(2, first, datasets.SampleUpdate(metadata={'@local.weeds': 3}), user=USER)
        assert await fields_digest(database, 2) != own

    registry_database(scenario)


async def run_job(database, job_id) -> None:
    """One statistics job to its end, as the runner runs it (statistics_helpers.run_refresh asks for one of its own,
    which would take the earlier job's request into its own)."""
    from backend.tests.test_job_runner import make_worker

    worker = await make_worker(
        database,
        {statistics.KIND: statistics.handler(database.pool)},
        policies={statistics.KIND: statistics.POLICY},
    )
    deadline = time.monotonic() + 30
    while (state := await database.fetchval('SELECT state FROM jobs WHERE id = $1', job_id)) in ('queued', 'running'):
        assert time.monotonic() < deadline, 'The statistics job did not end within 30 seconds'
        await worker.run_once()
    assert state == 'succeeded'


@needs_database
def test_a_record_gaining_a_name_by_a_statistics_run_moves_the_digest_at_that_run(registry_database):  # noqa: F811
    """Trial B's order on a new dataset: a run asked for before the write publishes the overlay records without the
    write's field, which the write could not add to a record not yet published; the server calls it a plain object
    until the next run, whose publication moves the digest."""

    async def scenario(database):
        asked = await statistics.request_refresh(database.pool, 2, created_by=1)
        await ingest([{'thing': {'type': 'heatmap', 'mapPath': 'h.png'}}], dataset_id=2)
        written = await fields_digest(database, 2)
        await run_job(database, asked['id'])
        assert await fields_digest(database, 2) == written
        fields = {field['name']: field for field in await datasets._get_dataset_field_stats_impl(2, None)}
        assert fields['thing']['type'] == 'object'
        await run_refresh(database, 2)
        assert await fields_digest(database, 2) != written
        fields = {field['name']: field for field in await datasets._get_dataset_field_stats_impl(2, None)}
        assert fields['thing']['type'] == 'heatmap'

    registry_database(scenario)


@needs_database
def test_the_poll_and_every_fields_answer_carry_one_digest_for_every_reader(world):  # noqa: F811
    async def scenario(w):
        await ingest([metadata('a', 1), metadata('b', 2)])
        await run_refresh(w.database, 1)
        await w.share(1, POWER, 'view')
        digest = await fields_digest(w.database, 1)
        for user in (ADMIN, POWER):
            active = await w.call(user, 'GET', '/api/datasets/1/jobs/active')
            assert active.status_code == 200, active.text
            # Every key it had, and the digest.
            assert set(active.json()) == {
                'running',
                'resuming',
                'waiting',
                'next_cursor',
                'fields_digest',
                'stats_marker',
            }
            assert active.json()['fields_digest'] == digest
            for body in (
                {},  # the sidebar
                {'filters': {'logic': 'AND', 'filters': [{'field': 'score', 'operator': '>=', 'value': 2}]}},
                {'fields': ['score']},  # an opened section's facet
                {'fields': ['score'], 'stream': True},
            ):
                answer = await w.call(user, 'POST', '/api/datasets/1/field-stats', json=body)
                assert answer.status_code == 200, (body, answer.text)
                assert answer.headers['X-Fields-Digest'] == digest, body
        # Who may not read the dataset reads neither.
        assert (await w.call(OTHER_POWER, 'GET', '/api/datasets/1/jobs/active')).status_code == 403

    world(scenario)


@needs_database
def test_the_header_is_read_before_the_answer_never_after(registry_database, monkeypatch):  # noqa: F811
    async def scenario(database):
        await ingest([{'score': 1}, {'score': 2}])
        await run_refresh(database, 1)
        before = await fields_digest(database, 1)
        impl = datasets._get_dataset_field_stats_impl
        place = {'write': ''}

        async def field(name: str, present: bool) -> None:
            statement = (
                "INSERT INTO dataset_fields (dataset_id, field_name, field_type) VALUES (1, $1, 'number')"
                if present
                else 'DELETE FROM dataset_fields WHERE dataset_id = 1 AND field_name = $1'
            )
            await database.execute(statement, name)

        async def with_a_write(*args, **kwargs):
            if place['write'] == 'before':
                await field('early', True)
            answer = await impl(*args, **kwargs)
            if place['write'] == 'after':
                await field('late', True)
            return answer

        monkeypatch.setattr(datasets, '_get_dataset_field_stats_impl', with_a_write)

        # A write after the answer's rows were read: the header is the digest they were read with, never the newer
        # one, which would hide the new field from the page for good.
        place['write'] = 'after'
        for request in (datasets.FieldStatsRequest(), datasets.FieldStatsRequest(fields=['score'])):
            response = await datasets.get_dataset_field_stats_post(1, request, client())
            assert response.headers['X-Fields-Digest'] == before
            assert 'late' not in names(response)
            assert await fields_digest(database, 1) != before
            await field('late', False)
        streamed = await datasets.get_dataset_field_stats_post(
            1,
            datasets.FieldStatsRequest(fields=['score'], stream=True),
            client(),
        )
        assert streamed.headers['X-Fields-Digest'] == before
        lines = [json.loads(line) async for chunk in streamed.body_iterator for line in chunk.splitlines() if line]
        assert lines[-1] == {'done': True} and await fields_digest(database, 1) != before  # the write was made
        await field('late', False)

        # A write before the answer's first read: the header is older than the answer, so the next poll differs from
        # it and the page asks once more.
        place['write'] = 'before'
        response = await datasets.get_dataset_field_stats_post(1, datasets.FieldStatsRequest(), client())
        assert response.headers['X-Fields-Digest'] == before
        assert 'early' in names(response) and await fields_digest(database, 1) != before

    registry_database(scenario)


@needs_database
def test_a_first_open_header_holds_the_records_its_own_scan_published(registry_database, monkeypatch):  # noqa: F811
    """The sidebar's first scan of a dataset whose overlay records were never published publishes them before the
    digest is read, so the header agrees with the next poll; a field written after that publication is in both the
    header and the answer, which reads every fact it shows after the digest."""

    async def scenario(database):
        await ingest([metadata('a', 1), metadata('b', 2)])
        unpublished = await database.fetchval(
            'SELECT count(*) FROM dataset_field_stats WHERE dataset_id = 1 AND field_name = ANY($1::text[])',
            list(DISCOVERY_TYPES),
        )
        assert unpublished == 0
        before = await fields_digest(database, 1)
        publish = datasets._publish_first_records

        async def then_a_field(id: int) -> dict:
            scanned = await publish(id)
            await database.execute(
                "INSERT INTO dataset_fields (dataset_id, field_name, field_type) VALUES (1, 'late', 'number')",
            )
            return scanned

        monkeypatch.setattr(datasets, '_publish_first_records', then_a_field)
        response = await datasets.get_dataset_field_stats_post(1, datasets.FieldStatsRequest(), client())
        kinds = {field['name']: field['type'] for field in json.loads(response.body)}
        assert (kinds['weeds'], kinds['boxes'], kinds['late']) == ('class_probabilities', 'detections', 'number')
        assert response.headers['X-Fields-Digest'] == await fields_digest(database, 1) != before

    registry_database(scenario)


@needs_database
def test_a_record_the_first_scan_could_not_publish_is_scanned_once_and_answered_with_what_it_found(
    registry_database,  # noqa: F811
    monkeypatch,
):
    """Two ways a first scan publishes nothing. It finds nothing (a full refresh queued on a counted dataset, which
    publishes the record itself): the answer has no names for it. It finds names it may not write (a dataset being
    deleted, readable to the end): the answer has those names, as on main, and the reads write nothing. Either way the
    record is scanned once, and the header is the digest, which has no names for a record not published."""

    async def scenario(database):
        heatmap = {'thing': {'type': 'heatmap', 'mapPath': 'h.png'}}
        await ingest([heatmap])
        await run_refresh(database, 1)
        await database.execute(
            "DELETE FROM dataset_field_stats WHERE dataset_id = 1 AND field_name = '__heatmap_fields__'",
        )
        await statistics.request_refresh(database.pool, 1, force=True)
        await ingest([heatmap], dataset_id=2)  # never counted: no record published
        submitted = await datasets.delete_dataset(2, USER)
        await job_queue.cancel_job(database.pool, submitted['job_id'])  # it stays a dataset being deleted
        statistics_rows = 'SELECT * FROM dataset_field_stats WHERE dataset_id = 2 ORDER BY id'
        before = await database.fetch(statistics_rows)
        calls: list = []

        async def counted(pool, dataset_id, cache, cached=None):
            calls.append((dataset_id, cache))
            return await discover_fields(pool, dataset_id, cache, cached)

        monkeypatch.setattr(datasets, 'discover_fields', counted)
        for dataset_id, kind in ((1, 'object'), (2, 'heatmap')):
            response = await datasets.get_dataset_field_stats_post(dataset_id, datasets.FieldStatsRequest(), client())
            assert calls.count((dataset_id, '__heatmap_fields__')) == 1, dataset_id
            assert {field['name']: field['type'] for field in json.loads(response.body)}['thing'] == kind
            assert response.headers['X-Fields-Digest'] == await fields_digest(database, dataset_id)
        assert await database.fetch(statistics_rows) == before

    registry_database(scenario)


class Leaving:
    """A client whose request was read, which leaves when `gone` is set."""

    def __init__(self) -> None:
        self.gone = asyncio.Event()

    async def receive(self) -> dict:
        await self.gone.wait()
        return {'type': 'http.disconnect'}


@needs_database
def test_a_reader_who_leaves_during_the_first_scan_stops_it(registry_database, monkeypatch):  # noqa: F811
    """The first scan is the answer's work: a reader who leaves while it runs gets the answer of one who left (499,
    which nobody reads), and the scan is cancelled with its transaction (its advisory lock and SET LOCAL end with it)
    and its connection back in the pool; the record stays unpublished, and the next request publishes it."""

    async def scenario(database):
        await ingest([metadata('a', 1), metadata('b', 2)])
        cache, original = '__probability_fields__', DISCOVERY_SQL['__probability_fields__']
        monkeypatch.setitem(DISCOVERY_SQL, cache, f'(SELECT TRUE FROM pg_sleep(30) g26_first_scan) AND ({original})')

        async def sessions(condition: str) -> int:
            return await database.fetchval(
                'SELECT count(*) FROM pg_stat_activity WHERE pid <> pg_backend_pid() '
                f'AND datname = current_database() AND {condition}',
            )

        async def until(what: str, done) -> None:
            deadline = time.monotonic() + 10
            while not await done():
                assert time.monotonic() < deadline, what
                await asyncio.sleep(0.05)

        leaving = Leaving()
        request = datasets.FieldStatsRequest()
        answer = asyncio.ensure_future(datasets.get_dataset_field_stats_post(1, request, cast('Request', leaving)))
        sleeping = "state = 'active' AND query LIKE '%g26_first_scan%'"
        await until('the first scan holding its lock', lambda: sessions(sleeping))
        assert not answer.done()
        left = time.monotonic()
        leaving.gone.set()
        response = await asyncio.wait_for(answer, 10)
        assert response.status_code == 499 and time.monotonic() - left < 5

        async def ended() -> bool:
            scanning = await sessions("query LIKE '%g26_first_scan%' AND state <> 'idle'")
            open_transactions = await sessions("state LIKE 'idle in transaction%'")
            locks = await database.fetchval(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid <> pg_backend_pid() "
                'AND database = (SELECT oid FROM pg_database WHERE datname = current_database())',
            )
            return scanning == open_transactions == locks == 0

        await until('the scan, its transaction and its lock ended', ended)
        assert database.pool.get_idle_size() == database.pool.get_size()
        published = await database.fetchval(
            'SELECT count(*) FROM dataset_field_stats WHERE dataset_id = 1 AND field_name = $1',
            cache,
        )
        assert published == 0

        monkeypatch.setitem(DISCOVERY_SQL, cache, original)
        response = await datasets.get_dataset_field_stats_post(1, request, client())
        assert {field['name']: field['type'] for field in json.loads(response.body)}['weeds'] == 'class_probabilities'

    registry_database(scenario, pool_size=10)


@pytest.mark.skipif(not os.getenv('FRIDGE_MEASURE_FIELDS_DIGEST'), reason='A measurement, asked for by its variable')
@needs_database
def test_measure_the_digest_on_the_active_jobs_answer(registry_database, monkeypatch):  # noqa: F811
    """Rule 14: the active-jobs answer's median over 200 calls with the digest and without it (main's answer, the
    digest's read replaced by a constant), interleaved, on a dataset of 2,000 fields and on one shaped as production's
    Open Images (about 110 fields), with 30 other datasets of 110 fields beside them; and the digest's plans."""

    async def scenario(database):
        monkeypatch.setattr(jobs, 'db', database)
        monkeypatch.setattr(access, 'db', database)
        await database.execute(
            "INSERT INTO datasets (id, name, is_global, everyone_level) SELECT n, 'other-' || n, TRUE, 3 "
            'FROM generate_series(3, 32) n',
        )
        kinds = ['number', 'string', 'boolean', 'datetime', 'list', 'object']
        await database.execute(
            """INSERT INTO dataset_fields (dataset_id, field_name, field_type, is_promoted, display_type)
               SELECT d, 'field_' || lpad(n::text, 4, '0'), ($1::text[])[1 + n % 6], n % 50 = 0,
                      CASE WHEN n % 97 = 0 THEN 'enum' END
               FROM generate_series(1, 32) d,
                    generate_series(1, 2000) n WHERE d = 1 OR n <= 110""",
            kinds,
        )
        await database.execute(
            """INSERT INTO dataset_field_stats (dataset_id, field_name, field_type, sample_count, unique_values)
               SELECT dataset_id, field_name, field_type, 1000,
                      ARRAY(SELECT 'value ' || v FROM generate_series(1, 100) v)
               FROM dataset_fields""",
        )
        # The overlay records, Open Images' kinds: boxes, a masks list, classification lists; on 2,000 fields more.
        records = {
            '__detection_fields__': ['detections', 'ground_truth'],
            '__mask_overlay_fields__': ['masks'],
            '__classification_fields__': ['labels', 'positive_labels', 'negative_labels'],
        }
        for index, cache in enumerate(DISCOVERY_TYPES):
            for dataset_id in range(1, 33):
                held = records.get(cache, [])
                if dataset_id == 1:
                    held = held + [f'field_{n:04d}' for n in range(1, 2001) if n % 40 == index]
                await database.execute(
                    'INSERT INTO dataset_field_stats (dataset_id, field_name, field_type, unique_values) '
                    'VALUES ($1, $2, $3, $4::text[])',
                    dataset_id,
                    cache,
                    cache.strip('_') + '_index',
                    held,
                )
        await database.execute('ANALYZE dataset_fields; ANALYZE dataset_field_stats')
        user = {'id': 1, 'role': 'admin', 'username': 'admin'}
        built = digest_and_marker  # the route's, which `call` swaps for main's constant and back
        main = AsyncMock(return_value=('0' * 32, None))

        async def call(dataset_id: int, digest) -> float:
            monkeypatch.setattr(jobs, 'digest_and_marker', digest)
            started = time.perf_counter()
            await jobs.list_active_dataset_jobs(dataset_id, limit=25, cursor=None, user=user)
            return (time.perf_counter() - started) * 1000

        for dataset_id, label in ((1, '2,000 fields'), (2, 'about 110 fields (Open Images shape)')):
            fields = await database.fetchval('SELECT count(*) FROM dataset_fields WHERE dataset_id = $1', dataset_id)
            for _ in range(20):  # warm both
                await call(dataset_id, built)
                await call(dataset_id, main)
            timings: dict = {'with': [], 'without': []}
            for _ in range(200):
                timings['with'].append(await call(dataset_id, built))
                timings['without'].append(await call(dataset_id, main))
            medians = {key: median(values) for key, values in timings.items()}
            query = time.perf_counter()
            await fields_digest(database, dataset_id)
            alone = (time.perf_counter() - query) * 1000
            plan = await database.fetch(f'EXPLAIN (ANALYZE, BUFFERS) {_DIGEST}', dataset_id, sorted(DISCOVERY_TYPES))
            print(
                f'\nG26MEASURE dataset {dataset_id}, {label}: {fields} fields; active-jobs median with the digest '
                f"{medians['with']:.2f} ms, without {medians['without']:.2f} ms, difference "
                f"{medians['with'] - medians['without']:.2f} ms (200 calls each, interleaved); one digest read "
                f'{alone:.2f} ms',
            )
            print('G26PLAN\n' + '\n'.join(row[0] for row in plan))
            if dataset_id == 1:
                assert medians['with'] - medians['without'] <= 5, medians

    registry_database(scenario)
