"""A write keeps a field's type, at the code's level against PostgreSQL: the race of two first writes of one field run
on cue with one transaction held open, the join of a write's values with a number field's kept list against planted
lists, the refresh's list, a value sent back as stored where an update reads the stored rows, and the bulk job's
request (judged, and its new field typed, when it is asked for)."""

import asyncio

import pytest
from fastapi import HTTPException

from backend.api_errors import CodedHTTPException
from backend.field_registry import register_fields
from backend.routers import datasets
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.statistics_helpers import run_refresh
from backend.tests.test_bulk_jobs import claim, finish, step, submitted

registry_database, pytestmark, USER = (
    registry_helpers.registry_database,
    registry_helpers.pytestmark,
    registry_helpers.USER,
)


async def write(items, on_duplicate='error'):
    return await datasets.add_samples(
        1,
        {
            'samples': [{'filepath': filepath, 'metadata': metadata} for filepath, metadata in items.items()],
            'on_duplicate': on_duplicate,
        },
        user=USER,
    )


async def refused(call, status=422):
    with pytest.raises(CodedHTTPException) as error:
        await call
    assert error.value.status_code == status
    return error.value


async def stored(database, filepath, field):
    return tuple(
        await database.fetchrow(
            'SELECT jsonb_typeof(metadata->$2) AS kind, (metadata->$2)::text AS text FROM samples '
            'WHERE dataset_id = 1 AND filepath = $1',
            filepath,
            field,
        ),
    )


async def held_first_write(database, ready, release):
    """Request A: gives `price` the type number and keeps its transaction open until released."""
    async with database.pool.acquire() as connection, connection.transaction():
        await register_fields(connection, 1, [{'price': 1}])
        ready.set()
        await release.wait()


async def race(database, value):
    """Request B writes `price` while A's registration is not committed: it waits for A, then meets A's type."""
    await write({'seed.jpg': {'other': 1}})
    ready, release = asyncio.Event(), asyncio.Event()
    holder = asyncio.create_task(held_first_write(database, ready, release))
    await ready.wait()
    second = asyncio.create_task(write({'b.jpg': {'price': value}}))
    await asyncio.sleep(0.5)
    assert not second.done(), 'B waits on the registration A has not committed'
    release.set()
    await holder
    return await refused(second, 409)


def test_two_first_writes_at_once_a_text_gets_the_409_then_the_422(registry_database):
    async def scenario(database):
        error = await race(database, 'cheap')
        assert (error.code, error.headers) == ('field_type_just_set', {'Retry-After': '1'})
        assert await database.fetchval("SELECT count(*) FROM samples WHERE filepath = 'b.jpg'") == 0
        assert await database.fetchval("SELECT field_type FROM dataset_fields WHERE field_name = 'price'") == 'number'
        # The retry meets a field with a type and is judged by it.
        error = await refused(write({'b.jpg': {'price': 'cheap'}}))
        assert error.code == 'value_does_not_fit' and error.body['fields'][0]['type'] == 'number'
        assert await database.fetchval("SELECT count(*) FROM samples WHERE filepath = 'b.jpg'") == 0

    registry_database(scenario)


def test_two_first_writes_at_once_a_number_text_gets_the_409_then_is_stored_as_the_number(registry_database):
    async def scenario(database):
        error = await race(database, '4')
        assert error.code == 'field_type_just_set'
        assert await database.fetchval("SELECT count(*) FROM samples WHERE filepath = 'b.jpg'") == 0
        await write({'b.jpg': {'price': '4'}})
        assert await stored(database, 'b.jpg', 'price') == ('number', '4')

    registry_database(scenario)


async def kept_list(database, field='license'):
    return await database.fetchval(
        'SELECT unique_values FROM dataset_field_stats WHERE dataset_id = 1 AND field_name = $1',
        field,
    )


def test_the_join_with_a_number_fields_kept_list_never_casts_a_kept_item(registry_database):
    async def scenario(database):
        await write({'a.jpg': {'license': 1}, 'b.jpg': {'license': 2}})
        # As an older refresh and the older join left lists: a text, one item that is itself JSON text (each write
        # unwrapped it once), and texts that are no JSON number.
        await database.execute(
            "UPDATE dataset_field_stats SET unique_values = ARRAY['1', '2', 'CC BY 2.0', '\"CC\"', 'NaN', '1e3'], "
            "values_complete = TRUE WHERE dataset_id = 1 AND field_name = 'license'",
        )
        await write({'c.jpg': {'license': 3}})
        assert await kept_list(database) == ['1', '2', '3']
        await write({'c.jpg': {'license': 1e20}, 'd.jpg': {'license': 4.5}}, 'update')
        assert await kept_list(database) == ['1', '100000000000000000000', '2', '3', '4.5']
        # A converted text is listed as the number it became.
        await write({'e.jpg': {'license': '4.50'}})
        assert '4.5' in await kept_list(database) and await stored(database, 'e.jpg', 'license') == ('number', '4.5')

    registry_database(scenario)


