"""A bulk job asked for before this release and unfinished at the upgrade (rule 2.2). A set job's units judge what they
write (rule 1.5, pull request A), and so do a rename's and a clone's units now: they judge the values they copy by the
target's type. That closes the one way left: an old rename whose source the upgrade's repair gave another type than its
target, which its target's record check does not see (a job asked for before this release has no target_type). No
marking of old jobs is needed for it: the units judge whatever job they belong to."""

import os

import pytest

from backend.routers import datasets
from backend.tests import test_field_registry_postgres
from backend.tests.test_bulk_jobs import submitted
from backend.tests.test_write_keeps_type_postgres import refused_resume_and_discard, run_until_stopped, runner

registry_database = test_field_registry_postgres.registry_database
ingest, USER = test_field_registry_postgres.ingest, test_field_registry_postgres.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)


@pytest.mark.parametrize('operation', ['rename', 'clone'])
def test_an_old_rename_or_clone_whose_source_the_repair_retyped_fails_at_its_unit_and_writes_nothing(
    registry_database,
    operation,
):
    async def scenario(database):
        await ingest([{'n': 1}, {'n': 2}, {'n': 3}])
        route = datasets.rename_field if operation == 'rename' else datasets.clone_field
        job_id = submitted(await route(1, 'n', datasets.FieldRenameRequest(new_name='m', background=True), USER))
        # As the release before left it: no target_type in its arguments, and a value its first write stored that a
        # number field does not take, which the upgrade's repair answers by making the source a text field.
        await database.execute("UPDATE jobs SET args = args - 'target_type' WHERE id = $1", job_id)
        await database.execute(
            """UPDATE samples SET metadata = jsonb_set(metadata, '{n}', '"abc"')
               WHERE id = (SELECT max(id) FROM samples WHERE dataset_id = 1)""",
        )
        repair = await database.fetchval('SELECT repair_stored_values(1, TRUE)')
        assert [(e['field'], e['type_after']) for e in repair['repaired']] == [('n', 'string')]
        types = dict(await database.fetch('SELECT field_name, field_type FROM dataset_fields WHERE dataset_id = 1'))
        assert (types['n'], types['m']) == ('string', 'number')
        before = await database.fetchval('SELECT array_agg(metadata::text ORDER BY id) FROM samples')

        job = await run_until_stopped(database, await runner(database), job_id)
        assert job['state'] == 'failed'
        assert job['error']['code'] == 'value_does_not_fit'
        assert job['error']['fields'][0]['field'] == 'm' and job['error']['fields'][0]['type'] == 'number'
        assert await database.fetchval('SELECT array_agg(metadata::text ORDER BY id) FROM samples') == before
        await refused_resume_and_discard(database, job_id)

    registry_database(scenario)


def test_a_rename_whose_values_fit_its_target_runs_as_before(registry_database):
    async def scenario(database):
        await ingest([{'n': 1}, {'n': 2.5}])
        job_id = submitted(
            await datasets.rename_field(1, 'n', datasets.FieldRenameRequest(new_name='m', background=True), USER),
        )
        await database.execute("UPDATE jobs SET args = args - 'target_type' WHERE id = $1", job_id)
        job = await run_until_stopped(database, await runner(database), job_id)
        assert job['state'] == 'succeeded'
        assert await database.fetchval("SELECT array_agg(metadata::text ORDER BY id) FROM samples") == [
            '{"m": 1}',
            '{"m": 2.5}',
        ]

    registry_database(scenario)


@pytest.mark.parametrize('operation', ['rename', 'clone'])
def test_a_rename_or_clone_job_of_a_field_the_upgrade_left_carries_every_value_to_the_end(
    registry_database,
    monkeypatch,
    operation,
):
    """(review 10, B1) A field the repair left (a list among texts in a text field) holds a value its own type does not
    take. Its rename or clone by job carries its values as they are, as the one in the request does: the target took
    the source's type, and the source still says it, so nothing is judged. Several units, run to the end."""

    async def scenario(database):
        from backend import bulk_jobs

        monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 2)
        await ingest([{'note': 'a'}, {'note': 'b'}, {'note': 'c'}, {'note': 'd'}, {'note': 'e'}])
        await database.execute(
            """UPDATE samples SET metadata = jsonb_set(metadata, '{note}', '["x"]')
               WHERE id = (SELECT min(id) + 2 FROM samples WHERE dataset_id = 1)""",
        )
        left = await database.fetchval('SELECT repair_stored_values(1, TRUE)')
        assert left['left'] == [{'field': 'note', 'type': 'string', 'kinds': ['list', 'string']}]
        before = await database.fetchval("SELECT array_agg((metadata -> 'note')::text ORDER BY id) FROM samples")
        route = datasets.rename_field if operation == 'rename' else datasets.clone_field
        job_id = submitted(await route(1, 'note', datasets.FieldRenameRequest(new_name='memo', background=True), USER))
        job = await run_until_stopped(database, await runner(database), job_id)
        assert job['state'] == 'succeeded', job['error']
        assert (
            await database.fetchval("SELECT array_agg((metadata -> 'memo')::text ORDER BY id) FROM samples") == before
        )
        kept = await database.fetchval("SELECT count(*) FROM samples WHERE metadata ? 'note'")
        assert kept == (0 if operation == 'rename' else 5)

    registry_database(scenario)
