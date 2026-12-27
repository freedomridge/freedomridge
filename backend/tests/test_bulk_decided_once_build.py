"""A bulk job whose filter reads other rows first finds every sample it changes, and works from that list: what it
changes, what it shows and keeps meanwhile, what it asks of a listed sample again, and what a job without such a filter
sends (docs/architecture/JOBS.md, "Bulk view mutations")."""

import asyncio
import json
import os
import random
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from backend import bulk_jobs, job_queue, stale_lassos
from backend.routers import datasets
from backend.tests import test_bulk_delete_sized_by_rows_build as sized
from backend.tests import test_bulk_jobs, test_duplicate_jobs
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_bulk_rereview import run_cleanup

registry_database = registry_helpers.registry_database  # what `bounded` runs on
bounded, clock = sized.bounded, sized.clock
USER = registry_helpers.USER
needs_postgres = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')
STATEMENTS = Path(__file__).with_name('bulk_job_statements.json')

IMAGES = {'field': 'media_type', 'operator': '!=', 'value': 'object'}
OBJECTS = {'field': 'media_type', 'operator': '=', 'value': 'object'}
HAS_X = {'field': 'tags', 'operator': 'in', 'value': ['x']}
CORN = {'field': 'crop', 'operator': '=', 'value': 'corn'}
WEED = {'field': 'label', 'operator': '=', 'value': 'weed'}
VECTOR = {'field': 'embeddings.clip', 'operator': 'exists'}
COLLAPSED = {'field': '_dup', 'operator': 'collapse_duplicates', 'value': 'dhash_8'}
IMAGE_GONE = {'field': 'parent_id', 'operator': 'unlinked_object', 'value': ['image_gone']}
TRUE: dict = {'logic': 'AND', 'filters': []}
FALSE: dict = {'field': 'id', 'operator': 'in', 'value': []}
# A sample: its id, its image's id (None for an image), its tags, its metadata.
Rows = list[tuple[int, Any, list[str], dict]]


def every(*filters):
    return {'logic': 'AND', 'filters': list(filters)}


def either(*filters):
    return {'logic': 'OR', 'filters': list(filters)}


def no(*filters):
    return {'logic': 'NOT', 'filters': list(filters)}


def has(node):
    return {'field': '_cg', 'operator': 'has_matching_object', 'value': node}


def of(node):
    return {'field': '_cg', 'operator': 'parent_matches', 'value': node}


def own(node):
    return {'field': '_cgself', 'operator': 'cg_self', 'value': node}


def images_or_objects_of(condition):
    """The images that meet the condition, or the objects whose image meets it."""
    return either(every(IMAGES, condition), of(condition))


def sizes(monkeypatch, size):
    """Units and windows of so many."""
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', size)
    monkeypatch.setattr(bulk_jobs, 'DECIDE_BATCH_SIZE', size, raising=False)


async def place(database, rows: Rows, vectors=()):
    """These samples, and which of them have a vector in clip."""
    async with registry_helpers.bulk_setup(database) as connection:
        for kind in ('image', 'object'):
            of_kind = [row for row in rows if (row[1] is None) == (kind == 'image')]
            await connection.execute(
                """INSERT INTO samples (id, dataset_id, filepath, media_type, tags, metadata)
                   SELECT id, 1, 's3://once/' || id, $1, string_to_array(tags, ','), metadata
                     FROM unnest($2::int[], $3::text[], $4::jsonb[]) t(id, tags, metadata)""",
                kind,
                [row[0] for row in of_kind],
                [','.join(row[2]) for row in of_kind],
                [{**row[3], **({} if row[1] is None else {'parent_id': row[1]})} for row in of_kind],
            )
        await connection.execute(
            """INSERT INTO dataset_fields (dataset_id, field_name, field_type)
               VALUES (1, 'crop', 'string'), (1, 'label', 'string'), (1, 'parent_id', 'number'), (1, 'note', 'string')
               ON CONFLICT DO NOTHING""",
        )
        await connection.execute(
            """INSERT INTO embeddings (dataset_id, sample_id, field_name, vector)
               SELECT 1, id, 'clip', '[1,0]' FROM unnest($1::int[]) id""",
            list(vectors),
        )


def orchard(first):
    """Six images, two of them not of corn, each with a weed (tagged x as its image is) and another object. `first`: the
    ids go to all images first, or to all objects."""
    images = {n: n if first == 'images' else 12 + n for n in range(1, 7)}
    after = 6 if first == 'images' else 0
    rows: Rows = [(images[n], None, ['x'] if n % 3 else ['z'], {'crop': 'corn' if n % 3 else 'soy'}) for n in images]
    rows += [(after + n, images[n], ['x'] if n % 3 else ['z'], {'label': 'weed'}) for n in images]
    rows += [(after + 6 + n, images[n], ['z'], {'label': 'tree'}) for n in images]
    return rows


async def ask(operation, **target):
    """The id of the bulk job asked for through its endpoint's own function."""
    if operation == 'tag':
        target = {'add_tags': ['done'], 'remove_tags': ['x'], **target}
        tagging = datasets.BulkTagRequest(background=True, **target)
        return test_bulk_jobs.submitted(await datasets.bulk_tag_samples(1, tagging, USER))
    if operation == 'set':
        setting = datasets.BulkSetRequest(background=True, **{'metadata': {'crop': 'seen'}, **target})
        return test_bulk_jobs.submitted(await datasets.bulk_set_metadata(1, setting, USER))
    if operation == 'delete vectors':
        vectors = datasets.BulkTargetRequest(**target)
        return test_bulk_jobs.submitted(await datasets.bulk_delete_embeddings(1, 'clip', vectors, USER))
    return await sized.ask(**target)


async def publish(database, job, outcome):
    """What the runner does with a unit."""
    return await job_queue.publish_step(
        database.pool,
        job['id'],
        job['lease_token'],
        checkpoint=outcome.checkpoint,
        done=outcome.done,
        total=outcome.total,
        message=outcome.message,
        result=outcome.result,
        finished=outcome.finished,
        publisher=outcome.publish,
    )


async def unit(database, job):
    return await publish(database, job, await bulk_jobs.handler(database.pool)(job))


