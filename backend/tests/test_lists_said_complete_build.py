"""A field's list of values is never said complete while it is not: the builder's own tests of where a writer and
whoever counts a field meet, its kept row (dataset_field_stats; backend/field_registry.py, the rules above
empty_value_rows), and of the first count behind the dataset's lifecycle gate (statistics._publish_field,
cached_distinct_values, label_fields.discover_fields). The spec's tests are written apart, from the contract.

A writer is held inside its own transaction by an event of the test's, never by a time; every wait has a ceiling that
only fails the test."""

import asyncio
import contextlib
import os
import re
import time
from unittest.mock import patch

import pytest

from backend import field_kinds, field_registry, job_queue, label_fields, statistics, statistics_measure
from backend.field_registry import empty_value_rows, lock_field_lifecycle
from backend.routers import datasets, sampling, versions
from backend.tests.test_backend_four_spec import statements
from backend.tests.test_field_registry_postgres import USER, registry_database  # noqa: F401
from backend.tests.test_job_runner import make_worker

pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')

CEILING = 60  # seconds
BOX = {'bbox': [0, 0, 1, 1]}
RECORD = '__detection_fields__'
LISTS = ('media_type', 'tags', 'reviewed', 'color', 'boxes.label')


async def upload(*samples, on_duplicate='error', **options):
    payload = {'samples': list(samples), 'on_duplicate': on_duplicate, **options}
    return (await datasets.add_samples(1, payload, user=USER))['ids']


def image(path, color='red', tag='day', reviewer='ada', label='car', **metadata):
    return {
        'filepath': path,
        'tags': [tag],
        'array_fields': {'reviewed': [reviewer]},
        'metadata': {'color': color, 'boxes': [{'label': label, **BOX}], **metadata},
    }


def newcomer(path='new.mp4'):
    """A sample with a new value for every list."""
    return image(path, 'blue', 'night', 'bob', 'truck')


async def edit(sample_id, **changes):
    await datasets.update_sample(1, sample_id, datasets.SampleUpdate(**changes), USER)


async def run(database):
    """One statistics run to its end. The worker takes field_kinds' job too, which a run can queue and which would hold
    the next run back in its lane."""
    job = await statistics.request_refresh(database.pool, 1)
    worker = await make_worker(
        database,
        {statistics.KIND: statistics.handler(database.pool), field_kinds.KIND: field_kinds.handler(database.pool)},
        policies={statistics.KIND: statistics.POLICY, field_kinds.KIND: field_kinds.POLICY},
    )
    end = time.monotonic() + CEILING
    while (row := await database.fetchrow('SELECT * FROM jobs WHERE id = $1', job['id']))['state'] != 'succeeded':
        assert row['state'] in ('queued', 'running') and time.monotonic() < end, dict(row)
        await worker.run_once()


async def list_field():
    await datasets.create_array_field(1, datasets.CreateArrayFieldRequest(field_name='reviewed'), USER)


async def counted(database):
    """A dataset with every list of LISTS counted and complete."""
    await list_field()
    ids = await upload(image('one.jpg', score=5), image('two.jpg', score=7))
    await run(database)
    assert [(await kept(database, name))['values_complete'] for name in LISTS] == [True] * len(LISTS)
    return ids


async def kept(database, field):
    return await database.fetchrow(
        'SELECT *, xmin::text AS token FROM dataset_field_stats WHERE dataset_id = 1 AND field_name = $1',
        field,
    )


async def shown(field):
    """What the sidebar's answer gives as the field's values, and whether it says they are all."""
    entry = {entry['name']: entry for entry in await datasets._get_dataset_field_stats_impl(1, None)}[field]
    return entry.get('values'), entry.get('values_complete')


async def scheduled(database):
    return [job for job in await statistics.schedule_statistics(database.pool) if job['dataset_id'] == 1]