def test_a_refresh_lists_a_number_fields_numbers_only(registry_database):
    async def scenario(database):
        await write({f's{index}.jpg': {'license': index} for index in range(1, 6)})
        # Texts stored in the number field as the release before let them be (planted by SQL).
        for filepath, text in (('s3.jpg', '4'), ('s4.jpg', '07'), ('s5.jpg', 'CC BY 2.0')):
            await database.execute(
                'UPDATE samples SET metadata = $2 WHERE dataset_id = 1 AND filepath = $1',
                filepath,
                {'license': text},
            )
        await run_refresh(database, 1)
        assert await kept_list(database) == ['1', '2']
        await write({'s6.jpg': {'license': 3}})
        assert await kept_list(database) == ['1', '2', '3']
        await run_refresh(database, 1, force=True)
        assert await kept_list(database) == ['1', '2', '3']

    registry_database(scenario)


def test_an_update_sending_a_stored_value_back_is_not_judged_for_it(registry_database):
    async def scenario(database):
        await write({'a.jpg': {'license': 1, 'n': 5}, 'b.jpg': {'license': 2, 'n': 6}})
        await database.execute(
            "UPDATE samples SET metadata = $1 WHERE dataset_id = 1 AND filepath = 'a.jpg'",
            {'license': 'CC BY 2.0', 'n': '4'},
        )
        await run_refresh(database, 1)
        # The whole sample sent back with a key added: it passes, and what does not fit stays as it is stored.
        await write({'a.jpg': {'license': 'CC BY 2.0', 'n': '4', 'note': 'x'}}, 'update')
        assert await stored(database, 'a.jpg', 'license') == ('string', '"CC BY 2.0"')
        assert await stored(database, 'a.jpg', 'n') == ('string', '"4"')
        assert await stored(database, 'a.jpg', 'note') == ('string', '"x"')
        # Another value is judged: a text that converts is stored as its number, one that doesn't refuses all.
        await write({'a.jpg': {'license': 'CC BY 2.0', 'n': '7'}}, 'update')
        assert await stored(database, 'a.jpg', 'n') == ('number', '7')
        error = await refused(write({'a.jpg': {'license': 'CC BY 4.0'}, 'b.jpg': {'license': 3}}, 'update'))
        assert error.body['fields'] == [
            {'field': 'license', 'type': 'number', 'count': 1, 'sample': {'filepath': 'a.jpg'}, 'value': 'CC BY 4.0'},
        ]
        assert await stored(database, 'b.jpg', 'license') == ('number', '2')
        # A sample new to the dataset gets nothing from the stored rows of another.
        await refused(write({'c.jpg': {'license': 'CC BY 2.0'}}, 'update'))
        # A filepath sent twice: the later copy is kept and judged, the dropped one is not.
        twice = [
            {'filepath': 'b.jpg', 'metadata': {'license': 'cheap'}},
            {'filepath': 'b.jpg', 'metadata': {'license': 5}},
        ]
        await datasets.add_samples(1, {'samples': twice, 'on_duplicate': 'update'}, user=USER)
        assert await stored(database, 'b.jpg', 'license') == ('number', '5')

    registry_database(scenario)


def test_a_skipped_duplicate_is_not_judged(registry_database):
    async def scenario(database):
        await write({'a.jpg': {'n': 1}})
        answer = await write({'a.jpg': {'n': 'cheap'}, 'b.jpg': {'n': '2'}}, 'skip')
        assert answer['skipped'] == 1
        assert await stored(database, 'b.jpg', 'n') == ('number', '2')
        await refused(write({'a.jpg': {'n': 'cheap'}, 'c.jpg': {'n': 'dear'}}, 'skip'))
        assert await database.fetchval("SELECT count(*) FROM samples WHERE filepath = 'c.jpg'") == 0

    registry_database(scenario)