async def state(database):
    """{id: what of it a bulk job can change}."""
    rows = await database.fetch(
        """SELECT id, tags, metadata, EXISTS (SELECT 1 FROM embeddings e WHERE e.dataset_id = 1 AND e.sample_id = s.id)
                  AS vector FROM samples s""",
    )
    return {row['id']: (sorted(row['tags']), row['metadata'], row['vector']) for row in rows}


async def matching(database, args, chosen='predicate', typed='typed_predicate_args'):
    """The samples a job's stored filter finds now."""
    rows = await database.fetch(
        f'SELECT id FROM samples WHERE dataset_id = 1 AND ({args[chosen]})',
        *bulk_jobs._restore_value(args[typed]),
    )
    return {row['id'] for row in rows}


async def listed(database):
    return [row['sample_id'] for row in await database.fetch('SELECT sample_id FROM bulk_job_targets ORDER BY 1')]


async def found(database, job):
    """The job at the end of its first phase."""
    while 'decided' not in job['checkpoint']:
        job = await unit(database, job)
    return job


# What the job changes.

CASES = {
    'images tagged x, or the objects of one: the tag goes': (
        'tag',
        lambda: images_or_objects_of(HAS_X),
    ),
    'images of corn, or the objects of one: the crop changes': (
        'set',
        lambda: images_or_objects_of(CORN),
    ),
    'images with a vector, or the objects of one: the vectors go': (
        'delete vectors',
        lambda: images_or_objects_of(VECTOR),
    ),
    'objects whose image has a weed: deleted': ('delete', lambda: every(OBJECTS, of(has(WEED)))),
    'images without a weed tagged x, or those weeds: deleted': (
        'delete',
        lambda: either(every(IMAGES, no(has(every(WEED, HAS_X)))), every(WEED, HAS_X)),
    ),
}


@needs_postgres
@pytest.mark.parametrize('size', [1, 4, 1000])
@pytest.mark.parametrize('with_a_list', [False, True], ids=['a filter', 'a filter and a list of ids'])
@pytest.mark.parametrize('case', CASES)
def test_a_job_changes_what_matched_when_it_decided_and_nothing_else(bounded, monkeypatch, case, with_a_list, size):
    sizes(monkeypatch, size)
    operation, filters = CASES[case]

    async def scenario(database):
        for first in ('images', 'objects'):
            await database.execute('DELETE FROM jobs')
            await database.execute('DELETE FROM samples')
            rows = orchard(first)
            await place(database, rows, [row[0] for row in rows if row[1] or 'x' in row[2]])
            before = await state(database)
            ids = [row[0] for row in rows if row[0] != 5]
            job_id = await ask(operation, filters=filters(), **({'sample_ids': ids} if with_a_list else {}))
            args = await database.fetchval('SELECT args FROM jobs WHERE id = $1', job_id)
            matched = await matching(database, args) & set(ids if with_a_list else before)
            assert 1 < len(matched) < len(rows)
            due = matched | {row[0] for row in rows if operation == 'delete' and row[1] in matched}
            job = await test_bulk_jobs.finish(database)
            after = await state(database)
            assert {key for key in before if after.get(key) != before[key]} == due, first
            result = job['result']
            assert sum(result.get(key, 0) for key in ('updated_count', 'deleted_count', 'deleted')) == len(matched)
            assert result.get('objects_deleted', 0) == len(due - matched)
            assert await listed(database) == []

    bounded(scenario)


@needs_postgres
@pytest.mark.parametrize('size', [1, 4, 1000])
@pytest.mark.parametrize('kinds', [['image_gone'], ['object'], ['image_gone', 'object']], ids='-'.join)
def test_the_unlinked_objects_delete_takes_the_kinds_there_were_when_it_decided(bounded, monkeypatch, kinds, size):
    """Objects 1 and 2 name no sample, 3 and 4 name them, 5 and 6 name 3 and 4: with 1 gone, 3 is of the kind of 1."""
    sizes(monkeypatch, size)

    async def scenario(database):
        await place(database, [(n, 9_999_999 if n < 3 else n - 2, [], {}) for n in range(1, 7)])
        await datasets.delete_unlinked_objects(1, datasets.UnlinkedObjectsDelete(kinds=kinds), USER)
        job = await test_bulk_jobs.finish(database)
        gone = {*([1, 2] if 'image_gone' in kinds else []), *([3, 4, 5, 6] if 'object' in kinds else [])}
        assert await sized.remaining(database) == sorted(set(range(1, 7)) - gone)
        assert job['result'] == {'deleted_count': len(gone), 'objects_deleted': 0}

    bounded(scenario)


@needs_postgres
def test_the_job_itself_changes_which_objects_have_a_gone_image(bounded, monkeypatch):
    """What the test above is about, with no upkeep in between."""
    sizes(monkeypatch, 1)

    async def scenario(database):
        await place(database, [(1, 9_999_999, [], {}), (2, 1, [], {})])
        args = await database.fetchval('SELECT args FROM jobs WHERE id = $1', await ask('delete', filters=IMAGE_GONE))
        assert await matching(database, args) == {1}
        job = await found(database, await test_bulk_jobs.claim(database))
        job = await unit(database, job)
        assert (job['result']['deleted_count'], await matching(database, args)) == (1, {2})
        await test_bulk_jobs.finish(database, job)
        assert await sized.remaining(database) == [2]

    bounded(scenario)


@needs_postgres
@pytest.mark.parametrize('size', [1, 4, 1000])
def test_a_delete_of_collapsed_duplicates_leaves_the_copies_it_did_not_show(bounded, monkeypatch, size):
    """Six pictures, each there three times. After each unit the runner's upkeep runs, which shows the next copy."""
    sizes(monkeypatch, size)

    async def scenario(database):
        await place(database, [(n, None, [], {}) for n in range(1, 19)])
        await database.execute(
            """INSERT INTO sample_hashes (sample_id, field_name, hash_hex)
               SELECT id, 'dhash_8', to_hex(id % 6) FROM samples""",
        )
        await test_duplicate_jobs.bootstrap(database, ('dhash_8',))
        args = await database.fetchval(
            'SELECT args FROM jobs WHERE id = $1',
            await ask('delete', filters=every(COLLAPSED)),
        )
        assert await matching(database, args) == set(range(1, 7))
        job, shown = await test_bulk_jobs.claim(database), []
        while job['state'] == 'running':
            gone = job['checkpoint'].get('affected', 0)
            job = await unit(database, job)
            before = await matching(database, args)
            await test_duplicate_jobs.drain(database)
            if job['checkpoint'].get('affected', 0) > gone:  # the upkeep shows more, not the job's own unit
                shown.append(len(await matching(database, args) - before) > 0)
        assert shown and all(shown)
        assert await sized.remaining(database) == list(range(7, 19))
        assert job['result'] == {'deleted_count': 6, 'objects_deleted': 0}

    bounded(scenario)


