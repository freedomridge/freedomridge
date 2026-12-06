"""A type change by hand (rule 1.12): it converts what rule 1.2 converts, refuses otherwise (422 type_change_refused,
nothing changed), and with more values to convert than the request takes it is a job that converts first and changes
the field's record last. The job is walked a step at a time here, as the runner walks it, so each state between two
batches is looked at: it fits, the field takes no write but the job's, the dataset's other fields go on."""

import os

import pytest
from fastapi import HTTPException

from backend import field_types, index_jobs, job_queue, job_wait, list_fields
from backend.api_errors import CodedHTTPException
from backend.routers import datasets, quality
from backend.tests import test_field_registry_postgres

registry_database = test_field_registry_postgres.registry_database
ingest, USER = test_field_registry_postgres.ingest, test_field_registry_postgres.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)


async def change(field, to):
    return await datasets.set_field_type(1, field, datasets.SetFieldTypeRequest(field_type=to), USER)


async def refused(call, status=422):
    with pytest.raises(CodedHTTPException) as error:
        await call
    assert error.value.status_code == status
    return error.value


async def held(database, field):
    rows = await database.fetch(
        'SELECT (metadata -> $1)::text AS value FROM samples WHERE dataset_id = 1 AND metadata ? $1 ORDER BY id',
        field,
    )
    return [row['value'] for row in rows]


async def field_type(database, field):
    return await database.fetchval(
        'SELECT field_type FROM dataset_fields WHERE dataset_id = 1 AND field_name = $1',
        field,
    )


def test_text_to_number_converts_the_texts_that_convert_and_number_to_text_rewrites_nothing(registry_database):
    async def scenario(database):
        await ingest([{'code': '4'}, {'code': '4.50'}, {'code': 7}, {'code': None}, {}])
        assert await field_type(database, 'code') == 'string'
        assert await change('code', 'number') == {
            'status': 'ok',
            'field_name': 'code',
            'field_type': 'number',
            'converted': 2,
        }
        assert await held(database, 'code') == ['4', '4.5', '7', 'null']
        assert await field_type(database, 'code') == 'number'
        assert (await change('code', 'string'))['converted'] == 0
        assert await held(database, 'code') == ['4', '4.5', '7', 'null']
        await ingest([{'flag': 'true'}, {'flag': 'false'}, {'flag': 'yes'}], prefix='b')
        await refused(change('flag', 'boolean'))
        await database.execute("UPDATE samples SET metadata = metadata - 'flag' WHERE metadata->>'flag' = 'yes'")
        assert (await change('flag', 'boolean'))['converted'] == 2
        assert await held(database, 'flag') == ['true', 'false']

    registry_database(scenario)


def test_a_value_that_neither_fits_nor_converts_refuses_the_change_and_nothing_changes(registry_database):
    async def scenario(database):
        ids = (await ingest([{'code': '4'}, {'code': 'cheap'}, {'code': 'dear'}]))['ids']
        error = await refused(change('code', 'number'))
        assert error.code == 'type_change_refused'
        assert error.body == {
            'field': 'code',
            'from': 'string',
            'to': 'number',
            'count': 2,
            'sample': {'id': ids[1], 'filepath': 'sample-1.jpg'},
        }
        assert 'cheap' not in error.detail, 'no stored value is shown'
        assert await held(database, 'code') == ['"4"', '"cheap"', '"dear"']
        assert await field_type(database, 'code') == 'string'

    registry_database(scenario)


def test_list_to_text_passes_only_where_no_list_is_stored_and_to_unknown_only_where_no_value_is(registry_database):
    async def scenario(database):
        ids = (await ingest([{'captions': ['a']}, {'captions': ['b']}]))['ids']
        await database.execute(
            """UPDATE samples SET metadata = jsonb_set(metadata, '{captions}', '"a dog"') WHERE id = $1""",
            ids[1],
        )
        error = await refused(change('captions', 'string'))
        assert (error.body['count'], error.body['sample']['id']) == (1, ids[0])
        await database.execute("""UPDATE samples SET metadata = jsonb_set(metadata, '{captions}', '"a cat"')""")
        assert (await change('captions', 'string'))['converted'] == 0
        error = await refused(change('captions', 'unknown'))
        assert (error.code, error.body['count']) == ('type_change_refused', 2)
        assert 'clear the field' in error.detail
        await database.execute("UPDATE samples SET metadata = jsonb_set(metadata, '{captions}', 'null')")
        assert (await change('captions', 'unknown'))['field_type'] == 'unknown'

    registry_database(scenario)


