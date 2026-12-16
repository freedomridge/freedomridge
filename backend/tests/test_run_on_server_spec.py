"""The Schedules list and Run now say when nothing can run a map re-fit, and who may run one on this server (contract
g25): tests 1 to 4 of the contract's section 2. Written from the contract, not from the code, through the HTTP routes
(GET /datasets/{id}/schedules, POST …/schedules/{schedule_id}/run) and the rows they leave. The world, and how a
deployment's state is set, are in run_on_server_spec_helpers.py.

On the code before the change the list has none of its three new fields, Run now's answer has no `warning`, and a
request with `{"on_server": true}` is today's Run now, so those tests fail. The pin that Run now still queues its job
for compute exactly as today passes.
"""

import os
import re

import pytest

from backend import index_advisor, map_refit
from backend.tests import test_field_registry_postgres
from backend.tests.lane_order_spec_helpers import (
    LONG_GONE_SECONDS,
    NONE_CAN_START_IT,
    REFIT,
    SEPARATE_WORKERS,
    compute_worker,
    take,
)
from backend.tests.run_on_server_spec_helpers import (
    ADMIN,
    CANNOT,
    DEPLOYMENTS,
    DOES_NOT_SAY,
    EDITOR,
    FIELD,
    NO_LIMIT,
    NOT_HEARD,
    ONLY_A_MAP_REFIT,
    ONLY_ADMINISTRATORS,
    REFUSAL,
    SENTENCE,
    add_schedule,
    add_users,
    all_jobs,
    cancel_requested,
    contained,
    deployment,
    fit_slots,
    job_row,
    schedules_api,
)
from backend.tests.test_map_refit import add_sample, seed

registry_database = test_field_registry_postgres.registry_database
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
NEW_FIELDS = ('refit_warning', 'can_run_on_server', 'run_on_server_refusal')
# Per deployment: (the list's refit_warning, can_run_on_server for an administrator, run_on_server_refusal for an
# administrator), from rules 1 and 3. A user with edit who is not an administrator always gets the same warning, false
# and null.
EXPECTED = {
    'a_a_live_slot_takes_compute': (None, False, None),
    'b_server_only_no_worker_launcher_off': (SENTENCE, True, None),
    'c_a_compute_worker_heard_from_now': (None, True, None),
    'd_the_launcher_on': (None, True, None),
    'e_no_live_server_slot': (None, False, None),
    'f_a_compute_worker_heard_from_an_hour_ago': (SENTENCE, True, None),
    'g_a_live_slot_records_no_placements': (None, False, None),
    'h_a_slot_says_it_cannot': (SENTENCE, False, REFUSAL + NO_LIMIT),
    'i_one_of_two_slots_does_not_say': (SENTENCE, False, REFUSAL + DOES_NOT_SAY),
}
assert set(EXPECTED) == set(DEPLOYMENTS)


def _fields(listed):
    """The list's three fields beside `items`; a field the answer lacks reads as the string 'absent'."""
    return tuple(listed.get(name, 'absent') for name in NEW_FIELDS)


@pytest.mark.parametrize('name', DEPLOYMENTS)
def test_01_the_lists_three_fields_on_each_deployment(registry_database, monkeypatch, name):
    """Rules 1 and 3, test 1 (with review 1's (h) and (i)): on each of the nine deployments the list's `refit_warning`
    is rule 2's sentence exactly where nothing can run a re-fit queued now (unknown is not that state); it is offered
    (`can_run_on_server`) to an administrator where compute work is left to separate workers and every live slot says
    it can contain a fit, never to a user with edit who is not one; `run_on_server_refusal` is "This server cannot run
    a map re-fit: " and rule 7a's reason for an administrator where compute work is left to workers and the server
    cannot contain a fit, and null for everyone else (so null in (a) to (g)). Read once a call, beside `items`."""

    async def scenario(database):
        await add_users(database)
        await deployment(database, monkeypatch, name)
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            admin = await api.listed(ADMIN)
            editor = await api.listed(EDITOR)
        warning, offered, refusal = EXPECTED[name]
        assert _fields(admin) == (warning, offered, refusal), admin
        assert _fields(editor) == (warning, False, None), editor
        assert [item['id'] for item in admin['items']] == [schedule_id]  # the fields are beside the items

    registry_database(scenario)