def test_a_set_job_is_judged_and_types_its_new_field_when_it_is_asked_for(registry_database):
    async def scenario(database):
        await write({f's{index}.jpg': {'n': index} for index in range(1, 5)})
        jobs = 'SELECT count(*) FROM jobs'
        # One value set on the samples a filter finds: no count, no sample; no job is made.
        request = datasets.BulkSetRequest(
            filters={'logic': 'AND', 'filters': [{'field': 'n', 'operator': '>=', 'value': 2}]},
            metadata={'n': 'cheap'},
        )
        error = await refused(datasets.bulk_set_metadata(1, request, USER))
        assert error.body['fields'] == [{'field': 'n', 'type': 'number', 'value': 'cheap'}]
        assert await database.fetchval(jobs) == 0
        # On samples named by id, in the request or as a job: counted once a sample named.
        ids = [row['id'] for row in await database.fetch('SELECT id FROM samples WHERE dataset_id = 1 ORDER BY id')]
        for background in (False, True):
            named = datasets.BulkSetRequest(
                sample_ids=[ids[1], ids[0], ids[1]],
                metadata={'n': 'cheap'},
                background=background,
            )
            error = await refused(datasets.bulk_set_metadata(1, named, USER))
            assert error.body['fields'] == [
                {'field': 'n', 'type': 'number', 'count': 2, 'sample': {'id': ids[1]}, 'value': 'cheap'},
            ]
        assert await database.fetchval(jobs) == 0
        # Per sample: a text that converts is staged as its number, and a field new to the dataset is given its
        # type by the request, before any unit runs.
        updates = [{'sample_id': sample_id, 'metadata': {'n': '7', 'grade': 'B'}} for sample_id in ids]
        submitted(
            await datasets.bulk_set_metadata(1, datasets.BulkSetRequest(updates=updates, background=True), USER),
        )
        assert await database.fetchval("SELECT field_type FROM dataset_fields WHERE field_name = 'grade'") == 'string'
        assert await database.fetchval("SELECT DISTINCT patch->>'n' FROM bulk_job_targets") == '7'
        assert await database.fetchval("SELECT DISTINCT jsonb_typeof(patch->'n') FROM bulk_job_targets") == 'number'
        await finish(database)
        assert await stored(database, 's1.jpg', 'n') == ('number', '7')

    registry_database(scenario)


def test_a_rename_or_clone_with_overwrite_is_refused_when_a_kept_value_does_not_fit(registry_database):
    async def scenario(database):
        await write({'a.jpg': {'src': 1, 'when': '2026-01-01'}, 'b.jpg': {'dst': 'abc', 'then': '2026-02-01'}})
        b = await database.fetchval("SELECT id FROM samples WHERE filepath = 'b.jpg'")
        overwrite = datasets.FieldRenameRequest(new_name='dst', overwrite=True)
        for call in (
            datasets.rename_field(1, 'src', overwrite, user=USER),
            datasets.clone_field(1, 'src', overwrite, user=USER),
            datasets.rename_field(1, 'src', overwrite.model_copy(update={'background': True}), user=USER),
        ):
            error = await refused(call)
            assert (error.code, error.body) == (
                'overwrite_does_not_fit',
                {'field': 'dst', 'type': 'number', 'count': 1, 'sample': {'id': b, 'filepath': 'b.jpg'}},
            )
            assert 'abc' not in error.detail and 'overwrite' in error.detail
        assert await database.fetchval('SELECT count(*) FROM jobs') == 0
        assert await stored(database, 'a.jpg', 'src') == ('number', '1')
        # A kept text the database reads as an instant but the write's own rule doesn't (an offset across year 1).
        await database.execute(
            "UPDATE samples SET metadata = metadata || $1 WHERE dataset_id = 1 AND filepath = 'b.jpg'",
            {'then': '0001-01-01T00:00+01:00'},
        )
        error = await refused(
            datasets.rename_field(1, 'when', datasets.FieldRenameRequest(new_name='then', overwrite=True), user=USER),
        )
        assert error.body['type'] == 'datetime' and error.body['count'] == 1
        # Every kept value fits: as before.
        await database.execute(
            "UPDATE samples SET metadata = metadata || $1 WHERE dataset_id = 1 AND filepath = 'b.jpg'",
            {'then': '2026-03-01T10:00:00Z'},
        )
        await datasets.rename_field(1, 'when', datasets.FieldRenameRequest(new_name='then', overwrite=True), user=USER)
        assert await stored(database, 'b.jpg', 'then') == ('string', '"2026-03-01T10:00:00Z"')

    registry_database(scenario)


def test_a_type_change_by_hand_waits_for_an_unfinished_bulk_job(registry_database):
    async def scenario(database):
        await write({'a.jpg': {'n': 1, 'm': 1}})
        a = await database.fetchval("SELECT id FROM samples WHERE filepath = 'a.jpg'")
        job = submitted(
            await datasets.bulk_set_metadata(
                1,
                datasets.BulkSetRequest(sample_ids=[a], metadata={'m': 2}, background=True),
                USER,
            ),
        )
        change = datasets.SetFieldTypeRequest(field_type='string')
        with pytest.raises(HTTPException) as blocked:
            await datasets.set_field_type(1, 'n', change, user=USER)
        assert blocked.value.status_code == 409 and 'Unfinished bulk jobs block this operation' in blocked.value.detail
        await database.execute(
            "UPDATE jobs SET state = 'cancelled', result = '{\"discarded\": {}}'::jsonb WHERE id = $1",
            job,
        )
        await datasets.set_field_type(1, 'n', change, user=USER)
        assert await database.fetchval("SELECT field_type FROM dataset_fields WHERE field_name = 'n'") == 'string'

    registry_database(scenario)


