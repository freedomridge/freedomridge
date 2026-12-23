"""What piece g26 keeps (rule 13), and what each of test_fields_digest_spec.py's scenarios does on the server.

Rule 13: GET /api/datasets/{id}/jobs/active keeps every key it has, and a caller that ignores `fields_digest` sees no
difference. The keys are recorded here from the answer before the piece: the answer's, each job's and its progress's.

The scenarios run with marks that read nothing: each does on the server what its name says (the premises it checks,
through the same routes and tables), today and after the piece. So does rule 4's race: on a dataset whose overlay
records were never published, the sidebar's answer reaches its own scan, and the write lands just before the scan
starts or just after it has published. And rule 12a: a dataset being deleted, its overlay records never published,
is still polled, its sidebar answer shows each overlay kind its scan finds, and the read writes nothing (beside
test_dataset_deletion_review.py's test_deleting_dataset_post_reads_and_access_controls, which is not changed). These
pass before the piece is built.
"""

import os

import pytest

from backend import job_queue
from backend.tests import test_access_rule_spec, test_field_registry_postgres
from backend.tests.test_access_rule_spec import ADMIN, World
from backend.tests.test_fields_digest_spec import SCENARIOS, D, deleting_read, raced_answer

registry_database = test_field_registry_postgres.registry_database
world = test_access_rule_spec.world
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')

# The active-jobs answer as it was before the piece: its keys, each job's (waiting_for_kind only when it names a kind),
# and each job's progress's.
ANSWER_KEYS = {'running', 'resuming', 'waiting', 'next_cursor'}
JOB_KEYS = {
    'id',
    'kind',
    'placement',
    'lane',
    'state',
    'started_by',
    'progress',
    'cancel_requested',
    'can_cancel',
    'stalled',
    'retry_delayed',
    'dataset_lane',
    'waiting_for',
}
PROGRESS_KEYS = {'done', 'total', 'message'}


def test_the_active_jobs_answer_keeps_every_key_it_had_and_adds_only_the_digest(world):
    async def scenario(w: World) -> None:
        await w.dataset(D)
        pool = w.database.pool
        running = await job_queue.enqueue_job(pool, 'umap_fit', dataset_id=D, placement='compute', created_by=ADMIN)
        claimed = await job_queue.claim_job(pool, 'remote', placements=['compute'])
        assert claimed is not None and claimed['id'] == running['id'], claimed
        await job_queue.enqueue_job(pool, 'bulk_tag', dataset_id=D, created_by=ADMIN)
        response = await w.call(ADMIN, 'GET', f'/api/datasets/{D}/jobs/active')
        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) - {'fields_digest', 'stats_marker'} == ANSWER_KEYS, sorted(body)
        assert [job['kind'] for job in body['running']] == ['umap_fit'], body
        assert 'bulk_tag' in [job['kind'] for job in body['waiting']], body
        for job in [*body['running'], *body['resuming'], *body['waiting']]:
            assert set(job) - {'waiting_for_kind'} == JOB_KEYS, sorted(job)
            assert set(job['progress']) == PROGRESS_KEYS, job

    world(scenario)


@pytest.mark.parametrize('name', list(SCENARIOS))
def test_each_digest_scenario_does_on_the_server_what_its_name_says(world, name):
    async def nothing(step: str) -> None:
        return None

    async def scenario(w: World) -> None:
        await SCENARIOS[name](w, nothing)

    world(scenario)


@pytest.mark.parametrize('placement', ['before', 'after'])
def test_rule_4s_write_lands_where_its_digest_test_places_it_and_the_scan_is_reached(world, monkeypatch, placement):
    async def scenario(w: World) -> None:
        await raced_answer(w, monkeypatch, placement)

    world(scenario)


def test_rule_12a_a_dataset_being_deleted_still_answers_its_overlay_kinds_and_the_read_writes_nothing(world):
    async def nothing(step: str) -> None:
        return None

    async def scenario(w: World) -> None:
        await deleting_read(w, nothing)

    world(scenario)