# The first phase.


@needs_postgres
@pytest.mark.parametrize('with_a_list', [False, True], ids=['a filter', 'a filter and a list of ids'])
def test_what_the_job_shows_and_writes_while_it_finds_its_samples(bounded, monkeypatch, with_a_list):
    """18 samples in windows of 5. A list of ids is there from the start, and what doesn't match is taken out."""
    monkeypatch.setattr(bulk_jobs, 'DECIDE_BATCH_SIZE', 5)

    async def scenario(database):
        rows = orchard('images')
        await place(database, rows)
        before = await state(database)
        ids = list(range(1, 14))
        await ask('tag', filters=images_or_objects_of(HAS_X), **({'sample_ids': ids} if with_a_list else {}))
        matched = [n for n in (ids if with_a_list else sorted(before)) if n % 3]
        job, total = await test_bulk_jobs.claim(database), len(ids) if with_a_list else 18
        for looked in range(5, total + 5, 5):
            seen = min(looked, total)
            assert 'decided' not in job['checkpoint']
            job = await unit(database, job)
            assert (job['progress_done'], job['progress_total'], job['result']) == (seen, total, {'updated_count': 0})
            assert job['message'] == (
                f'Finding the samples to change: {seen} of {total} looked at. Nothing is changed yet.'
            )
            kept = [n for n in matched if n <= seen] + [n for n in ids if with_a_list and n > seen]
            assert (await listed(database), await state(database)) == (kept, before)
        assert job['checkpoint']['decided'] is True and 'cursor' not in job['checkpoint']
        job = await unit(database, job)  # the first change: from here on, of the samples found
        assert (job['progress_done'], job['progress_total']) == (len(matched), len(matched))
        assert (job['result'], job['message']) == (
            {'updated_count': len(matched)},
            'Tag: examining captured samples',
        )
        assert (await test_bulk_jobs.finish(database, job))['result']['updated_count'] == len(matched)

    bounded(scenario)


@needs_postgres
def test_the_words_for_large_numbers_and_for_a_dataset_too_large_to_count(bounded, monkeypatch):
    original = asyncpg.Connection.fetchval

    async def scenario(database):
        await place(database, orchard('images'))
        await ask('tag', filters=images_or_objects_of(HAS_X))
        job = await test_bulk_jobs.claim(database)
        large = {**job, 'checkpoint': {'candidates': 1_234_567, 'looked': 1_200_000}}
        assert (await unit(database, large))['message'] == (
            'Finding the samples to change: 1,200,018 of 1,234,567 looked at. Nothing is changed yet.'
        )
        await database.execute("UPDATE jobs SET checkpoint = '{}', progress_total = NULL")
        await database.execute('DELETE FROM bulk_job_targets')

        async def slow(self, query, *args, **options):
            if query.startswith('SELECT count(*) FROM samples'):
                raise asyncpg.QueryCanceledError('placed by the test')
            return await original(self, query, *args, **options)

        monkeypatch.setattr(asyncpg.Connection, 'fetchval', slow)
        job = await unit(database, job)
        assert job['message'] == 'Finding the samples to change: 18 looked at. Nothing is changed yet.'
        assert (job['progress_done'], job['progress_total'], job['checkpoint']['candidates']) == (18, None, None)
        monkeypatch.setattr(asyncpg.Connection, 'fetchval', original)
        assert (await test_bulk_jobs.finish(database, job))['result']['updated_count'] == 12

    bounded(scenario)


@needs_postgres
@pytest.mark.parametrize(
    'end',
    ['cancelled', 'cancelled while a window is written', 'failed', 'a window undone after its work', 'its lease lost'],
)
@pytest.mark.parametrize('then', ['goes on', 'discarded'])
def test_a_job_stopped_while_it_finds_its_samples_changed_none_and_goes_on_after_the_last_window(
    bounded,
    monkeypatch,
    end,
    then,
):
    monkeypatch.setattr(bulk_jobs, 'DECIDE_BATCH_SIZE', 4)

    async def scenario(database):
        await place(database, orchard('images'))
        before = await state(database)
        job_id = await ask('tag', filters=images_or_objects_of(HAS_X))
        job = await unit(database, await test_bulk_jobs.claim(database))
        written, looked = [1, 2, 4], 4
        if end == 'cancelled while a window is written':
            outcome = await bulk_jobs.handler(database.pool)(job)
            window = outcome.publish

            async def cancelled_meanwhile(connection):
                await window(connection)
                await job_queue.cancel_job(database.pool, job_id)

            outcome.publish = cancelled_meanwhile
            assert (await publish(database, job, outcome))['state'] == 'cancelled'
            written, looked = [1, 2, 4, 5, 7, 8], 8  # that window stays
        elif end == 'cancelled':
            await job_queue.cancel_job(database.pool, job_id)
            assert (await unit(database, job))['state'] == 'cancelled'
        elif end == 'a window undone after its work':
            outcome = await bulk_jobs.handler(database.pool)(job)
            window = outcome.publish

            async def undone(connection):
                await window(connection)
                assert await connection.fetchval('SELECT count(*) FROM bulk_job_targets') == 6
                raise ConnectionError('placed by the test')

            outcome.publish = undone
            with pytest.raises(ConnectionError):
                await publish(database, job, outcome)
            await job_queue.fail_job(database.pool, job_id, job['lease_token'], {'message': 'placed by the test'})
        elif end == 'failed':
            await job_queue.fail_job(database.pool, job_id, job['lease_token'], {'message': 'placed by the test'})
        else:
            await database.execute("UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second'")
        assert (await listed(database), await state(database)) == (written, before)
        row = await database.fetchrow('SELECT message, result, checkpoint FROM jobs')
        assert row['message'] == f'Finding the samples to change: {looked} of 18 looked at. Nothing is changed yet.'
        assert (row['result'], row['checkpoint']['looked_at']) == ({'updated_count': 0}, looked)
        if then == 'discarded':
            if end == 'its lease lost':  # a running job is cancelled before it is discarded
                await job_queue.cancel_job(database.pool, job_id)
            await bulk_jobs.discard(database.pool, job_id, {**USER, 'username': 'admin'})
            assert await run_cleanup(database) == 1
            assert (await listed(database), await state(database)) == ([], before)
            return
        if end == 'its lease lost':  # the next runner's claim ends it
            await database.execute('UPDATE jobs SET retry_seconds = 0.001')
        else:
            await bulk_jobs.resume(database.pool, job_id)
        job = await test_bulk_jobs.claim(database)
        job = await unit(database, job)
        # What counted as a failure halved the window.
        assert job['progress_done'] == looked + (4 if end.startswith('cancelled') else 2)
        job = await test_bulk_jobs.finish(database, job)
        assert job['result']['updated_count'] == 12  # each counted once
        after = await state(database)
        assert {key for key in before if after[key] != before[key]} == {n for n in before if n % 3}

    bounded(scenario)