def test_a_request_is_judged_before_its_rows_meet_a_number_fields_index(registry_database):
    """Under every on_duplicate the judge comes before the insert, so a number field's index (a promoted field's, made
    here by hand) never meets a value refused or converted; a duplicate error or skip doesn't write isn't judged."""

    async def scenario(database):
        await write({'a.jpg': {'n': 1}})
        await database.execute(
            "CREATE INDEX write_keeps_type_n ON samples (((metadata->>'n')::float)) WHERE dataset_id = 1",
        )
        for mode in ('error', 'skip', 'update'):
            error = await refused(write({f'{mode}-abc.jpg': {'n': 'abc'}}, mode))
            assert error.code == 'value_does_not_fit' and error.body['fields'][0]['value'] == 'abc', mode
            await write({f'{mode}-4.jpg': {'n': '4'}}, mode)
            assert await stored(database, f'{mode}-4.jpg', 'n') == ('number', '4'), mode
        # a.jpg is a duplicate skip doesn't write: its text isn't judged, and the new sample is written.
        answer = await write({'a.jpg': {'n': 'abc'}, 'c.jpg': {'n': 3}}, 'skip')
        assert answer['skipped'] == 1 and await stored(database, 'a.jpg', 'n') == ('number', '1')
        assert await stored(database, 'c.jpg', 'n') == ('number', '3')

    registry_database(scenario)


def test_a_sample_read_as_stored_and_written_after_all_refuses_the_request(registry_database, monkeypatch):
    """On cue: the duplicate read before the insert holds no lock, and a bulk delete's unit deletes under the shared
    gate. Between that read and the insert the sample read as stored is deleted (here by SQL, committed): the insert
    writes it, and the look after the insert refuses the request, which rolls back."""

    async def scenario(database):
        import asyncpg

        await write({'x.jpg': {'n': 1}})
        original = asyncpg.Connection.fetchval
        deleted: list[list[str]] = []

        async def read_then_delete(connection, query, *args, **kwargs):
            value = await original(connection, query, *args, **kwargs)
            if 'array_agg(filepath)' in query and not deleted:
                deleted.append(value)
                await database.execute("DELETE FROM samples WHERE dataset_id = 1 AND filepath = 'x.jpg'")
            return value

        monkeypatch.setattr(asyncpg.Connection, 'fetchval', read_then_delete)
        error = await refused(write({'x.jpg': {'n': 'abc'}, 'y.jpg': {'n': 2}}, 'skip'))
        assert deleted == [['x.jpg']], 'the read found x.jpg stored, and the delete ran before the insert'
        assert error.body['fields'] == [
            {'field': 'n', 'type': 'number', 'count': 1, 'sample': {'filepath': 'x.jpg'}, 'value': 'abc'},
        ]
        assert await database.fetchval('SELECT count(*) FROM samples WHERE dataset_id = 1') == 0

    registry_database(scenario)


@pytest.mark.parametrize(
    'legacy, retried',
    [
        ('abc', None),  # a stored misfit: the retry is refused
        ('4', ('number', '4')),  # a conversion undone: the retry stores 4
    ],
)
def test_a_value_sent_back_to_a_sample_deleted_meanwhile_refuses_the_request_with_a_retryable_409(
    registry_database,
    monkeypatch,
    legacy,
    retried,
):
    """Under update, a value sent back as its sample stores it is not judged (sent_back). The read of the stored value
    holds no lock: a delete right after it makes the insert add the sample anew, holding the value unjudged. The
    request then writes nothing and answers a 409 to retry, and the retry is judged as adding a new sample."""

    async def scenario(database):
        import asyncpg

        await write({'x.jpg': {'n': 1}})
        await database.execute(
            "UPDATE samples SET metadata = jsonb_set(metadata, '{n}', to_jsonb($1::text)) WHERE filepath = 'x.jpg'",
            legacy,
        )
        original = asyncpg.Connection.fetch
        deleted: list[list[str]] = []

        async def read_then_delete(connection, query, *args, **kwargs):
            found = await original(connection, query, *args, **kwargs)
            if 'pair(filepath, key)' in query and not deleted:
                deleted.append([row['filepath'] for row in found])
                await database.execute("DELETE FROM samples WHERE dataset_id = 1 AND filepath = 'x.jpg'")
            return found

        monkeypatch.setattr(asyncpg.Connection, 'fetch', read_then_delete)
        sent = {'x.jpg': {'n': legacy}, 'y.jpg': {'n': 2}}
        error = await refused(write(sent, 'update'), 409)
        assert deleted == [['x.jpg']], 'the read found the stored value, and the delete ran before the insert'
        assert error.code == 'sample_deleted_meanwhile' and error.headers == {'Retry-After': '1'}
        assert 'deleted while it was being written' in error.detail and 'Send the request again' in error.detail
        assert await database.fetchval('SELECT count(*) FROM samples WHERE dataset_id = 1') == 0

        if retried is None:
            error = await refused(write(sent, 'update'))
            assert error.body['fields'] == [
                {'field': 'n', 'type': 'number', 'count': 1, 'sample': {'filepath': 'x.jpg'}, 'value': 'abc'},
            ]
        else:
            await write(sent, 'update')
            assert await stored(database, 'x.jpg', 'n') == retried

    registry_database(scenario)