async def last_wait(database):
    """The wait the dataset's last run left for the next one (None: it left no field)."""
    result = await database.fetchval(
        "SELECT result FROM jobs WHERE dataset_id = 1 AND state = 'succeeded' "
        'ORDER BY created_at DESC, id DESC LIMIT 1',
    )
    return result.get(statistics.GATE_WAIT)


@contextlib.asynccontextmanager
async def held(module, name, write):
    """`write()`, started and held inside its transaction right after its call of `module.name`; it goes on, and
    commits, when the block ends."""
    reached, release = asyncio.Event(), asyncio.Event()
    original = getattr(module, name)

    async def holding(*args, **options):
        result = await original(*args, **options)
        reached.set()
        await release.wait()
        return result

    with patch.object(module, name, holding):
        writing = asyncio.create_task(write())
        arriving = asyncio.create_task(reached.wait())
        await asyncio.wait({writing, arriving}, timeout=CEILING, return_when=asyncio.FIRST_COMPLETED)
        arriving.cancel()
        if not reached.is_set():
            writing.cancel()
            pytest.fail(f'the writer never came to {name}: {writing}')
    try:
        yield
    finally:
        release.set()
        await asyncio.wait_for(writing, CEILING)


@contextlib.asynccontextmanager
async def gate_held(database):
    """The dataset's gate held shared by a writer that touches no list, as an upload of vectors holds it."""
    async with database.pool.acquire() as connection, connection.transaction():
        await lock_field_lifecycle(connection, 1)
        yield


def once_before(module, name, do, when=lambda *args: True):
    """`module.name` patched: `do()` runs once, right before the first call that `when` picks."""
    original = getattr(module, name)
    done: list[bool] = []

    async def first(*args, **options):
        if not done and when(*args):
            done.append(True)
            await do()
        return await original(*args, **options)

    return patch.object(module, name, first)


def once_measured(field, do):
    """`do()` runs once inside a statistics run, after it measured `field` and before it publishes it."""
    original = statistics_measure.aggregate_field
    done: list[bool] = []

    async def measured(pool, dataset_id, name, *args):
        result = await original(pool, dataset_id, name, *args)
        if name == field and not done:
            done.append(True)
            await do()
        return result

    return patch.object(statistics_measure, 'aggregate_field', measured)


# --- A field that stays keeps its row ---


async def upload_again(database, ids):
    await upload(image('one.jpg', score=5), on_duplicate='update')
    return ['media_type', 'reviewed']


async def edit_tags(database, ids):
    await edit(ids[0], tags=['night'])
    return ['tags']


async def untag(database, ids):
    await datasets.tag_samples(1, datasets.BulkTagRequest(sample_ids=[ids[0]], remove_tags=['day']), USER)
    return ['tags']


async def revert(database, ids):
    version = await versions.create_version(1, versions.CreateVersionRequest(name='before'))
    await edit(ids[0], metadata={'color': 'blue'})
    await versions.revert_to_version(1, version['id'], user=USER)
    return ['media_type', 'color']


async def clone_over(database, ids):
    await edit(ids[0], metadata={'crates': [{'label': 'box', **BOX}]})
    await run(database)
    request = datasets.FieldRenameRequest(new_name='crates', overwrite=True)
    await datasets.clone_field(1, 'boxes', request, USER)
    return ['crates.label']


@pytest.mark.parametrize('write', [upload_again, edit_tags, untag, revert, clone_over])
def test_a_list_to_be_counted_anew_is_emptied_and_its_row_stays(registry_database, write):  # noqa: F811
    async def scenario(database):
        ids = await counted(database)
        before = {name: (await kept(database, name))['id'] for name in LISTS}
        for name in await write(database, ids):
            row = await kept(database, name)
            assert row is not None, name
            assert (row['unique_values'], row['values_complete']) == (None, False), name
            assert row['sample_count'] is not None  # counted once: every writer since has met the row
            assert before.get(name, row['id']) == row['id'], name
        await run(database)
        for name in LISTS:
            assert (await kept(database, name))['values_complete'], name

    registry_database(scenario)