@needs_postgres
def test_a_window_that_fails_halves_and_grows_again_as_a_unit_does(bounded, monkeypatch, clock):
    monkeypatch.setattr(bulk_jobs, 'DECIDE_BATCH_SIZE', 8)

    async def scenario(database):
        await place(database, [(n, None, ['x'], {}) for n in range(1, 41)])
        job_id = await ask('tag', filters=images_or_objects_of(HAS_X))
        job = await test_bulk_jobs.claim(database)
        assert (await bulk_jobs.handler(database.pool)({**job, 'failures': 3})).checkpoint == {'candidates': 40}

        begin, before = bulk_jobs._begin, 0

        async def window(job, took=0.0, failures=0):
            """One that takes so many seconds after so many failed ones: the job, what it looked at, the next one's."""
            nonlocal before

            async def slowly(connection, job):
                await begin(connection, job)
                clock.now += took

            monkeypatch.setattr(bulk_jobs, '_begin', slowly)
            outcome = await bulk_jobs.handler(database.pool)({**job, 'failures': failures})
            job = await publish(database, job, outcome)
            before, looked = job['progress_done'], job['progress_done'] - before
            return job, looked, job['checkpoint']['deciding']

        job, looked, following = await window(job, took=3, failures=2)
        assert (looked, following) == (2, 2)
        job, looked, following = await window(job, took=3)
        assert (looked, following) == (2, 2)
        job, looked, following = await window(job)  # quick: under a quarter of the five seconds
        assert (looked, following) == (2, 4)
        job, looked, following = await window(job, took=3, failures=30)
        assert (looked, following) == (1, 1)
        # Resume goes on at the size its failures came down to, and leaves the sizes of the units alone.
        await database.execute(
            "UPDATE jobs SET state = 'failed', failures = 2, checkpoint = checkpoint || '{\"deciding\": 8}', "
            'lease_token = NULL, lease_expires_at = NULL, finished_at = NOW()',
        )
        await bulk_jobs.resume(database.pool, job_id)
        job = await test_bulk_jobs.claim(database)
        assert job['checkpoint']['deciding'] == 2 and not {'size', 'window'} & job['checkpoint'].keys()
        job, looked, following = await window(job)
        assert (looked, following) == (2, 4)
        assert (await test_bulk_jobs.finish(database, job))['result']['updated_count'] == 40

    bounded(scenario)


@needs_postgres
def test_a_job_whose_windows_run_out_of_time_says_so_changed_nothing_and_goes_on_smaller(bounded, monkeypatch):
    """Forty images in windows of 8. From image 9 on a window that writes more than two of them never ends in time."""
    monkeypatch.setattr(job_queue, 'PUBLISH_TIMEOUT_SECONDS', 1.0)
    monkeypatch.setattr(bulk_jobs, 'DECIDE_BATCH_SIZE', 8)

    async def scenario(database):
        await place(database, [(n, None, ['x'], {}) for n in range(1, 41)])
        before = await state(database)
        await database.execute(
            """CREATE FUNCTION placed_slowdown() RETURNS trigger AS $$
               BEGIN
                   IF (SELECT count(*) > 2 AND min(sample_id) > 8 FROM written) THEN PERFORM pg_sleep(10); END IF;
                   RETURN NULL;
               END; $$ LANGUAGE plpgsql;
               CREATE TRIGGER placed_slowdown AFTER INSERT ON bulk_job_targets REFERENCING NEW TABLE AS written
                   FOR EACH STATEMENT EXECUTE FUNCTION placed_slowdown()""",
        )
        job_id = await ask('tag', filters=images_or_objects_of(HAS_X))
        job, errors = await sized.run(database, job_id)  # gives up after two failures in a row
        # The first says what it always did. The one that ends the job names its window: 8 candidates, then 4.
        assert errors[0] == {'type': 'QueueBusy', 'message': sized.OUT_OF_TIME}
        assert (job['state'], job['error']) == (
            'failed',
            {
                'type': 'QueueBusy',
                'message': 'Finding the samples to change took longer than the 1 seconds a step has, even at 4 '
                'candidates at a time. Nothing has been changed. Resume goes on from here in smaller steps, 2 at a '
                'time.',
            },
        )
        assert (await listed(database), await state(database)) == (list(range(1, 9)), before)
        await bulk_jobs.resume(database.pool, job_id)
        job = await test_bulk_jobs.claim(database)
        assert (await bulk_jobs.handler(database.pool)(job)).out_of_time() is None  # not at work on the window yet
        job = await unit(database, job)  # two at a time are quick enough, as the error said
        assert (job['progress_done'], await listed(database)) == (10, list(range(1, 11)))
        await database.execute('DROP TRIGGER placed_slowdown ON bulk_job_targets')
        assert (await test_bulk_jobs.finish(database, job))['result']['updated_count'] == 40

    bounded(scenario)