def test_a_field_a_set_job_registered_and_no_sample_holds_is_forgotten_at_its_end_or_discard(registry_database):
    async def scenario(database):
        from backend import bulk_jobs

        await write({'a.jpg': {'n': 1}, 'b.jpg': {'n': 2}})
        a = await database.fetchval("SELECT id FROM samples WHERE filepath = 'a.jpg'")
        registered = "SELECT field_type FROM dataset_fields WHERE dataset_id = 1 AND field_name = $1"
        # A filter that finds no sample: the field is typed when the job is asked for, and forgotten at its end.
        nothing = datasets.BulkSetRequest(
            filters={'logic': 'AND', 'filters': [{'field': 'n', 'operator': '>=', 'value': 100}]},
            metadata={'fresh': 'x'},
        )
        submitted(await datasets.bulk_set_metadata(1, nothing, USER))
        assert await database.fetchval(registered, 'fresh') == 'string'
        assert (await finish(database))['state'] == 'succeeded'
        assert await database.fetchval(registered, 'fresh') is None
        # One that wrote a value keeps its field.
        some = datasets.BulkSetRequest(sample_ids=[a], metadata={'kept': 1}, background=True)
        submitted(await datasets.bulk_set_metadata(1, some, USER))
        await finish(database)
        assert await database.fetchval(registered, 'kept') == 'number'
        # Stopped before any unit and discarded: its field goes too.
        stopped = datasets.BulkSetRequest(sample_ids=[a], metadata={'other': True}, background=True)
        job = submitted(await datasets.bulk_set_metadata(1, stopped, USER))
        assert await database.fetchval(registered, 'other') == 'boolean'
        await database.execute("UPDATE jobs SET state = 'cancelled' WHERE id = $1", job)
        await bulk_jobs.discard(database.pool, job, USER)
        assert await database.fetchval(registered, 'other') is None

    registry_database(scenario)


async def runner(database):
    from backend import bulk_jobs
    from backend.tests.test_job_runner import make_worker

    return await make_worker(
        database,
        {bulk_jobs.KIND: bulk_jobs.handler(database.pool)},
        policies={bulk_jobs.KIND: bulk_jobs.POLICY},
    )


async def run_until_stopped(database, worker, job_id):
    for _ in range(400):
        job = await database.fetchrow('SELECT * FROM jobs WHERE id = $1', job_id)
        if job['state'] not in ('queued', 'running'):
            return job
        if not await worker.run_once():
            await asyncio.sleep(0.05)
    pytest.fail('The bulk job did not stop')


async def refused_resume_and_discard(database, job_id):
    from backend import bulk_jobs

    with pytest.raises(HTTPException) as refused_resume:
        await bulk_jobs.resume(database.pool, job_id)
    assert refused_resume.value.status_code == 409 and 'discard' in refused_resume.value.detail
    assert (await bulk_jobs.discard(database.pool, job_id, USER))['discarded'] is True


