"""A mirror of a repaired primary (rule 2.2): the repair done in place on a followed dataset enters the feed the
follower's sync reads, by the rows' own triggers (sample_block_changed for the samples, log_dataset_change for the field
records), so the mirror ends with the converted values and the new types. One test database plays both parts, through
the real follower endpoints (test_follower_sync.py)."""

import json
import os

import pytest

from backend.routers import followers
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_follower_sync import copied, mirror_of, setup, sync

registry_database = registry_helpers.registry_database
ingest, USER = registry_helpers.ingest, registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)


def test_a_mirror_of_a_repaired_primary_ends_with_the_converted_values_and_the_new_types(
    monkeypatch,
    registry_database,
):
    async def scenario(database):
        _, link_id = await setup(monkeypatch, database)
        await ingest([{'n': 1, 'license': 1}, {'n': 2, 'license': 2}], dataset_id=1, prefix='s3://images/a')
        follower = await database.fetchval('SELECT id FROM followers')
        await followers.follow_dataset(follower, 1, followers.FollowOptions(), user=USER)
        # As the release before stored them on the primary, and as the first sync copied them to the mirror.
        await database.execute(
            """UPDATE samples SET metadata = metadata || '{"n": "4", "license": "CC BY 2.0"}'
               WHERE id = (SELECT max(id) FROM samples WHERE dataset_id = 1)""",
        )
        await sync(database, link_id)
        mirror = await mirror_of(database)
        assert sorted(json.dumps(row['metadata']['n']) for row in (await copied(database, mirror)).values()) == [
            '"4"',
            '1',
        ]

        repair = await database.fetchval('SELECT repair_stored_values(1)')
        assert [(e['field'], e['type_after'], e['converted']) for e in repair['repaired']] == [
            ('license', 'string', 0),
            ('n', 'number', 1),
        ]
        assert await database.fetchval('SELECT count(*) > 0 FROM sample_block_changes WHERE dataset_id = 1')
        assert await database.fetchval(
            "SELECT count(*) > 0 FROM dataset_changes WHERE dataset_id = 1 AND kind = 'fields'",
        )

        await sync(database, link_id)
        rows = (await copied(database, mirror)).values()
        assert sorted(json.dumps(row['metadata']['n']) for row in rows) == ['1', '4']
        assert sorted(str(row['metadata']['license']) for row in rows) == ['1', 'CC BY 2.0']
        types = dict(
            await database.fetch(
                'SELECT field_name, field_type FROM dataset_fields WHERE dataset_id = $1',
                mirror['dataset_id'],
            ),
        )
        assert (types['n'], types['license']) == ('number', 'string')
        # The repair passes a mirror's primary fields by: run on the mirror, it changes nothing there.
        assert (await database.fetchval('SELECT repair_stored_values($1)', mirror['dataset_id']))['repaired'] == []

    registry_database(scenario)