@pytest.mark.parametrize(
    ('candidates', 'said'),
    [
        (
            3125,
            'even at 3,125 candidates at a time. Nothing has been changed. Resume goes on from here in smaller steps, '
            '1,562 at a time.',
        ),
        (
            2,
            'even at 2 candidates at a time. Nothing has been changed. Resume goes on from here in smaller steps, 1 at '
            'a time.',
        ),
        (
            1,
            'even at one candidate at a time. Nothing has been changed. There is no smaller step: discard this job and '
            'ask again with a simpler filter, or with a list of ids.',
        ),
    ],
)
def test_the_words_for_a_window_that_runs_out_of_time(candidates, said):
    text = bulk_jobs._over_a_window(candidates)
    assert text == f'Finding the samples to change took longer than the 5 seconds a step has, {said}'
    # The number it names is the one Resume goes on with: the fifth failure halves the window that failed once more.
    kept = {'deciding': candidates * 16}
    assert bulk_jobs._deciding({'failures': 4, 'checkpoint': kept}) == candidates
    assert bulk_jobs._deciding({'failures': 5, 'checkpoint': kept}) == max(1, candidates // 2)


@needs_postgres
def test_a_window_takes_a_units_locks_before_it_reads_and_reads_in_its_publication(bounded, monkeypatch):
    sent: list = []
    originals = {name: getattr(asyncpg.Connection, name) for name in ('fetch', 'fetchval')}

    def noting(name):
        async def noted(self, query, *args, **options):
            if 'advisory' in query or 'FROM samples' in query:
                sent.append(query)
            return await originals[name](self, query, *args, **options)

        return noted

    async def scenario(database):
        await place(database, orchard('images'))
        for operation, keys in (('tag', [20261016]), ('delete', [20261016, 20261020])):
            await database.execute('DELETE FROM jobs')
            await ask(operation, filters=images_or_objects_of(HAS_X))
            job = await test_bulk_jobs.claim(database)
            async with database.pool.acquire() as other:
                for key in keys:
                    async with other.transaction():
                        await other.execute('SELECT pg_advisory_xact_lock($1, 1)', key)
                        with pytest.raises(job_queue.QueueContended):
                            await unit(database, job)
            assert await listed(database) == []
            with monkeypatch.context() as patch:
                for name in originals:
                    patch.setattr(asyncpg.Connection, name, noting(name))
                sent.clear()
                outcome = await bulk_jobs.handler(database.pool)(job)
                assert ['count(*)' in query for query in sent] == [True]  # while the runner prepares it, no id is read
                sent.clear()
                # Sample 3 gets the tag between the two, and sample 1 loses it: the window sees both.
                await database.execute("UPDATE samples SET tags = '{x}' WHERE id = 3")
                await database.execute("UPDATE samples SET tags = '{z}' WHERE id = 1")
                await publish(database, job, outcome)
                locks = ['advisory' in query for query in sent]
                assert locks == [True] * len(keys) + [False] * (len(sent) - len(keys)) and len(sent) > len(keys)
            assert [n for n in await listed(database) if n < 7] == [2, 3, 4, 5]
            await database.execute("UPDATE samples SET tags = '{x}' WHERE id = 1")
            await database.execute("UPDATE samples SET tags = '{z}' WHERE id = 3")

    bounded(scenario)


@needs_postgres
def test_a_delete_whose_map_is_laid_out_again_while_it_decides_stops_and_writes_no_further_ids(bounded, monkeypatch):
    monkeypatch.setattr(bulk_jobs, 'DECIDE_BATCH_SIZE', 4)
    laid_out_again: list = []

    async def stale(connection, dataset_id, filters):
        return laid_out_again

    monkeypatch.setattr(stale_lassos, 'stale_maps', stale)

    async def scenario(database):
        await place(database, orchard('images'))
        await ask('delete', filters=images_or_objects_of(HAS_X))
        job = await unit(database, await test_bulk_jobs.claim(database))
        assert await listed(database) == [1, 2, 4]
        laid_out_again.append('clip')
        with pytest.raises(stale_lassos.StaleLassoRefused, match='deleted nothing more'):
            await unit(database, job)
        assert await listed(database) == [1, 2, 4]
        assert await database.fetchval('SELECT count(*) FROM samples') == 18
        # A tag edit goes ahead, as it does unit by unit.
        await database.execute('DELETE FROM jobs')
        laid_out_again.clear()
        await ask('tag', filters=images_or_objects_of(HAS_X))
        job = await test_bulk_jobs.claim(database)
        laid_out_again.append('clip')
        assert (await test_bulk_jobs.finish(database, job))['result']['updated_count'] == 12

    bounded(scenario)


@needs_postgres
def test_the_list_is_inserted_planned_for_any_values_and_the_filter_read_planned_for_its_own(bounded, monkeypatch):
    """In the first phase, and where a list of ids is staged in its request."""
    original, read = asyncpg.Connection.fetch, []

    async def fetch(self, query, *args, **options):
        if query.startswith('SELECT id FROM samples WHERE ('):
            read.append(await self.fetchval("SELECT current_setting('plan_cache_mode')"))
        return await original(self, query, *args, **options)

    async def scenario(database):
        await place(database, orchard('images'))
        await database.execute(
            """CREATE TABLE inserted (planning TEXT);
               CREATE FUNCTION note_planning() RETURNS trigger AS $$
               BEGIN INSERT INTO inserted VALUES (current_setting('plan_cache_mode')); RETURN NULL; END; $$
               LANGUAGE plpgsql;
               CREATE TRIGGER note_planning AFTER INSERT ON bulk_job_targets
                   FOR EACH STATEMENT EXECUTE FUNCTION note_planning()""",
        )

        async def planning():
            rows = await database.fetch('DELETE FROM inserted RETURNING planning')
            return [row['planning'] for row in rows]

        await ask('tag', sample_ids=[1, 2, 3])
        assert await planning() == ['force_generic_plan']
        await database.execute('DELETE FROM jobs')
        await ask('tag', filters=images_or_objects_of(HAS_X))
        job = await test_bulk_jobs.claim(database)
        monkeypatch.setattr(asyncpg.Connection, 'fetch', fetch)
        await unit(database, job)
        assert (await planning(), read) == (['force_generic_plan'], ['force_custom_plan'])

    bounded(scenario)


# What is asked again of a sample on the list.


@pytest.mark.parametrize(
    ('filters', 'asked'),
    [
        (every(WEED, of(CORN)), every(WEED, TRUE)),
        (either(every(IMAGES, CORN), of(CORN)), either(every(IMAGES, CORN), TRUE)),
        (every(IMAGES, no(has(WEED))), every(IMAGES, no(FALSE))),
        (no(every(CORN, has(WEED))), no(every(CORN, FALSE))),
        (no(no(has(WEED))), no(no(TRUE))),
        (no(no(no(COLLAPSED))), no(no(no(FALSE)))),
        (every(CORN, COLLAPSED), every(CORN, TRUE)),
        (IMAGE_GONE, {**IMAGE_GONE, 'value': []}),
        (no(IMAGE_GONE), no(FALSE)),
        (has({**CORN, 'operator': 'IN'}), TRUE),
        ({**has(WEED), 'operator': 'Has_Matching_Object'}, TRUE),
        # The page's pair is one test, read on the image and its objects together; what stands beside it is asked.
        (every(IMAGES, either(own(CORN), has(CORN))), every(IMAGES, either(TRUE))),
        (every(IMAGES, no(either(own(CORN), has(CORN)))), every(IMAGES, no(either(FALSE)))),
        (either(own(CORN), of(CORN), HAS_X), either(TRUE, HAS_X)),
        # cg_self by itself reads the sample's own row, and so does what it holds beside such a test.
        (every(own(CORN), has(WEED)), every(own(CORN), TRUE)),
        (either(own(CORN), has(WEED)), either(own(CORN), TRUE)),
        (own(every(CORN, has(WEED))), own(every(CORN, TRUE))),
        (no(own(every(CORN, has(WEED)))), no(own(every(CORN, FALSE)))),
    ],
)
def test_which_conditions_are_asked_again(filters, asked):
    assert bulk_jobs._decides_once(filters)
    assert bulk_jobs._own_conditions(filters) == asked


@pytest.mark.parametrize('filters', [None, {}, CORN, every(CORN, no(HAS_X)), own(CORN), either(own(CORN), WEED)])
def test_a_filter_on_the_samples_own_rows_is_not_decided_first(filters):
    assert not bulk_jobs._decides_once(filters)


@needs_postgres
def test_every_sample_a_filter_selects_meets_what_is_asked_of_it_again(bounded):
    """What the whole mend rests on: were it broken, by a new operator say, a job would leave out samples of its list
    without a word. Random filters, always the same ones, over a small dataset with every kind of row."""

    async def scenario(database):
        dealt = random.Random(47)
        rows: Rows = []
        for n in range(1, 13):
            crop = {'crop': dealt.choice(['corn', 'soy'])} if n % 4 else {}
            rows.append((n, None, dealt.choice([[], ['x'], ['x', 'y'], ['z']]), crop))
        for n in range(20, 60):
            image = dealt.choice([*range(1, 13), 999_999, 20, 'text'])
            label = {'label': dealt.choice(['weed', 'plant'])} if n % 5 else {'crop': 'corn'}
            rows.append((n, image, dealt.choice([[], ['x'], ['y']]), label))
        await place(database, rows, [row[0] for row in rows if row[0] % 3 == 1])
        await database.execute(
            """INSERT INTO sample_hashes (sample_id, field_name, hash_hex)
               SELECT id, 'dhash_8', to_hex(id % 5) FROM samples""",
        )
        await test_duplicate_jobs.bootstrap(database, ('dhash_8',))
        leaves = [CORN, WEED, HAS_X, IMAGES, OBJECTS, VECTOR, {'field': 'id', 'operator': '>', 'value': 25}]
        leaves += [{'field': 'crop', 'operator': operator} for operator in ('is_null', 'is_not_null', 'not_exists')]
        leaves += [{'field': 'crop', 'operator': '!=', 'value': 'corn'}, {'field': 'tags', 'operator': 'is_empty'}]
        leaves += [{'field': 'tags', 'operator': 'not in', 'value': ['y']}]
        leaves += [{'field': 'id', 'operator': 'in', 'value': [1, 25]}]
        reaching = [COLLAPSED, IMAGE_GONE, {**IMAGE_GONE, 'value': []}, {**IMAGE_GONE, 'value': ['object']}]

        def made(depth):
            roll = dealt.random()
            if depth == 0 or roll < 0.2:
                return dealt.choice(leaves if dealt.random() < 0.75 else reaching)
            if roll < 0.35:
                return dealt.choice([has, of])(made(depth - 1))
            if roll < 0.5:
                shown = every(made(depth - 1))
                return either(own(shown), dealt.choice([has, of])(shown), *([made(depth - 1)] if roll < 0.4 else []))
            if roll < 0.55:
                return own(made(depth - 1))
            if roll < 0.75:
                return no(*(made(depth - 1) for _ in range(dealt.randrange(1, 3))))
            return dealt.choice([every, either])(*(made(depth - 1) for _ in range(dealt.randrange(1, 4))))

        array_columns = await datasets.get_dataset_array_columns(1)

        async def selects(node):
            args: list = []
            return await matching(
                database,
                {'sql': bulk_jobs._compiled(node, args, 1, array_columns), 'args': bulk_jobs._freeze_value(args)},
                'sql',
                'args',
            )

        tried = selecting = asking = 0
        while tried < 1500:
            filters = every(made(4))
            if not bulk_jobs._decides_once(filters):
                continue
            tried += 1
            chosen, again = await selects(filters), await selects(bulk_jobs._own_conditions(filters))
            assert chosen <= again, json.dumps(filters)
            selecting += bool(chosen)
            asking += len(again) < len(rows)
        assert selecting > 500 and asking > 300  # the comparison says something

    bounded(scenario)


@needs_postgres
@pytest.mark.parametrize('operation', ['tag', 'delete'])
def test_an_edit_of_a_listed_samples_own_row_spares_it_and_one_of_another_row_does_not(bounded, monkeypatch, operation):
    """Images 1 to 5 of corn and a weed of each, 11 to 15: images of corn, or weeds whose image is of corn. Between the
    deciding and the units, image 2 and weed 13 stop meeting their own condition. Weed 12, listed for its image, is one
    still."""
    sizes(monkeypatch, 4)

    async def scenario(database):
        rows: Rows = [(n, None, [], {'crop': 'corn'}) for n in range(1, 6)]
        await place(database, rows + [(10 + n, n, [], {'label': 'weed'}) for n in range(1, 6)])
        filters = either(every(IMAGES, CORN), every(WEED, of(CORN)))
        await ask(operation, filters=filters, **({'remove_tags': []} if operation == 'tag' else {}))
        job = await found(database, await test_bulk_jobs.claim(database))
        assert await listed(database) == [1, 2, 3, 4, 5, 11, 12, 13, 14, 15]
        await database.execute("""UPDATE samples SET metadata = metadata || '{"crop": "soy"}' WHERE id = 2""")
        await database.execute("""UPDATE samples SET metadata = metadata || '{"label": "tree"}' WHERE id = 13""")
        job = await test_bulk_jobs.finish(database, job)
        after = await state(database)
        if operation == 'delete':
            assert sorted(after) == [2]  # 13 went with its image
            assert job['result'] == {'deleted_count': 8, 'objects_deleted': 1}
        else:
            assert [key for key, (tags, *_) in sorted(after.items()) if not tags] == [2, 13]
            assert job['result']['updated_count'] == 8

    bounded(scenario)


@needs_postgres
def test_an_object_whose_image_arrives_after_the_deciding_stays(bounded, monkeypatch):
    sizes(monkeypatch, 1)

    async def scenario(database):
        await place(database, [(1, 50, [], {}), (2, 51, [], {})])
        await datasets.delete_unlinked_objects(1, datasets.UnlinkedObjectsDelete(), USER)
        job = await found(database, await test_bulk_jobs.claim(database))
        assert await listed(database) == [1, 2]
        await place(database, [(51, None, [], {})])
        assert await database.fetchval('SELECT parent_id FROM samples WHERE id = 2') == 51
        assert (await test_bulk_jobs.finish(database, job))['result']['deleted_count'] == 1
        assert await sized.remaining(database) == [2, 51]

    bounded(scenario)


# A listed object left for its image's unit.


@needs_postgres
@pytest.mark.parametrize(
    ('meanwhile', 'left'),
    [
        (None, [40]),
        # Its image is spared: the listed weeds go in that unit all the same, the object nobody listed stays with it.
        ("""UPDATE samples SET metadata = metadata || '{"crop": "soy"}' WHERE id = 30""", [3, 30, 40]),
        # Weed 1 is moved: to an image the job leaves, to one it has passed or not come to, and to none.
        ("""UPDATE samples SET metadata = metadata || '{"parent_id": 40}' WHERE id = 1""", [40]),
        ("""UPDATE samples SET metadata = metadata || '{"parent_id": 35}' WHERE id = 1""", [40]),
        ("""UPDATE samples SET metadata = metadata || '{"parent_id": 9999}' WHERE id = 1""", [40]),
        # Weed 1 stops being one, and its image goes: it goes with it. Moved away as well, it stays.
        ("""UPDATE samples SET metadata = metadata || '{"label": "tree"}' WHERE id = 1""", [40]),
        ("""UPDATE samples SET metadata = metadata || '{"label": "tree", "parent_id": 40}' WHERE id = 1""", [1, 40]),
        ('DELETE FROM samples WHERE id = 30', [40]),
    ],
)
def test_a_listed_object_goes_in_its_images_unit_whatever_became_of_the_two(bounded, monkeypatch, meanwhile, left):
    """Weeds 1 and 2 and tree 3 of image 30, images 30 and 35 of corn, 40 of soy: images of corn, or weeds whose image
    is of corn."""
    sizes(monkeypatch, 1)

    async def scenario(database):
        rows: Rows = [
            (30, None, [], {'crop': 'corn'}),
            (35, None, [], {'crop': 'corn'}),
            (40, None, [], {'crop': 'soy'}),
        ]
        rows += [(1, 30, [], {'label': 'weed'}), (2, 30, [], {'label': 'weed'}), (3, 30, [], {'label': 'tree'})]
        await place(database, rows)
        await ask('delete', filters=either(every(IMAGES, CORN), every(WEED, of(CORN))))
        job = await found(database, await test_bulk_jobs.claim(database))
        assert await listed(database) == [1, 2, 30, 35]
        for _ in range(2):  # the weeds' own units leave them, and image 30 is whole
            job = await unit(database, job)
            assert await sized.remaining(database) == [1, 2, 3, 30, 35, 40]
        assert await listed(database) == [1, 2, 30, 35]
        if meanwhile:
            await database.execute(meanwhile)
        job = await unit(database, job)
        assert job['checkpoint']['cursor'] == 30
        in_later_unit = [1] if meanwhile and '"parent_id": 35' in meanwhile else []
        assert await sized.remaining(database) == sorted({*left, *in_later_unit, 35})
        job = await test_bulk_jobs.finish(database, job)
        assert await sized.remaining(database) == left
        gone = 6 - len(left)
        assert sum(job['result'].values()) == (gone if meanwhile is None or 'DELETE' not in meanwhile else 1)

    bounded(scenario)


@needs_postgres
def test_an_image_too_large_for_a_unit_is_named_also_when_its_listed_objects_were_left_for_it(bounded, monkeypatch):
    monkeypatch.setattr(job_queue, 'PUBLISH_TIMEOUT_SECONDS', 1.0)

    async def scenario(database):
        rows: Rows = [(100, None, [], {'crop': 'corn'}), (101, None, [], {'crop': 'corn'})]
        await place(database, rows + [(n, 100, [], {'label': 'weed'}) for n in range(1, 5)])
        await sized.slow(database, 'samples', 'OLD.parent_id = 100', seconds=0.4)  # 1.6 s of the 1 s a unit has here
        job_id = await ask('delete', filters=either(has(WEED), WEED))
        await database.execute("UPDATE jobs SET checkpoint = '{\"size\": 1, \"window\": 1}'")
        job, _ = await sized.run(database, job_id)
        assert job['state'] == 'failed'
        assert 'held only image 100 with its 4 objects' in job['error']['message']
        assert await database.fetchval('SELECT count(*) FROM samples') == 6

    bounded(scenario)


# Jobs asked for before the upgrade, from the rows the release before leaves.


async def as_before(database, checkpoint, listed=()):
    """The one job as the release before keeps it: without what is asked again, and with this checkpoint and list."""
    await database.execute(
        "UPDATE jobs SET args = args - 'own_predicate' - 'typed_own_args', checkpoint = $1",
        checkpoint,
    )
    await database.execute(
        'INSERT INTO bulk_job_targets (job_id, sample_id) SELECT id, unnest($1::int[]) FROM jobs',
        list(listed),
    )
    return await test_bulk_jobs.claim(database)


@needs_postgres
@pytest.mark.parametrize('checkpoint', [{}, {'size': 500, 'window': 500}], ids=['never tried', 'failed and resumed'])
def test_a_job_queued_before_the_upgrade_decides_first_and_asks_again(bounded, monkeypatch, checkpoint):
    sizes(monkeypatch, 1)

    async def scenario(database):
        await place(database, [(1, 50, [], {}), (2, 51, [], {}), (3, 1, [], {})])
        await datasets.delete_unlinked_objects(1, datasets.UnlinkedObjectsDelete(), USER)
        kept = await database.fetchval('SELECT args FROM jobs')
        job = await as_before(database, checkpoint)
        assert 'own_predicate' not in job['args']
        job = await found(database, job)
        assert job['args'] == kept  # compiled in its first window, as the request compiles it now
        await place(database, [(51, None, [], {})])
        await test_bulk_jobs.finish(database, job)
        assert await sized.remaining(database) == [2, 3, 51]

    bounded(scenario)


@needs_postgres
def test_an_edit_begun_before_the_upgrade_goes_on_unit_by_unit(bounded, monkeypatch):
    sizes(monkeypatch, 6)

    async def scenario(database):
        await place(database, orchard('images'))
        await ask('tag', filters=images_or_objects_of(HAS_X))
        await database.execute("UPDATE samples SET tags = '{done}' WHERE id IN (1, 2, 4, 5)")
        begun = {'cursor': 6, 'examined': 6, 'last_unit_rows': 6, 'affected': 4, 'size': 6, 'window': 6}
        job = await test_bulk_jobs.finish(database, await as_before(database, begun))
        assert job['result']['updated_count'] == 4 and 'decided' not in job['checkpoint']

    bounded(scenario)


# What it keeps after a unit of one that deleted an object and wrote its image down.
BEGUN_DELETE = {
    'size': 1,
    'cursor': 3,
    'window': 1,
    'spared': True,
    'objects': 0,
    'affected': 1,
    'examined': 1,
    'last_unit_rows': 1,
    'removed_fields': ['label', 'parent_id'],
}


@needs_postgres
@pytest.mark.parametrize('stopped', [False, True], ids=['still running', 'stopped, and resumed after the upgrade'])
def test_a_delete_begun_before_the_upgrade_leaves_the_images_written_down_and_judges_the_rest_before_their_objects_go(
    bounded,
    monkeypatch,
    stopped,
):
    """Images without a rare object, or the rare ones, in units of one (sized.mixed). The release before has deleted
    object 3 and written down its image 10; it had not come to the rare objects before images 30 and 40. 20 matches."""
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 1)

    async def scenario(database):
        await sized.mixed(database)
        job_id = await ask('delete', filters=sized.NONE_RARE)
        await database.execute('DELETE FROM samples WHERE id = 3')
        job = await as_before(database, BEGUN_DELETE, listed=[10])
        if stopped:
            await job_queue.fail_job(database.pool, job_id, job['lease_token'], {'message': 'placed by the test'})
            await bulk_jobs.resume(database.pool, job_id)
            job = await test_bulk_jobs.claim(database)
            assert await listed(database) == [10]
        written = []
        while job['state'] == 'running':
            job = await unit(database, job)
            written.append(await listed(database))
        assert await sized.remaining(database) == [4, 10, 26, 30, 40]
        assert (job['result']['deleted_count'], job['result']['objects_deleted']) == (5, 1)
        assert [10, 30, 40] in written and written[-1] == []

    bounded(scenario)