def test_a_set_jobs_unit_fails_the_job_when_its_field_was_cleared_and_typed_again(registry_database, monkeypatch):
    async def scenario(database):
        from backend import bulk_jobs

        monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 1)  # a unit a sample
        await write({'a.jpg': {'n': 1}, 'b.jpg': {'n': 2}, 'c.jpg': {'n': 3}})
        ids = [row['id'] for row in await database.fetch('SELECT id FROM samples WHERE dataset_id = 1 ORDER BY id')]
        updates = [{'sample_id': sample_id, 'metadata': {'label': 'x', 'other': 'y'}} for sample_id in ids]
        job = submitted(
            await datasets.bulk_set_metadata(1, datasets.BulkSetRequest(updates=updates, background=True), USER),
        )
        await step(database, await claim(database), release=True)  # the first unit writes a.jpg
        assert await stored(database, 'a.jpg', 'label') == ('string', '"x"')
        # The field is cleared and given another type by another write, while the job is unfinished.
        await datasets.clear_field(1, 'label', user=USER)
        await write({'d.jpg': {'label': 7}})
        stopped = await run_until_stopped(database, await runner(database), job)
        assert stopped['state'] == 'failed', dict(stopped)
        error = stopped['error']
        assert (error['type'], error['code']) == ('TypeChangedMidJob', 'value_does_not_fit'), error
        assert error['fields'] == [
            {'field': 'label', 'type': 'number', 'count': 1, 'sample': {'id': ids[1]}, 'value': 'x'},
        ]
        # The unit rolled back whole; the one before it stays written.
        assert await stored(database, 'b.jpg', 'label') == (None, None)
        assert await stored(database, 'b.jpg', 'other') == (None, None)
        assert await stored(database, 'a.jpg', 'other') == ('string', '"y"')
        await refused_resume_and_discard(database, job)

    registry_database(scenario)


def test_a_set_jobs_unit_fails_the_job_when_its_field_was_pruned_and_typed_again(registry_database):
    async def scenario(database):
        await write({'a.jpg': {'n': 1}, 'b.jpg': {'n': 2}})
        ids = [row['id'] for row in await database.fetch('SELECT id FROM samples WHERE dataset_id = 1 ORDER BY id')]
        job = submitted(
            await datasets.bulk_set_metadata(
                1,
                datasets.BulkSetRequest(sample_ids=ids, metadata={'code': '4'}, background=True),
                USER,
            ),
        )
        assert await database.fetchval("SELECT field_type FROM dataset_fields WHERE field_name = 'code'") == 'string'
        # A key's removal from any sample prunes the field no sample holds yet; another write types it a number.
        update = datasets.SampleUpdate(remove_metadata_keys=['code'])
        await datasets.update_sample(1, ids[0], update, user=USER)
        assert await database.fetchval("SELECT field_type FROM dataset_fields WHERE field_name = 'code'") is None
        await write({'c.jpg': {'code': 9}})
        stopped = await run_until_stopped(database, await runner(database), job)
        assert stopped['state'] == 'failed', dict(stopped)
        # "4" would need converting: nothing is converted in a unit.
        assert stopped['error']['fields'] == [
            {'field': 'code', 'type': 'number', 'count': 2, 'sample': {'id': ids[0]}, 'value': '4'},
        ]
        assert await stored(database, 'a.jpg', 'code') == (None, None)
        await refused_resume_and_discard(database, job)

    registry_database(scenario)


def test_a_rename_or_clone_unit_fails_the_job_when_its_target_lost_its_type(registry_database, monkeypatch):
    async def scenario(database):
        from backend import bulk_jobs

        monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 1)
        await write({'a.jpg': {'src': 1}, 'b.jpg': {'src': 2}})
        worker = await runner(database)
        # A rename's target cleared after its first unit, and nothing more: its record is gone.
        renamed = submitted(
            await datasets.rename_field(1, 'src', datasets.FieldRenameRequest(new_name='dst', background=True), USER),
        )
        await step(database, await claim(database), release=True)
        assert await stored(database, 'a.jpg', 'dst') == ('number', '1')
        await datasets.clear_field(1, 'dst', user=USER)
        stopped = await run_until_stopped(database, worker, renamed)
        assert stopped['state'] == 'failed', dict(stopped)
        error = stopped['error']
        assert {key: error[key] for key in ('type', 'code', 'field', 'given', 'found')} == {
            'type': 'TypeChangedMidJob',
            'code': 'target_type_changed',
            'field': 'dst',
            'given': 'number',
            'found': None,
        }
        assert await stored(database, 'b.jpg', 'src') == ('number', '2')  # its unit rolled back
        await refused_resume_and_discard(database, renamed)
        # A clone's target pruned before its first unit and typed otherwise by another write.
        cloned = submitted(
            await datasets.clone_field(1, 'src', datasets.FieldRenameRequest(new_name='copy', background=True), USER),
        )
        a = await database.fetchval("SELECT id FROM samples WHERE filepath = 'a.jpg'")
        await datasets.update_sample(1, a, datasets.SampleUpdate(remove_metadata_keys=['copy']), user=USER)
        await write({'c.jpg': {'copy': 'text'}})
        stopped = await run_until_stopped(database, worker, cloned)
        assert stopped['state'] == 'failed', dict(stopped)
        assert {key: stopped['error'][key] for key in ('code', 'field', 'given', 'found')} == {
            'code': 'target_type_changed',
            'field': 'copy',
            'given': 'number',
            'found': 'string',
        }
        assert 'number' in stopped['error']['message'] and 'string' in stopped['error']['message']
        await refused_resume_and_discard(database, cloned)

    registry_database(scenario)