@pytest.mark.parametrize('operation', ['clear', 'rename'])
def test_a_field_that_goes_takes_its_label_list_along(registry_database, operation):  # noqa: F811
    async def scenario(database):
        await counted(database)
        if operation == 'clear':
            await datasets.clear_field(1, 'boxes', USER)
        else:
            await datasets.rename_field(1, 'boxes', datasets.FieldRenameRequest(new_name='crates'), USER)
        assert await kept(database, 'boxes.label') is None
        await run(database)
        if operation == 'rename':
            assert await shown('crates.label') == (['car'], True)

    registry_database(scenario)


def test_a_type_change_empties_the_row_and_the_field_is_pending(registry_database):  # noqa: F811
    async def scenario(database):
        await counted(database)
        before = await kept(database, 'score')
        await datasets.set_field_type(1, 'score', datasets.SetFieldTypeRequest(field_type='string'), USER)
        row = await kept(database, 'score')
        assert (row['id'], row['field_type']) == (before['id'], 'string')
        emptied = ('unique_values', 'min_value', 'max_value', 'last_updated')
        assert [row[column] for column in emptied] == [None] * 4 and not row['values_complete']
        # A copy of it is as little counted as itself, never a counted field without a value.
        await datasets.clone_field(1, 'score', datasets.FieldRenameRequest(new_name='copy'), USER)
        for name in ('score', 'copy'):
            entries = {entry['name']: entry for entry in await datasets._get_dataset_field_stats_impl(1, None)}
            assert entries[name]['stats_pending'] is True, name
        await run(database)
        assert await shown('score') == (['5', '7'], True)

    registry_database(scenario)


def test_a_writer_leaves_an_emptied_list_empty_and_writes_its_row_all_the_same(registry_database):  # noqa: F811
    async def scenario(database):
        ids = await counted(database)
        names = [*LISTS, 'score']
        tag = datasets.BulkTagRequest(sample_ids=ids, add_tags=['dusk'])
        for write, touched in (
            (lambda: upload(newcomer() | {'metadata': {**newcomer()['metadata'], 'score': 9}}), names),
            (lambda: datasets.tag_samples(1, tag, USER), ['tags']),
            (lambda: edit(ids[0], metadata={'color': 'green', 'boxes': [{'label': 'bus', **BOX}]}), ['color']),
        ):
            await empty_value_rows(database, 1, names)
            before = {name: (await kept(database, name))['token'] for name in touched}
            await write()
            for name in touched:
                row = await kept(database, name)
                assert (row['unique_values'], row['values_complete']) == (None, False), name
                assert row['token'] != before[name], f'{name}: a count measured before would not see the write'
        await run(database)
        assert (await kept(database, 'color'))['unique_values'] == ['blue', 'green', 'red']

    registry_database(scenario)


def test_an_opened_page_does_not_publish_over_a_write_it_did_not_measure(registry_database):  # noqa: F811
    """The page's count held between its measurement and its publication, on an emptied row; an upload commits there."""

    async def scenario(database):
        await counted(database)
        await empty_value_rows(database, 1, ['tags'])
        publishing = once_before(
            field_registry,
            '_briefly_try_lifecycle',
            lambda: upload(newcomer()),
            lambda connection, dataset_id, function: function.endswith('_shared'),
        )
        with publishing:
            assert await shown('tags') == (['day'], False)
        assert (await kept(database, 'tags'))['unique_values'] is None
        assert await shown('tags') == (['day', 'night'], True)

    registry_database(scenario)


# --- The first count, behind the gate ---