# A job whose filter reads the samples' own rows only.


def one_a_line(recorded):
    """The file: each text on a line, and each job."""
    texts = ',\n'.join(json.dumps(text) for text in recorded['texts'])
    jobs = ',\n'.join(f'{json.dumps(name)}: {json.dumps(job)}' for name, job in recorded['jobs'].items())
    return f'{{"texts": [\n{texts}\n],\n"jobs": {{\n{jobs}\n}}}}\n'


async def statements(database, operation, first, target):
    """What the units of an ordinary job send, one text after the other."""
    sent: list = []
    async with database.pool.acquire() as connection:
        connection.add_query_logger(lambda record: sent.append(' '.join(record.query.split())))
    rows = orchard(first)
    await place(database, rows, [row[0] for row in rows])
    ids = [row[0] for row in rows if row[0] != 5]
    targets = {
        'a filter': {'filters': every(HAS_X)},
        'a filter with a list': {'filters': every(HAS_X), 'sample_ids': ids},
        'a list': {'sample_ids': ids},
        'everything': {'filters': {}},
    }
    await ask(operation, **targets[target])
    job = await test_bulk_jobs.claim(database)
    await asyncio.sleep(0)  # the logger is called from the loop
    sent.clear()
    while job['state'] == 'running':
        job = await unit(database, job)
    await asyncio.sleep(0)
    return [text for text in sent if not text.startswith('SELECT pg_advisory_unlock_all')], job['result']