async def write_named(items, field_types, on_duplicate='error'):
    samples = [{'filepath': filepath, 'metadata': metadata} for filepath, metadata in items.items()]
    return await datasets.add_samples(
        1,
        {'samples': samples, 'on_duplicate': on_duplicate, 'field_types': field_types},
        user=USER,
    )


def test_a_named_type_is_the_type_a_new_field_takes_and_judges_by(registry_database):
    async def scenario(database):
        await write({'a.jpg': {'n': 1}})
        registered = 'SELECT field_type FROM dataset_fields WHERE dataset_id = 1 AND field_name = $1'
        # A new field named number: a text that converts is stored as its number; all null, it takes the type too.
        await write_named({'b.jpg': {'code': '4', 'when': None}}, {'code': 'number', 'when': 'datetime'})
        assert await stored(database, 'b.jpg', 'code') == ('number', '4')
        assert (await database.fetchval(registered, 'code'), await database.fetchval(registered, 'when')) == (
            'number',
            'datetime',
        )
        # A named list takes a list beside a text no more than any list field: no mix to refuse, the type is known.
        error = await refused(write_named({'c.jpg': {'tags2': ['x']}, 'd.jpg': {'tags2': 'y'}}, {'tags2': 'list'}))
        assert error.body['fields'] == [
            {'field': 'tags2', 'type': 'list', 'count': 1, 'sample': {'filepath': 'd.jpg'}, 'value': 'y'},
        ]
        # A field that has a type keeps it; a name that is no field, or that no sample writes, is passed over.
        await refused(write_named({'e.jpg': {'n': 'x'}}, {'n': 'string'}))
        await write_named({'e.jpg': {'n': 5}}, {'n': 'string', 'id': 'number', '@local.w': 'number', 'never': 'list'})
        assert await database.fetchval(registered, 'n') == 'number'
        assert await database.fetchval(registered, 'never') is None
        # Anything but an object of the six types is a malformed request: nothing written.
        for named in (['number'], {'f': 'unknown'}, {'f': 'int'}, {'f': 4}):
            with pytest.raises(HTTPException) as malformed:
                await write_named({'f.jpg': {'f': 1}}, named)
            assert malformed.value.status_code == 422, named
        assert await database.fetchval("SELECT count(*) FROM samples WHERE filepath = 'f.jpg'") == 0

    registry_database(scenario)


def test_two_first_writes_at_once_a_named_type_is_judged_as_new_for_the_409(registry_database):
    """The values are judged by the named type, but the 409's check is told the type read before the request (none):
    a request naming `list` beside a write that makes the field text gets the 409, then the 422."""

    async def scenario(database):
        await write({'seed.jpg': {'other': 1}})
        ready, release = asyncio.Event(), asyncio.Event()

        async def first():
            async with database.pool.acquire() as connection, connection.transaction():
                await register_fields(connection, 1, [{'f': 'a text'}])
                ready.set()
                await release.wait()

        holder = asyncio.create_task(first())
        await ready.wait()
        second = asyncio.create_task(write_named({'b.jpg': {'f': [1]}}, {'f': 'list'}))
        await asyncio.sleep(0.5)
        assert not second.done(), 'B waits on the registration A has not committed'
        release.set()
        await holder
        error = await refused(second, 409)
        assert error.code == 'field_type_just_set'
        assert await database.fetchval("SELECT count(*) FROM samples WHERE filepath = 'b.jpg'") == 0
        error = await refused(write_named({'b.jpg': {'f': [1]}}, {'f': 'list'}))
        assert error.body['fields'][0]['type'] == 'string'

    registry_database(scenario)