def test_beside_an_open_first_upload_no_list_is_said_complete_and_one_more_run_follows(registry_database):  # noqa: F811
    async def scenario(database):
        await list_field()
        async with held(datasets, 'insert_samples', lambda: upload(newcomer())):
            await run(database)
            assert await last_wait(database) == statistics.POLICY.retry_seconds
            assert await shown('tags') == ([], False)
            for name in ('media_type', 'tags', 'reviewed'):
                row = await kept(database, name)
                assert (row['values_complete'], row['sample_count']) == (False, None), name
            assert await kept(database, RECORD) is None  # a record is believed by its list: none is kept
        fields = {entry['name']: entry for entry in await datasets._get_dataset_field_stats_impl(1, None)}
        assert fields['boxes']['type'] == 'detections'
        assert (fields['boxes.label']['values'], fields['tags']['values']) == (['truck'], ['night'])
        assert len(await scheduled(database)) == 1
        await run(database)
        assert await last_wait(database) is None and not await scheduled(database)
        for name, values in (
            ('media_type', ['video']),
            ('tags', ['night']),
            ('reviewed', ['bob']),
            ('boxes.label', ['truck']),
        ):
            assert await shown(name) == (values, True), name

    registry_database(scenario)


def test_a_row_another_writer_made_is_marked_until_a_count_has_the_gate(registry_database):  # noqa: F811
    """An upload is open past its look for the tags' row, of which there was none; an edit makes the row. Neither a run,
    however many, nor an opened page says the list is complete before the upload has ended."""

    async def scenario(database):
        ids = await upload({'filepath': 'early.jpg', 'tags': ['day']})
        async with held(datasets, 'insert_samples', lambda: upload({'filepath': 'late.jpg', 'tags': ['night']})):
            await edit(ids[0], tags=['day', 'dusk'])
            for _ in range(2):
                await run(database)
                row = await kept(database, 'tags')
                assert (row['values_complete'], row['sample_count']) == (False, None)
                assert await shown('tags') == (['day', 'dusk'], False)
            await database.execute("UPDATE dataset_field_stats SET unique_values = NULL WHERE field_name = 'tags'")
            assert await shown('tags') == (['day', 'dusk'], False)
            assert (await kept(database, 'tags'))['unique_values'] is None
        await run(database)
        row = await kept(database, 'tags')
        assert (row['unique_values'], row['values_complete']) == (['day', 'dusk', 'night'], True)
        assert row['sample_count'] == 2

    registry_database(scenario)


def test_an_opened_page_with_the_gate_counts_a_marked_row_for_good(registry_database):  # noqa: F811
    async def scenario(database):
        ids = await upload({'filepath': 'early.jpg', 'tags': ['day']})
        await edit(ids[0], tags=['night'])
        row = await kept(database, 'tags')
        assert (row['unique_values'], row['sample_count']) == (None, None)
        assert await shown('tags') == (['night'], True)
        assert (await kept(database, 'tags'))['sample_count'] is not None

    registry_database(scenario)


def test_the_runs_behind_a_held_gate_wait_longer_each_time_and_work_never_waits(registry_database):  # noqa: F811
    async def ended(database, when):
        """The last run's end moved to `when` seconds from now."""
        await database.execute(
            """UPDATE jobs SET finished_at = clock_timestamp() + $1::float8 * interval '1 second' WHERE id = (
                   SELECT id FROM jobs WHERE dataset_id = 1 ORDER BY created_at DESC, id DESC LIMIT 1)""",
            when,
        )

    async def scenario(database):
        ids = await counted(database)
        await database.execute("DELETE FROM dataset_field_stats WHERE field_name = 'tags'")
        async with gate_held(database):
            for wait in (2, 4, 8, 16, 32, 64, 120, 120):
                await run(database)
                assert await last_wait(database) == wait
                await ended(database, 3600)
                assert not await scheduled(database)
                await ended(database, -wait)
                assert len(await scheduled(database)) == 1
            await run(database)
            await ended(database, 3600)
            assert not await scheduled(database)
            await edit(ids[0], metadata={'color': 'blue'})
            assert len(await scheduled(database)) == 1, 'work to be counted waited for the gate'
            await run(database)
            assert (await kept(database, 'color'))['unique_values'] == ['blue', 'red']
            # A run stopped midway may have work of its own to do again: the next one comes at once.
            await ended(database, 3600)
            await job_queue.cancel_job(database.pool, (await statistics.request_refresh(database.pool, 1))['id'])
            assert len(await scheduled(database)) == 1
        await run(database)
        assert await last_wait(database) is None and not await scheduled(database)
        await database.execute("DELETE FROM dataset_field_stats WHERE field_name = 'tags'")
        async with gate_held(database):
            await run(database)
            assert await last_wait(database) == 2  # from the start again

    registry_database(scenario)