def test_a_promoted_field_is_still_refused(registry_database):
    async def scenario(database):
        await ingest([{'code': '4'}])
        await database.execute("UPDATE dataset_fields SET is_promoted = TRUE WHERE field_name = 'code'")
        with pytest.raises(HTTPException) as error:
            await change('code', 'number')
        assert error.value.status_code == 409 and 'index' in error.value.detail

    registry_database(scenario)


async def step_once(database, job_id):
    """One step of the job, as the runner takes it: the step, then its publish and its checkpoint in one transaction.
    Between steps it waits queued, as a job the runner gave back does."""
    columns, table = job_queue.JOB_COLUMNS, job_queue.JOB_TABLE
    job = dict(await database.fetchrow(f'SELECT {columns} FROM {table} WHERE jobs.id = $1', job_id))
    result = await field_types.handler(database.pool)(job)
    async with database.pool.acquire() as connection, connection.transaction():
        if result.publish is not None:
            await result.publish(connection)
        await connection.execute(
            """UPDATE jobs SET checkpoint = $2, state = CASE WHEN $3 THEN 'succeeded' ELSE 'queued' END,
                   progress_done = COALESCE($4, progress_done), progress_total = COALESCE($5, progress_total),
                   message = COALESCE($6, message), result = COALESCE($7, result),
                   started_at = COALESCE(started_at, now())
               WHERE id = $1""",
            job_id,
            result.checkpoint,
            result.finished,
            result.done,
            result.total,
            result.message,
            result.result,
        )
    return result


async def submitted(database, monkeypatch, values):
    """A text field of these values, and its change to number made a job (the dataset larger than the request takes):
    a batch of two ids at a time."""
    monkeypatch.setattr(list_fields, 'INLINE_SAMPLES', 1)
    monkeypatch.setattr(field_types, 'STEP_IDS', 2)
    monkeypatch.setattr(job_wait, 'ANSWER_SECONDS', 0)
    await ingest([{'code': value, 'other': index} for index, value in enumerate(values)])
    answer = await change('code', 'number')
    assert answer.status_code == 202
    return await database.fetchval('SELECT id FROM jobs WHERE kind = $1', field_types.KIND)


def test_a_converting_change_fits_at_every_step_and_is_the_fields_only_writer_until_it_ends(
    registry_database,
    monkeypatch,
):
    async def scenario(database):
        job_id = await submitted(database, monkeypatch, ['1', '2', '3', '4', '5'])
        await step_once(database, job_id)  # the walk's bounds
        sample = await database.fetchval('SELECT min(id) FROM samples')
        # (review 10, N1) The rebuild queue parks a field build of the dataset as require_no_pending_bulk refuses one.
        fields_held = f"SELECT {index_jobs._FIELDS_HELD.format(dataset='1')}"
        assert await database.fetchval(fields_held) is True
        while (await step_once(database, job_id)).finished is False:
            # Between two batches: the record still says text, and a text field takes every value, number or text.
            assert await field_type(database, 'code') == 'string'
            assert set(await held(database, 'code')) <= {'"1"', '"2"', '"3"', '"4"', '"5"', '1', '2', '3', '4', '5'}
            busy = await refused(ingest([{'code': '9'}], prefix='late'), 409)
            assert busy.code == 'field_type_changing'
            assert busy.headers['Retry-After'] and busy.headers['X-Job-End-Seconds']
            await refused(
                datasets.update_sample(1, sample, datasets.SampleUpdate(metadata={'code': 9}), USER),
                409,
            )
            set_job = datasets.BulkSetRequest(sample_ids=[sample], metadata={'code': 9}, background=True)
            await refused(datasets.bulk_set_metadata(1, set_job, USER), 409)
            await refused(datasets.rename_field(1, 'code', datasets.FieldRenameRequest(new_name='c2'), USER), 409)
            await refused(datasets.clear_field(1, 'code', USER), 409)
            # (review 10, B2) duplicate grouping writes its group ids into the field it names, the score routes
            # into theirs: refused too (the score routes read the field's type through declared_types).
            await database.execute("INSERT INTO quality_dup_pairs (token, a, b) VALUES ('t', $1, $1 + 1)", sample)
            dups = quality.DuplicatesFinalizeRequest(token='t', group_field='code')
            await refused(quality.duplicates_finalize(1, dups, USER), 409)
            score = quality.NormalizeRequest(metadata_field='code', lo=0, span=1)
            await refused(quality.normalize(1, score, USER), 409)
            with pytest.raises(HTTPException) as blocked:
                await change('other', 'string')
            assert blocked.value.status_code == 409 and 'changing type' in blocked.value.detail
            # The dataset's other fields go on.
            await datasets.update_sample(1, sample, datasets.SampleUpdate(metadata={'other': 100}), USER)
        assert await field_type(database, 'code') == 'number'
        assert await held(database, 'code') == ['1', '2', '3', '4', '5']
        assert await database.fetchval(fields_held) is False
        job = await database.fetchrow('SELECT state, result FROM jobs WHERE id = $1', job_id)
        assert (job['state'], job['result']['converted']) == ('succeeded', 5)
        await ingest([{'code': 9}], prefix='after')  # written again once it ends

    registry_database(scenario)