def test_an_old_versions_types_are_inferred_only_when_asked_never_for_a_query_on_it(registry_database, monkeypatch):
    """The types the server infers for a version saved before field records were kept read every sample of the
    version: only the detail asked with inferred_types (the SDK's copy) reads them, never a query on the version nor
    the detail as the app asks for it."""

    async def scenario(database):
        from backend.routers import versions

        await write({'a.jpg': {'n': 1, 'code': 1}, 'b.jpg': {'n': 2, 'code': 'x'}})
        version_id = (await versions.create_version(1, versions.CreateVersionRequest(name='old')))['id']
        await database.execute(
            "UPDATE dataset_versions SET dataset_snapshot = dataset_snapshot - 'field_registry_version' - 'fields' "
            'WHERE id = $1',
            version_id,
        )
        inferring: list[int] = []
        original = versions._inferred_version_fields

        async def counted(asked, fields):
            inferring.append(asked)
            return await original(asked, fields)

        monkeypatch.setattr(versions, '_inferred_version_fields', counted)
        assert (await versions.get_version(1, version_id))['dataset_snapshot']['fields'] == []
        await versions.get_version_samples(1, version_id)
        page = await versions.get_version_samples(1, version_id, full=True)
        assert len(page['items']) == 2, page
        query = versions.VersionSamplesQueryRequest(filters={'field': 'n', 'operator': '>', 'value': 1})
        assert [row['filepath'] for row in (await versions.query_version_samples(1, version_id, query))['items']] == [
            'b.jpg',
        ]
        assert inferring == [], 'a query on the version, or the detail not asked for them, never infers the types'

        asked = await versions.get_version(1, version_id, inferred_types=True)
        assert inferring == [version_id]
        assert {
            field['field_name']: (field['field_type'], field['origin']) for field in asked['dataset_snapshot']['fields']
        } == {
            'n': ('number', 'metadata'),
            'code': ('string', 'metadata'),
        }

    registry_database(scenario)


def test_a_discard_while_a_write_holds_the_gate_waits_for_it_then_forgets_the_field(registry_database, monkeypatch):
    """The discard of a job whose request registered a field never fails for a write in flight: it is discarded at
    once, and the field it registered is forgotten when the write has ended (the gate held longer than a bounded
    try waits)."""

    async def scenario(database):
        from backend import bulk_jobs, field_registry

        monkeypatch.setattr(field_registry, 'BOUNDED_LIFECYCLE_WAIT_SECONDS', 0.1)
        await write({'a.jpg': {'n': 1}})
        a = await database.fetchval("SELECT id FROM samples WHERE filepath = 'a.jpg'")
        registered = "SELECT field_type FROM dataset_fields WHERE dataset_id = 1 AND field_name = 'other'"
        stopped = datasets.BulkSetRequest(sample_ids=[a], metadata={'other': True}, background=True)
        job = submitted(await datasets.bulk_set_metadata(1, stopped, USER))
        await database.execute("UPDATE jobs SET state = 'cancelled' WHERE id = $1", job)
        ready, release = asyncio.Event(), asyncio.Event()

        async def write_in_flight():
            async with database.pool.acquire() as connection, connection.transaction():
                await field_registry.lock_field_lifecycle(connection, 1)
                ready.set()
                await release.wait()

        holder = asyncio.create_task(write_in_flight())
        await ready.wait()
        discarding = asyncio.create_task(bulk_jobs.discard(database.pool, job, USER))
        await asyncio.sleep(0.5)
        assert not discarding.done(), 'the discard waits for the write, never answers 409'
        assert 'discarded' in await database.fetchval('SELECT result FROM jobs WHERE id = $1', job)
        assert await database.fetchval(registered) == 'boolean'
        release.set()
        await holder
        assert (await discarding)['discarded'] is True
        assert await database.fetchval(registered) is None

    registry_database(scenario)


def test_a_discard_whose_prune_was_refused_answers_discarded_and_a_repeated_discard_prunes(
    registry_database,
    monkeypatch,
):
    """Where the prune can't be done (the gate refused, as only a map re-fit's swap refuses a waiting write), the
    discard still answers discarded and the field stays; discarding the job again prunes it."""

    async def scenario(database):
        from backend import bulk_jobs, field_registry

        await write({'a.jpg': {'n': 1}})
        a = await database.fetchval("SELECT id FROM samples WHERE filepath = 'a.jpg'")
        registered = "SELECT field_type FROM dataset_fields WHERE dataset_id = 1 AND field_name = 'other'"
        stopped = datasets.BulkSetRequest(sample_ids=[a], metadata={'other': True}, background=True)
        job = submitted(await datasets.bulk_set_metadata(1, stopped, USER))
        await database.execute("UPDATE jobs SET state = 'cancelled' WHERE id = $1", job)
        taking = field_registry.lock_field_lifecycle  # what bulk_jobs imported

        async def swapping(connection, dataset_id, **kwargs):
            raise HTTPException(409, 'A map re-fit is swapping its new map in', headers={'Retry-After': '1'})

        monkeypatch.setattr(bulk_jobs, 'lock_field_lifecycle', swapping)
        assert (await bulk_jobs.discard(database.pool, job, USER))['discarded'] is True
        assert 'discarded' in await database.fetchval('SELECT result FROM jobs WHERE id = $1', job)
        assert await database.fetchval(registered) == 'boolean'
        monkeypatch.setattr(bulk_jobs, 'lock_field_lifecycle', taking)
        assert (await bulk_jobs.discard(database.pool, job, USER))['discarded'] is True
        assert await database.fetchval(registered) is None

    registry_database(scenario)