def test_a_run_waits_a_moment_for_the_row_a_writer_holds(registry_database):  # noqa: F811
    async def scenario(database):
        await counted(database)
        await empty_value_rows(database, 1, ['tags'])
        field = await statistics_measure.aggregate_field(database.pool, 1, 'tags')
        async with database.pool.acquire() as writer, database.pool.acquire() as counter:
            transaction = writer.transaction()
            await transaction.start()
            await writer.execute("UPDATE dataset_field_stats SET values_complete = FALSE WHERE field_name = 'tags'")
            publishing = asyncio.create_task(publish(counter, field))
            await seen_waiting(database, counter, writer, publishing)
            await transaction.commit()
            assert await asyncio.wait_for(publishing, CEILING) is True
        assert (await kept(database, 'tags'))['values_complete'] is True

    registry_database(scenario)


async def publish(connection, field):
    async with connection.transaction():
        return await statistics._publish_field(connection, 1, field)


async def seen_waiting(database, waiter, holder, task):
    """Until `waiter`'s session waits for a lock `holder`'s has."""
    end = time.monotonic() + CEILING
    waits = 'SELECT $2::int = ANY(pg_blocking_pids($1::int))'
    while not await database.fetchval(waits, waiter.get_server_pid(), holder.get_server_pid()):
        assert not task.done() and time.monotonic() < end, 'the run never came to the writer (a ceiling)'
        await asyncio.sleep(0.01)


def test_a_run_only_adds_a_row_it_found_missing(registry_database):  # noqa: F811
    """A row added by a session that takes no gate, seen by the run's insert alone: the row stays its writer's."""

    async def scenario(database):
        await upload({'filepath': 'one.jpg', 'tags': ['day']})
        field = await statistics_measure.aggregate_field(database.pool, 1, 'tags')
        async with database.pool.acquire() as writer, database.pool.acquire() as counter:
            transaction = writer.transaction()
            await transaction.start()
            await writer.execute(
                'INSERT INTO dataset_field_stats (dataset_id, field_name, field_type, sample_count, unique_values) '
                "VALUES (1, 'tags', 'enum', NULL, ARRAY['theirs'])",
            )
            publishing = asyncio.create_task(publish(counter, field))
            await seen_waiting(database, counter, writer, publishing)
            await transaction.commit()
            assert await asyncio.wait_for(publishing, CEILING) is False
        assert (await kept(database, 'tags'))['unique_values'] == ['theirs']

    registry_database(scenario)


@pytest.mark.parametrize('row', ['made by the edit', 'missing'])
def test_a_number_first_written_by_an_edit_is_counted_though_the_gate_is_busy(registry_database, row):  # noqa: F811
    async def scenario(database):
        ids = await counted(database)
        await edit(ids[0], metadata={'fresh': 3})
        if row == 'missing':  # as a mirror's sync leaves a new field, which makes no row
            await database.execute("DELETE FROM dataset_field_stats WHERE field_name = 'fresh'")
        async with gate_held(database):
            await run(database)
            fields = {entry['name']: entry for entry in await datasets._get_dataset_field_stats_impl(1, None)}
            fresh = fields['fresh']
            assert (fresh['stats_pending'], fresh['min'], fresh['max']) == (False, 3, 3)
            assert fresh['values_complete'] is False and fresh['sample_count'] is None
            with patch.object(sampling, 'db', database):
                offered = {entry['name']: entry['description'] for entry in await sampling.get_available_fields(1)}
            assert (offered['fresh'], offered['score']) == ('Numeric metadata', 'Numeric metadata (2 samples)')
            # The assistant calls the waiting field not up to date, and no other for it.
            is_stale = await statistics.stale_fields(database, 1)
            assert (is_stale('fresh'), is_stale('score'), is_stale('boxes.label')) == (True, False, False)
        await run(database)
        counted_now = await kept(database, 'fresh')
        assert (counted_now['sample_count'], counted_now['values_complete']) == (1, True)
        assert not (await statistics.stale_fields(database, 1))('fresh')

    registry_database(scenario)