def test_a_stopped_change_leaves_a_text_field_that_is_right_holds_nothing_and_is_never_resumed(
    registry_database,
    monkeypatch,
):
    async def scenario(database):
        job_id = await submitted(database, monkeypatch, ['1', None, '3', '4', '5'])
        await step_once(database, job_id)
        await step_once(database, job_id)  # one batch of two ids, one value converted
        await database.execute("UPDATE jobs SET state = 'cancelled' WHERE id = $1", job_id)
        assert await field_type(database, 'code') == 'string'
        assert await held(database, 'code') == ['1', 'null', '"3"', '"4"', '"5"']
        # (review 10, N2) Its progress is the ids walked, the work; its message says how many values it converted.
        progress = await database.fetchrow(
            'SELECT progress_done, progress_total, message FROM jobs WHERE id = $1',
            job_id,
        )
        assert (progress['progress_done'], progress['progress_total']) == (2, 5)
        assert '1 values converted' in progress['message']
        # Over: it holds the field no longer, and a text field takes a text again.
        await ingest([{'code': 'cheap'}], prefix='gap')
        from backend import bulk_jobs

        with pytest.raises(HTTPException) as resumed:  # only a bulk mutation is resumed (the resume route's check)
            await bulk_jobs.resume(database.pool, job_id)
        assert resumed.value.status_code == 400
        # Asked again, it is judged afresh: the text written in the gap refuses it.
        error = await refused(change('code', 'number'))
        assert error.body['count'] == 1

    registry_database(scenario)


def test_a_converting_change_runs_in_the_request_up_to_the_inline_bound_and_as_a_job_past_it(
    registry_database,
    monkeypatch,
):
    """list_fields.INLINE_SAMPLES samples or fewer: in the request; one more, a job. A change with nothing to convert
    stays in the request whatever the dataset's size."""

    async def scenario(database):
        monkeypatch.setattr(list_fields, 'INLINE_SAMPLES', 3)
        monkeypatch.setattr(job_wait, 'ANSWER_SECONDS', 0)
        await ingest([{'code': str(n)} for n in range(3)], dataset_id=1, prefix='small')
        await ingest([{'code': str(n), 'n': n} for n in range(4)], dataset_id=2, prefix='large')
        assert (await change('code', 'number'))['converted'] == 3
        request = datasets.SetFieldTypeRequest
        assert (await datasets.set_field_type(2, 'n', request(field_type='string'), USER))['converted'] == 0
        answer = await datasets.set_field_type(2, 'code', request(field_type='number'), USER)
        assert answer.status_code == 202
        assert await database.fetchval('SELECT count(*) FROM jobs WHERE kind = $1', field_types.KIND) == 1

    registry_database(scenario)


def test_a_rebuild_parked_behind_a_type_change_waits_for_it_to_finish_or_be_cancelled(registry_database, monkeypatch):
    """The rebuild queue parks a field build of the dataset while a type change converts (review 10, N1), and says
    what it waits for: a type change is no bulk job, and is cancelled, never discarded."""

    async def scenario(database):
        from backend.tests.test_field_index_rebuilds import queue_field

        await ingest([{'captured': '2026-01-01'}], prefix='dated')
        job_id = await submitted(database, monkeypatch, ['1', '2', '3'])
        await queue_field(database, (1, 'captured'))
        assert await index_jobs.queue_rebuilds(database.pool) == 1
        error = await database.fetchval(
            "SELECT error FROM jobs WHERE kind = $1 AND dataset_id = 1 AND available_at > now() + interval '12 hours'",
            index_jobs.FIELD_KIND,
        )
        assert error['code'] == 'fields_held'
        assert error['message'] == f'Waiting for the type change job {job_id} on this dataset to finish or be cancelled'

    registry_database(scenario)