@needs_postgres
@pytest.mark.parametrize('first', ['images', 'objects'])
@pytest.mark.parametrize('target', ['a filter', 'a filter with a list', 'a list', 'everything'])
@pytest.mark.parametrize('operation', ['tag', 'set', 'delete', 'delete vectors'])
def test_an_ordinary_job_sends_the_statements_it_sent_before(registry_database, monkeypatch, operation, target, first):
    """In units of four, against the list recorded from the commit before a job could decide first
    (bulk_job_statements.json: each text once, and each job as their numbers). A job whose filter reads no other row
    pays nothing for the ones that do. Where a unit's statements are changed on purpose, record them again: run this
    test with FRIDGE_RECORD_BULK_STATEMENTS=1, which writes the file in place of comparing."""
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 4)
    recorded = json.loads(STATEMENTS.read_text()) if STATEMENTS.exists() else {'texts': [], 'jobs': {}}
    name = f'{operation}, {target}, {first} first'

    async def scenario(database):
        async with asyncio.timeout(60):
            sent, result = await statements(database, operation, first, target)
        if os.getenv('FRIDGE_RECORD_BULK_STATEMENTS'):
            texts = recorded['texts']
            texts += [text for text in dict.fromkeys(sent) if text not in texts]
            recorded['jobs'][name] = {'sent': [texts.index(text) for text in sent], 'result': result}
            STATEMENTS.write_text(one_a_line(recorded))
            return
        assert sent == [recorded['texts'][number] for number in recorded['jobs'][name]['sent']]
        assert result == recorded['jobs'][name]['result']

    registry_database(scenario, pool_size=1)
