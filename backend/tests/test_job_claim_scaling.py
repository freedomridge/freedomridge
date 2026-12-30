"""Claims remain responsive with dataset-scoped history and a blocked backlog."""

import os

import asyncpg
import pytest

from backend import job_queue
from backend.database import PLANNING, init_connection
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_job_queue_postgres import claimed
from backend.tests.test_revert_reads_by_rows_spec import EXPLAINING, Listening

registry_database = registry_helpers.registry_database

pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)


@pytest.mark.parametrize('history_count,backlog_count', [(10000, 1000), (20000, 5000)])
@pytest.mark.parametrize('owner_state', ['running', 'yielded'])
def test_dataset_history_and_blocked_backlog_keep_claims_responsive(
    registry_database,
    history_count,
    backlog_count,
    owner_state,
):
    async def scenario(database):
        await database.execute(
            """INSERT INTO jobs(id,kind,state,started_at,finished_at,dataset_id)
               SELECT md5('history'||number)::uuid,'history','succeeded',clock_timestamp(),clock_timestamp(),
                      1+(number%2)
               FROM generate_series(1,$1::integer) number""",
            history_count,
        )
        await job_queue.enqueue_job(database.pool, 'owner', dataset_id=1)
        owner = await claimed(database.pool, 'owner', kinds=['owner'])
        if owner_state == 'yielded':
            await job_queue.publish_step(database.pool, owner['id'], owner['lease_token'], release=True)
        await database.execute(
            """INSERT INTO jobs(id,kind,dataset_id)
               SELECT md5('waiting'||number)::uuid,'waiting',1 FROM generate_series(1,$1::integer) number""",
            backlog_count,
        )
        await database.execute('ANALYZE jobs; ANALYZE job_controls')
        ready = await job_queue.enqueue_job(database.pool, 'waiting', dataset_id=2)
        # What the two claims go through, not how long they take: the server says each statement's plan with its rows.
        path = await database.fetchval("SELECT current_setting('search_path')")
        explained = await asyncpg.create_pool(
            os.environ['FRIDGE_TEST_POSTGRES_DSN'],
            min_size=1,
            max_size=2,
            init=init_connection,
            server_settings={'search_path': path, **PLANNING, **EXPLAINING},
        )
        claims = Listening(explained)
        try:
            assert (await claimed(claims, 'free', kinds=['waiting']))['id'] == ready['id']
            assert await job_queue.claim_job(claims, 'idle', kinds=['waiting']) is None
        finally:
            await explained.close()
        widest = max(claims.statements, key=lambda statement: statement.widest)
        # A sweep may go through all the jobs once. A look through them (or their owners) for each waiting one, half a
        # million rows and more here, may not.
        assert widest.widest <= 2 * (history_count + backlog_count), (widest.widest, str(widest))
        # Nor may many small statements take their place. A claim makes five, and four more for the job it takes: with
        # the driver's own two, 16 here. For each blocked job it was handed it would make two: thousands.
        assert len(claims.statements) <= 30, (len(claims.statements), str(claims.statements[-1]))
        if owner_state == 'yielded':
            assert (await claimed(database.pool, 'resume', kinds=['owner']))['id'] == owner['id']

    registry_database(scenario)