# --- A dataset's first rows ---


def test_a_dataset_made_by_its_route_says_its_first_upload_whole_at_once(registry_database):  # noqa: F811
    """With no statistics run and the gate busy: the first upload joins its values to the rows made with the dataset."""

    async def scenario(database):
        await database.execute("SELECT setval(pg_get_serial_sequence('datasets', 'id'), 10)")  # past the fixture's own
        made = (await datasets.create_dataset(datasets.DatasetCreate(name='made by its route'), USER))['id']
        rows = await database.fetch('SELECT * FROM dataset_field_stats WHERE dataset_id = $1', made)
        assert {row['field_name'] for row in rows} == {'tags', 'media_type', *label_fields.DISCOVERY_TYPES}
        for row in rows:
            assert (row['unique_values'], row['values_complete'], row['sample_count']) == ([], True, 0), dict(row)
            assert row['last_updated'] is not None
        async with database.pool.acquire() as connection, connection.transaction():
            await lock_field_lifecycle(connection, made)
            sample = newcomer()
            sample.pop('array_fields')
            await datasets.add_samples(made, {'samples': [sample]}, user=USER)
            with statements() as sent:
                fields = {entry['name']: entry for entry in await datasets._get_dataset_field_stats_impl(made, None)}
            assert not [text for text in sent if 'jsonb_each' in text], 'the page looked for overlays itself'
            for name, values in (('tags', ['night']), ('media_type', ['video']), ('boxes.label', ['truck'])):
                assert (fields[name]['values'], fields[name]['values_complete']) == (values, True), name
            assert fields['boxes']['type'] == 'detections'

    registry_database(scenario)


# --- The overlay records ---


def test_a_page_keeps_a_record_whole_with_what_was_written_while_it_looked(registry_database):  # noqa: F811
    async def scenario(database):
        await list_field()

        async def counted_meanwhile():
            """The write counted by a run too, so that no change waits any more; the run's own record taken away."""
            await upload(newcomer())
            await run(database)
            await database.execute('DELETE FROM dataset_field_stats WHERE field_name = $1', RECORD)

        for meanwhile in (lambda: upload(newcomer()), counted_meanwhile):
            await database.execute('DELETE FROM samples; DELETE FROM dataset_field_stats')
            await run(database)
            await database.execute('DELETE FROM dataset_field_stats')
            keeping = once_before(
                label_fields,
                '_keep_record',
                meanwhile,
                lambda connection, dataset_id, cache, *rest: cache == RECORD,
            )
            with keeping:
                assert await label_fields.discover_fields(database.pool, 1, RECORD) == ['boxes']
            assert (await kept(database, RECORD))['unique_values'] == ['boxes']

    registry_database(scenario)


