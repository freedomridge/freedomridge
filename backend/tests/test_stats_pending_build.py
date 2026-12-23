"""An open page follows the statistics count: the builder's own tests of the statistics marker
(backend/fields_digest.py, digest_and_marker) and of when a run counts a field shown as "Statistics pending"
(backend/statistics.py, UNCOUNTED_AT_BARRIER and _publish_field), and of an append counting a field it brings back over
a kept private flag (field_registry.register_fields' taken_over). The spec's tests are written apart, from the
contract."""

import os

import pytest

from backend import statistics
from backend.fields_digest import digest_and_marker
from backend.routers import datasets
from backend.tests.statistics_helpers import refresh_during, run_refresh
from backend.tests.test_field_registry_postgres import USER, ingest, registry_database  # noqa: F401
from backend.tests.test_sidebar_on_open import client

pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')


async def shown(name):
    """What the sidebar's own answer says of a field: pending, and its range."""
    field = {field['name']: field for field in await datasets._get_dataset_field_stats_impl(1, None)}[name]
    return field.get('stats_pending'), field.get('min'), field.get('max')


async def patch(database, filepath, metadata):
    sample = await database.fetchval('SELECT id FROM samples WHERE dataset_id = 1 AND filepath = $1', filepath)
    await datasets.update_sample(1, sample, datasets.SampleUpdate(metadata=metadata), user=USER)


def test_the_marker_moves_once_per_finished_run_and_every_fields_answer_carries_it(registry_database):  # noqa: F811
    async def scenario(database):
        await ingest([{'score': 1}, {'score': 2}])

        async def headers():
            seen = []
            for request in (
                datasets.FieldStatsRequest(),
                datasets.FieldStatsRequest(fields=['score']),
                datasets.FieldStatsRequest(fields=['score'], stream=True),
            ):
                response = await datasets.get_dataset_field_stats_post(1, request, client())
                if request.stream:
                    async for _ in response.body_iterator:
                        pass
                seen.append(response.headers.get('X-Stats-Marker'))
            return seen

        digest, marker = await digest_and_marker(database, 1)
        assert marker is None and await headers() == [None, None, None]  # no run ever finished: no header
        await run_refresh(database, 1)
        _, first = await digest_and_marker(database, 1)
        assert first is not None and await headers() == [first] * 3
        await ingest([{'score': 3}], prefix='later')
        assert (await digest_and_marker(database, 1))[1] == first  # a write does not move it
        await run_refresh(database, 1)
        assert (await digest_and_marker(database, 1))[1] not in (None, first)

    registry_database(scenario)


def test_a_run_under_way_leaves_a_field_it_did_not_measure_pending(registry_database):  # noqa: F811
    async def scenario(database):
        await ingest([{'score': 1}, {'score': 2}])
        await run_refresh(database, 1)

        async def write():  # after the run measured the sample's block
            await patch(database, 'sample-0.jpg', {'raced': 8})

        await refresh_during(database, write)
        assert await shown('raced') == (True, None, None)
        assert await database.fetchval(
            "SELECT last_updated IS NULL FROM dataset_field_stats WHERE dataset_id = 1 AND field_name = 'raced'",
        )
        await run_refresh(database, 1)
        assert await shown('raced') == (False, 8, 8)

    registry_database(scenario)


def test_a_run_whose_measurement_took_in_the_first_write_counts_it_with_its_range(registry_database):  # noqa: F811
    async def scenario(database):
        await ingest([{'score': 1}, {'score': 2}])
        await run_refresh(database, 1)

        async def write():  # after the run's barrier, before it measures the block
            await patch(database, 'sample-1.jpg', {'early': 4})

        await refresh_during(database, write, phase='before_measurement')
        assert await shown('early') == (False, 4, 4)

    registry_database(scenario)


def test_a_field_written_inside_every_run_is_counted_after_its_first_write(registry_database):  # noqa: F811
    async def scenario(database):
        await ingest([{'score': 1}, {'score': 2}])
        await run_refresh(database, 1)
        await ingest([{'score': 1, 'fresh': 7}], on_duplicate='update')
        assert (await shown('fresh'))[0] is True

        async def write():
            await ingest([{'score': 1, 'fresh': 9}], on_duplicate='update')

        await refresh_during(database, write)
        pending, low, _ = await shown('fresh')
        assert pending is False and low == 7, await shown('fresh')

    registry_database(scenario)


def test_an_append_counts_a_field_it_brings_back_over_a_kept_flag_at_once(registry_database):  # noqa: F811
    async def scenario(database):
        await ingest([{'score': 1}])
        await run_refresh(database, 1)
        # What forget_definitions leaves of a field marked private once no sample holds it (EMPTIED_TO_FLAG).
        await database.execute(
            'INSERT INTO dataset_fields (dataset_id, field_name, field_type, origin, values_private) '
            "VALUES (1, 'returning', 'unknown', 'system', TRUE)",
        )
        await ingest([{'returning': 5}, {'returning': 9}], prefix='back')
        assert await shown('returning') == (False, 5, 9)
        row = await database.fetchrow(
            "SELECT origin, values_private FROM dataset_fields WHERE dataset_id = 1 AND field_name = 'returning'",
        )
        assert dict(row) == {'origin': 'metadata', 'values_private': True}
        # A field that had values and lost its counted row is no field this write created: it stays pending.
        await database.execute("DELETE FROM dataset_field_stats WHERE dataset_id = 1 AND field_name = 'score'")
        await ingest([{'score': 50}], prefix='after')
        assert (await shown('score'))[0] is True
        await run_refresh(database, 1)
        assert await shown('score') == (False, 1, 50)

    registry_database(scenario)


def test_the_barrier_records_the_fields_never_counted_with_their_definitions(registry_database):  # noqa: F811
    async def scenario(database):
        await ingest([{'score': 1}, {'score': 2}])
        await run_refresh(database, 1)
        await patch(database, 'sample-0.jpg', {'patched': 3.5})
        job = await statistics.request_refresh(database.pool, 1)
        token = await database.fetchval(
            "SELECT id::text || ':' || field_type || ':' || origin FROM dataset_fields "
            "WHERE dataset_id = 1 AND field_name = 'patched'",
        )
        assert job['barrier']['uncounted'] == {'patched': token}, job['barrier']

    registry_database(scenario)