def test_02_the_sentences_hours_are_the_products_and_the_job_rows(registry_database, monkeypatch):
    """Rule 2, test 2: the sentence is rule 2's, with map_refit.UNCLAIMED_FIT_HOURS for its number, and that is the
    number the job row's second wording gives too (the waiting reason of a re-fit queued for compute that nothing can
    start, as the jobs API says it), on deployment (b)."""

    async def scenario(database):
        await deployment(database, monkeypatch, 'b_server_only_no_worker_launcher_off')
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            warning = (await api.listed(ADMIN)).get('refit_warning')
            ran = await api.run_ok(ADMIN, schedule_id)
            reasons = await api.jobs.waiting_for(ADMIN)
        assert warning == SENTENCE
        waiting = reasons[ran['job_id']][0]
        assert waiting == NONE_CAN_START_IT, reasons
        hours = re.findall(r'within (\d+) hours', warning)
        assert hours == [str(map_refit.UNCLAIMED_FIT_HOURS)]
        assert re.findall(r'within (\d+) hours', waiting) == hours

    registry_database(scenario)


@pytest.mark.parametrize(
    'name,warned',
    [
        ('b_server_only_no_worker_launcher_off', True),
        ('a_a_live_slot_takes_compute', False),
        ('c_a_compute_worker_heard_from_now', False),
        ('d_the_launcher_on', False),
    ],
)
def test_03_run_nows_warning_when_the_job_is_made_and_when_it_is_joined(registry_database, monkeypatch, name, warned):
    """Rule 4, test 3: Run now's answer has `warning`, rule 2's sentence when the job it returns is queued for compute,
    has not started and nothing can run it (deployment (b)), for the job it makes and for the same job joined by a
    second Run now; null in (a), (c) and (d). Run now still queues (202)."""

    async def scenario(database):
        await deployment(database, monkeypatch, name)
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            made = await api.run_ok(ADMIN, schedule_id)
            joined = await api.run_ok(ADMIN, schedule_id)
        assert made['created'] is True and joined['created'] is False
        assert joined['job_id'] == made['job_id']
        expected = SENTENCE if warned else None
        for answer in (made, joined):  # every run answer has both keys, null when there is none (rule 4, join)
            assert ('warning' in answer, answer.get('warning')) == (True, expected), answer
            assert ('replaced_job_id' in answer, answer.get('replaced_job_id')) == (True, None), answer

    registry_database(scenario)


def test_03_run_nows_warning_is_null_for_a_returned_job_that_has_started(registry_database, monkeypatch):
    """Rule 4, test 3: on deployment (b), Run now returns a re-fit of the map that has started (a compute worker took
    it: the worker then gone again, so nothing can run a re-fit queued now) with `warning` null."""

    async def scenario(database):
        await deployment(database, monkeypatch, 'b_server_only_no_worker_launcher_off')
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            made = await api.run_ok(ADMIN, schedule_id)
            worker_id = await compute_worker(database)  # on record, so its claim may take the re-fit (g22 test 20)
            taken = await take(database, worker_id, placements=['compute'], kinds=[REFIT])
            assert taken is not None and str(taken['id']) == made['job_id']
            await database.execute(
                "UPDATE workers SET heartbeat_at = clock_timestamp() - $2::float8 * interval '1 second' WHERE id = $1",
                worker_id,
                LONG_GONE_SECONDS,
            )
            assert (await api.listed(ADMIN)).get('refit_warning') == SENTENCE  # (b) again
            returned = await api.run_ok(ADMIN, schedule_id)
        assert (returned['created'], returned['job_id'], returned['state']) == (False, made['job_id'], 'running')
        assert ('warning' in returned, returned.get('warning')) == (True, None), returned
        assert ('replaced_job_id' in returned, returned.get('replaced_job_id')) == (True, None), returned

    registry_database(scenario)


def test_03_pin_run_now_queues_its_job_for_compute_exactly_as_today(registry_database, monkeypatch):
    """Rule 4 ("Run now still queues the job, as today") and rule 8 (the `on_server` key is absent on every other
    re-fit), test 3 (a pin): on deployment (b), Run now's job is queued as on main: placement 'compute', the
    maintenance lane, the one-fit-at-a-time resource, and its arguments the field, the schedule's id and no start
    window, without an `on_server` key. The same with `{"on_server": false}`."""

    async def scenario(database):
        await deployment(database, monkeypatch, 'b_server_only_no_worker_launcher_off')
        schedule_id = await add_schedule(database)
        other_id = await add_schedule(database, 2)
        async with schedules_api(database, monkeypatch) as api:
            plain = await api.run_ok(ADMIN, schedule_id)
            turned_off = await api.run_ok(ADMIN, other_id, on_server=False, dataset_id=2)
        for answer, schedule in ((plain, schedule_id), (turned_off, other_id)):
            job = await job_row(database, answer['job_id'])
            assert (job['kind'], job['placement'], job['lane'], job['resources']) == (
                REFIT,
                'compute',
                'maintenance',
                dict(map_refit.RESOURCES),
            )
            assert job['args'] == {'field': FIELD, 'schedule_id': schedule, 'window_end': None}
            assert job['created_by'] == ADMIN['id']

    registry_database(scenario)