def test_a_record_too_long_to_complete_is_left_to_the_next_run(registry_database):  # noqa: F811
    """More changed since than can be read while the gate is held: a page and a run alike keep no record, their
    transactions go on, and the next run makes it."""

    async def scenario(database):
        await list_field()
        scan = label_fields._shape_scan

        def slow(cache, *source):
            if not source:
                return scan(cache)
            return (
                "SELECT 'x' AS field FROM pg_sleep(60) "
                'WHERE $1::int IS NOT NULL AND $2::text[] IS NOT NULL AND $3::bigint[] IS NOT NULL'
            )

        with patch.object(label_fields, '_shape_scan', slow), patch.object(field_registry, 'QUEUE_LOOK_SECONDS', 0.05):
            with once_before(label_fields, '_keep_record', lambda: upload(newcomer('a.jpg'))):
                assert await label_fields.discover_fields(database.pool, 1, RECORD) == []
            assert await kept(database, RECORD) is None
            with once_measured('__classification_fields__', lambda: upload(newcomer())):
                await run(database)
            assert await kept(database, RECORD) is None
        await run(database)
        assert (await kept(database, RECORD))['unique_values'] == ['boxes']

    registry_database(scenario)


def test_an_upload_between_a_runs_measurement_and_the_record_is_in_it(registry_database):  # noqa: F811
    """The first overlay of a dataset arrives after a run measured the samples: the record the run makes has it, or an
    opened page would show the boxes as a plain list."""

    async def scenario(database):
        await list_field()
        with once_measured('__classification_fields__', lambda: upload(newcomer())):
            await run(database)
        assert (await kept(database, RECORD))['unique_values'] == ['boxes']
        fields = {entry['name']: entry for entry in await datasets._get_dataset_field_stats_impl(1, None)}
        assert fields['boxes']['type'] == 'detections'
        assert fields['boxes.label']['values'] == ['truck']

    registry_database(scenario)


def test_a_label_list_is_told_and_kept_while_the_record_waits_for_the_gate(registry_database):  # noqa: F811
    """With no record of the overlays yet, an edit still tells the label list of its field, and a run that has to leave
    the record does not take the list for a removed field's."""

    async def scenario(database):
        await list_field()
        ids = await upload(image('one.jpg', keywords=['a']), {'filepath': 'two.jpg'})
        assert (await kept(database, 'boxes.label'))['values_complete'] is True
        async with gate_held(database):
            await run(database)
            assert await kept(database, RECORD) is None
            assert (await kept(database, 'boxes.label'))['unique_values'] == ['car']
            await edit(ids[0], metadata={'boxes': [{'label': 'truck', **BOX}]})
            assert (await kept(database, 'boxes.label'))['values_complete'] is False
        await run(database)
        assert await shown('boxes.label') == (['truck'], True)

    registry_database(scenario)


# --- What does not change ---


def test_no_statement_more_but_in_a_new_datasets_first_run(registry_database):  # noqa: F811
    """The statements of an upload, of an opened page and of a run on a dataset that is counted, none of which asks for
    the gate alone; a new dataset's first run asks once for each list it makes, and looks again where the row was
    missing."""

    async def scenario(database):
        costs = {}

        async def count(what, do):
            with statements() as sent:
                await do()
            costs[what] = (len(sent), sum(bool(re.search(r'pg_try_advisory_xact_lock\(', text)) for text in sent))

        await count(
            'first upload',
            lambda: upload({'filepath': 'n.jpg', 'tags': ['day'], 'metadata': {'color': 'red'}}),
        )
        await count('first run', lambda: run(database))
        await database.execute('DELETE FROM samples')
        await run(database)
        ids = await counted(database)
        await count('later upload', lambda: upload(image('three.jpg', score=5)))
        await count('page', lambda: datasets._get_dataset_field_stats_impl(1, None))
        await run(database)
        await edit(ids[0], metadata={'color': 'red'})
        await count('later run', lambda: run(database))
        print('statements, and tries for the gate alone:', costs)
        assert [(await kept(database, name))['values_complete'] for name in LISTS] == [True] * len(LISTS)
        rows = await database.fetchval('SELECT count(*) FROM dataset_field_stats WHERE dataset_id = 1')
        assert {what: tries for what, (_, tries) in costs.items() if what != 'first run'} == {
            'first upload': 0,
            'later upload': 0,
            'page': 0,
            'later run': 0,
        }
        assert 0 < costs['first run'][1] <= rows

    registry_database(scenario)