async def _beside(api, schedule_id):
    """A compute re-fit of the map queued by today's Run now and never started: its id."""
    ran = await api.run_ok(ADMIN, schedule_id)
    assert ran['created'] is True
    return ran['job_id']


async def _nothing_happened(database, beside_id, before):
    """No new job, the compute re-fit beside it untouched (its whole row) and with no cancel request."""
    after = await all_jobs(database)
    assert [job['id'] for job in after] == [job['id'] for job in before]
    assert await job_row(database, beside_id) == next(job for job in before if str(job['id']) == beside_id)
    assert await cancel_requested(database, beside_id) is False


def test_04_a_user_with_edit_who_is_not_an_administrator_is_refused_403(registry_database, monkeypatch):
    """Rule 7, test 4: `on_server` from a user with edit in the dataset who is not an administrator is 403 "Only
    administrators can run a map re-fit on the server", on deployment (b); nothing is queued and the compute re-fit of
    the map queued beside it is not cancelled and has no cancel request."""

    async def scenario(database):
        await add_users(database)
        await deployment(database, monkeypatch, 'b_server_only_no_worker_launcher_off')
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            beside_id = await _beside(api, schedule_id)
            before = await all_jobs(database)
            refused = await api.run(EDITOR, schedule_id, on_server=True)
        assert refused.status_code == 403, refused.text
        assert refused.json()['detail'] == ONLY_ADMINISTRATORS
        await _nothing_happened(database, beside_id, before)

    registry_database(scenario)


def test_04_on_server_on_an_index_review_schedule_is_422(registry_database, monkeypatch):
    """Rule 7, test 4: `on_server` on an index review schedule, by an administrator, is 422 "Only a map re-fit is run
    on the server this way" (join); no job is queued (no review either) and the compute re-fit of the map queued
    beside it is untouched."""

    async def scenario(database):
        await deployment(database, monkeypatch, 'b_server_only_no_worker_launcher_off')
        refit_schedule = await add_schedule(database)
        review_schedule = await add_schedule(database, job_type=index_advisor.KIND)
        async with schedules_api(database, monkeypatch) as api:
            beside_id = await _beside(api, refit_schedule)
            before = await all_jobs(database)
            refused = await api.run(ADMIN, review_schedule, on_server=True)
        assert refused.status_code == 422, refused.text
        assert refused.json()['detail'] == ONLY_A_MAP_REFIT
        await _nothing_happened(database, beside_id, before)

    registry_database(scenario)


def test_04_an_administrator_is_accepted_202(registry_database, monkeypatch):
    """Rule 7, test 4: `on_server` by an administrator on deployment (b) is accepted (202) and queues a job; no re-fit
    of the map was there before, so it is made."""

    async def scenario(database):
        await deployment(database, monkeypatch, 'b_server_only_no_worker_launcher_off')
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            answer = await api.run_ok(ADMIN, schedule_id, on_server=True)
        assert answer['created'] is True and answer['state'] == 'queued'
        # Both keys (rule 4, join): no warning, the job not being queued for compute; nothing replaced.
        assert ('warning' in answer, answer.get('warning')) == (True, None), answer
        assert ('replaced_job_id' in answer, answer.get('replaced_job_id')) == (True, None), answer
        job = await job_row(database, answer['job_id'])
        assert job is not None and job['placement'] == 'server'

    registry_database(scenario)


@pytest.mark.parametrize(
    'name,reason',
    [
        ('h_a_slot_says_it_cannot', NO_LIMIT),
        ('i_one_of_two_slots_does_not_say', DOES_NOT_SAY),
        ('e_no_live_server_slot', NOT_HEARD),
    ],
)
def test_04_where_the_server_cannot_contain_a_fit_409_server_cannot_fit(registry_database, monkeypatch, name, reason):
    """Rule 7 and 7a (review 1), test 4: in (h), (i) and (e) an administrator's `on_server` is 409, code
    `server_cannot_fit`, "This server cannot run a map re-fit: " and the reason: the slot's own, that its job runner
    does not say, that it has not been heard from in the last minute. Nothing is queued and the compute re-fit beside it
    is untouched, with no cancel request."""

    async def scenario(database):
        await deployment(database, monkeypatch, name)
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            beside_id = await _beside(api, schedule_id)
            before = await all_jobs(database)
            refused = await api.run(ADMIN, schedule_id, on_server=True)
        assert refused.status_code == 409, refused.text
        assert refused.json()['code'] == 'server_cannot_fit'
        assert refused.json()['detail'] == REFUSAL + reason
        await _nothing_happened(database, beside_id, before)

    registry_database(scenario)


# The map of test 4's size refusal: its points (all placed), those waiting to be placed, its dimension, and the cost
# per fit point its last fit measured (embedding_map_state.fit_bytes_per_point), set so that each of them counts.
POINTS, PENDING, DIMENSION, MEASURED = 40, 3, 8, 10_000_000


async def _measured_map(database):
    """The map of the size refusal, and its least need as its start works it out (rule 7: minimum_fit_bytes of its
    points and those waiting to be placed, its dimension, the cost per point its last fit measured)."""
    await seed(database, n=POINTS, dim=DIMENSION)
    for number in range(PENDING):
        await add_sample(database, 5000 + number, [float(number + 1)] * DIMENSION)
    await database.execute(
        'INSERT INTO embedding_map_state (dataset_id, field_name, fit_bytes_per_point) VALUES (1, $1, $2)',
        FIELD,
        MEASURED,
    )
    waiting = await database.fetchval('SELECT count(*) FROM embedding_projection_pending WHERE field_name = $1', FIELD)
    assert waiting == PENDING
    return map_refit.minimum_fit_bytes(POINTS + PENDING, DIMENSION, MEASURED)


def test_04_a_map_whose_least_need_is_above_the_slots_most_is_409_map_too_large(registry_database, monkeypatch):
    """Rule 7 (mine), test 4: an administrator's `on_server` for a map whose least need is above the most a fit can
    ever use on the live slot is 409, code `map_too_large_for_server`, "This map needs at least X to fit; this server's
    job runner can use Y at most." with both sizes (map_refit.gigabytes). Nothing is queued and the compute re-fit
    beside it is untouched, with no cancel request."""

    async def scenario(database):
        need = await _measured_map(database)
        await fit_slots(database, SEPARATE_WORKERS, fit=contained(need - 1))
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            beside_id = await _beside(api, schedule_id)
            before = await all_jobs(database)
            refused = await api.run(ADMIN, schedule_id, on_server=True)
        assert refused.status_code == 409, refused.text
        assert refused.json()['code'] == 'map_too_large_for_server'
        assert refused.json()['detail'] == (
            f'This map needs at least {map_refit.gigabytes(need)} to fit; '
            f"this server's job runner can use {map_refit.gigabytes(need - 1)} at most."
        )
        await _nothing_happened(database, beside_id, before)

    registry_database(scenario)


def test_04_a_map_just_under_the_slots_most_is_accepted(registry_database, monkeypatch):
    """Rule 7 (mine), test 4: the same map, its least need just under the most a fit can use on the live slot, is
    accepted (202)."""

    async def scenario(database):
        need = await _measured_map(database)
        await fit_slots(database, SEPARATE_WORKERS, fit=contained(need + 1))
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            answer = await api.run_ok(ADMIN, schedule_id, on_server=True)
        assert answer['created'] is True
        assert (await job_row(database, answer['job_id']))['placement'] == 'server'

    registry_database(scenario)


def test_04_a_map_with_no_points_yet_is_not_refused(registry_database, monkeypatch):
    """Rule 7 (mine), test 4: a map with no points (and so no dimension) yet is not refused, as its start does not
    check it either: 202, though the live slot's most is below what any fit needs (the child's own baseline)."""

    async def scenario(database):
        await fit_slots(database, SEPARATE_WORKERS, fit=contained(map_refit.CHILD_BASELINE_BYTES // 2))
        schedule_id = await add_schedule(database, field='no_points_yet')
        async with schedules_api(database, monkeypatch) as api:
            answer = await api.run_ok(ADMIN, schedule_id, on_server=True)
        assert answer['created'] is True
        assert (await job_row(database, answer['job_id']))['placement'] == 'server'

    registry_database(scenario)


def test_04_a_server_that_cannot_contain_a_fit_and_a_map_above_its_most_is_refused_server_cannot_fit(
    registry_database,
    monkeypatch,
):
    """Rule 7 (join: the refusals are decided in the order 403, 422, `server_cannot_fit`, `map_too_large_for_server`),
    test 4: where the live slot says it cannot contain a fit and the map's least need is also above the slot's most,
    an administrator's `on_server` is 409 `server_cannot_fit` with the slot's reason, not the size. Nothing is queued
    and the compute re-fit beside it is untouched, with no cancel request."""

    async def scenario(database):
        need = await _measured_map(database)
        await fit_slots(database, SEPARATE_WORKERS, fit={**CANNOT, 'ceiling_bytes': need - 1})
        schedule_id = await add_schedule(database)
        async with schedules_api(database, monkeypatch) as api:
            beside_id = await _beside(api, schedule_id)
            before = await all_jobs(database)
            refused = await api.run(ADMIN, schedule_id, on_server=True)
        assert refused.status_code == 409, refused.text
        assert (refused.json()['code'], refused.json()['detail']) == ('server_cannot_fit', REFUSAL + NO_LIMIT)
        await _nothing_happened(database, beside_id, before)

    registry_database(scenario)
