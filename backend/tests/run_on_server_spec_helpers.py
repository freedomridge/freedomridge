"""The shared world of the run-on-server spec tests (contract g25: Run now says when nothing can run a map re-fit; an
administrator may run one on this server).

Written from the contract, not from the code. The tests: test_run_on_server_spec.py (the list's three fields, the
sentence's hours, Run now's `warning`, who may: tests 1 to 4), test_run_on_server_spec_record.py (what a runner slot
records about itself: test 4a), test_run_on_server_spec_job.py (the job's row, that it runs whole on a server-only
runner, that no compute worker gets it, memory: tests 5 to 8), test_run_on_server_spec_queue.py (its lane, the 12-hour
ending, its waiting reason: tests 9 to 11) and test_run_on_server_spec_replace.py (rule 10's replace: tests 12, 13).

A deployment's state is set as g22's spec tests set it (lane_order_spec_helpers.py: the runner slots' `workers` rows
with their placements, a compute worker's row, the launcher saved on). What is new here is the key `fit` of a server
slot's capabilities (rule 7a, pinned): `{"contained": true, "ceiling_bytes": N}` or `{"contained": false, "reason":
"<text>", "ceiling_bytes": N}`; a slot without the key (an older runner) does not say (`fit_slots`).

The schedules list and Run now are read through their HTTP routes (`schedules_api`), as the Schedules tab reads them,
by an administrator (`ADMIN`) or a user with edit in the dataset who is not one (`EDITOR`, a power user: the world's
datasets are open to every user at edit). The jobs API is in the same application, for a job's `waiting_for`.
"""

import json
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from backend import access, index_advisor, map_refit
from backend import database as database_module
from backend.api_errors import CodedHTTPException
from backend.main import coded_http_error
from backend.routers import auth, jobs, schedules
from backend.routers.auth import get_current_user
from backend.tests.lane_order_spec_helpers import (
    LONG_GONE_SECONDS,
    ONE_MACHINE,
    SEPARATE_WORKERS,
    SERVER_KINDS,
    JobsApi,
    compute_worker,
    launcher_on,
)

FIELD = 'clip'  # the map: test_map_refit.FIELD, the field its `seed` gives vectors and an old map
GIB = 1024**3
ADMIN = {'id': 1, 'role': 'admin'}  # the schema's own administrator
EDITOR = {'id': 2, 'role': 'power_user'}  # edit in the dataset (the world's datasets are open at edit), no admin
# Rule 2's sentence, word for word, with the hours from map_refit.UNCLAIMED_FIT_HOURS.
SENTENCE = (
    'Nothing can run a map re-fit now: no compute worker is connected and on-demand workers are off. A re-fit queued '
    f'now waits for a compute worker, and is cancelled if none starts it within {map_refit.UNCLAIMED_FIT_HOURS} hours.'
)
# Rule 3's refusal (review 1) and rule 7's 409 detail begin with this, then rule 7a's reason.
REFUSAL = 'This server cannot run a map re-fit: '
# Rule 7a's two reasons of its own: a slot that records neither (an older runner), and no slot heard from.
DOES_NOT_SAY = 'its job runner does not say whether it can contain a fit'
NOT_HEARD = 'its job runner has not been heard from in the last minute'
# Rule 7's 403 detail, and its 422's (join).
ONLY_ADMINISTRATORS = 'Only administrators can run a map re-fit on the server'
ONLY_A_MAP_REFIT = 'Only a map re-fit is run on the server this way'
# Rule 10's message on the replaced job.
REPLACED = 'Replaced by a re-fit run on this server'
# The most a fit may use on a slot, when a test does not care: far above any map these tests seed.
CEILING = 64 * GIB
CONTAINED = {'contained': True, 'ceiling_bytes': CEILING}
# A reason a slot gives when it cannot contain a fit (containment()'s own words in a container without a limit).
NO_LIMIT = 'this process has no memory limit of its own to share (in Docker, set JOB_RUNNER_MEMORY_LIMIT)'
CANNOT = {'contained': False, 'reason': NO_LIMIT, 'ceiling_bytes': CEILING}

# Test 1's nine deployments, by the contract's letters. In (a) to (g) each live slot says it can contain a fit.
DEPLOYMENTS = (
    'a_a_live_slot_takes_compute',
    'b_server_only_no_worker_launcher_off',
    'c_a_compute_worker_heard_from_now',
    'd_the_launcher_on',
    'e_no_live_server_slot',
    'f_a_compute_worker_heard_from_an_hour_ago',
    'g_a_live_slot_records_no_placements',
    'h_a_slot_says_it_cannot',
    'i_one_of_two_slots_does_not_say',
)


def contained(ceiling=CEILING):
    """A slot's `fit` record that says it can contain a fit, the most a fit may use on it being `ceiling`."""
    return {'contained': True, 'ceiling_bytes': ceiling}


async def fit_slots(database, placements=SEPARATE_WORKERS, *, fit=CONTAINED, seconds_ago=0, count=1, prefix='runner'):
    """The `workers` rows of `count` slots of the server's runner, last heard from `seconds_ago`: their kinds, their
    placements (None: a slot that records none) and their `fit` record (None: a slot that does not say)."""
    capabilities: dict = {'kinds': SERVER_KINDS}
    if placements is not None:
        capabilities['placements'] = list(placements)
    if fit is not None:
        capabilities['fit'] = fit
    for slot in range(count):
        await database.execute(
            """INSERT INTO workers (id, placement, name, hostname, capabilities, started_at, heartbeat_at)
               VALUES ($1, 'server', $1, 'runner-host', $2, clock_timestamp() - $3::float8 * interval '1 second',
                       clock_timestamp() - $3::float8 * interval '1 second')""",
            f'runner-host:{prefix}:{slot}',
            capabilities,
            seconds_ago,
        )


async def out_of_sight(database, worker_id_like):
    """The `workers` rows whose id is LIKE `worker_id_like` last heard from an hour ago: no longer live slots (a slot a
    test started for its own steps, or the ones a test set to queue a job before it sets another deployment)."""
    await database.execute(
        "UPDATE workers SET heartbeat_at = clock_timestamp() - interval '1 hour' WHERE id LIKE $1",
        worker_id_like,
    )


async def deployment(database, monkeypatch, name):
    """Test 1's deployment `name` (DEPLOYMENTS), from the rows each would have."""
    letter = name[0]
    if letter == 'a':
        await fit_slots(database, ONE_MACHINE)
    elif letter in 'bcdf':
        await fit_slots(database, SEPARATE_WORKERS)
    elif letter == 'e':
        await fit_slots(database, SEPARATE_WORKERS, seconds_ago=120)
    elif letter == 'g':
        await fit_slots(database, None)
    elif letter == 'h':
        await fit_slots(database, SEPARATE_WORKERS, fit=CANNOT)
    else:
        assert letter == 'i'
        await fit_slots(database, SEPARATE_WORKERS, prefix='a-says')
        await fit_slots(database, SEPARATE_WORKERS, fit=None, prefix='b-silent')
    if letter == 'c':
        await compute_worker(database)
    elif letter == 'd':
        await launcher_on(database, monkeypatch)
    elif letter == 'f':
        await compute_worker(database, seconds_ago=LONG_GONE_SECONDS)


async def add_users(database):
    """The editor's row (a job they queue names them)."""
    await database.execute(
        "INSERT INTO users (id, username, role) VALUES ($1, 'g25-editor', 'power_user') ON CONFLICT (id) DO NOTHING",
        EDITOR['id'],
    )


async def add_schedule(database, dataset_id=1, field=FIELD, job_type=map_refit.KIND):
    """A schedule of `dataset_id` (switched off; Run now ignores that), a map re-fit of `field` or the dataset's index
    review. Its id."""
    target = field if job_type == map_refit.KIND else 'indexes'
    assert job_type in (map_refit.KIND, index_advisor.KIND)
    return await database.fetchval(
        """INSERT INTO dataset_job_schedules (dataset_id, job_type, target, enabled)
           VALUES ($1, $2, $3, FALSE) RETURNING id""",
        dataset_id,
        job_type,
        target,
    )


async def job_row(database, job_id):
    """A job's whole row, as a dict (None if there is none)."""
    found = await database.fetchrow('SELECT * FROM jobs WHERE id = $1::uuid', str(job_id))
    return dict(found) if found is not None else None


async def cancel_requested(database, job_id):
    return await database.fetchval('SELECT cancel_requested FROM job_controls WHERE job_id = $1::uuid', str(job_id))


async def refits(database):
    """Every map re-fit job's row, oldest first."""
    found = await database.fetch("SELECT * FROM jobs WHERE kind = 'map_refit' ORDER BY created_at")
    return [dict(item) for item in found]


async def all_jobs(database):
    return [dict(item) for item in await database.fetch('SELECT * FROM jobs ORDER BY created_at')]


class SchedulesApi:
    """The schedules routes over HTTP, as the Schedules tab calls them, and the jobs API beside them."""

    def __init__(self, client, identity):
        self.client = client
        self.identity = identity
        self.jobs = JobsApi(client, identity)

    def _as(self, user):
        self.identity.clear()
        self.identity.update(user)

    async def listed(self, user, dataset_id=1):
        """The schedules list's whole answer to `user`."""
        self._as(user)
        response = await self.client.get(f'/api/datasets/{dataset_id}/schedules')
        assert response.status_code == 200, response.text
        return response.json()

    async def run(self, user, schedule_id, *, on_server=None, dataset_id=1):
        """POST …/run by `user`: no body (today's Run now), or `{"on_server": on_server}`. The response."""
        self._as(user)
        path = f'/api/datasets/{dataset_id}/schedules/{schedule_id}/run'
        if on_server is None:
            return await self.client.post(path)
        return await self.client.post(
            path,
            content=json.dumps({'on_server': on_server}),
            headers={'Content-Type': 'application/json'},
        )

    async def run_ok(self, user, schedule_id, *, on_server=None, dataset_id=1):
        """As `run`, which must be accepted (202): its answer."""
        response = await self.run(user, schedule_id, on_server=on_server, dataset_id=dataset_id)
        assert response.status_code == 202, response.text
        return response.json()


@asynccontextmanager
async def schedules_api(database, monkeypatch):
    """The schedules and jobs routers in one application over this test's database, with the application's handler of
    coded errors (`{"detail", "code"}`); the signed-in user is whoever SchedulesApi names."""
    for module in (schedules, access, jobs):
        monkeypatch.setattr(module, 'db', database)
    # Whatever else the routes read through the app's database reads this test's.
    monkeypatch.setattr(database_module.db, 'pool', database.pool)
    monkeypatch.delenv('JOB_RUNNER_PLACEMENTS', raising=False)  # the API's service never has it: it reads the rows
    identity = dict(ADMIN)

    async def signed_in(request):
        return dict(identity)

    monkeypatch.setattr(auth, 'get_optional_user', signed_in)
    application = FastAPI()
    application.include_router(schedules.router, prefix='/api')
    application.include_router(jobs.router, prefix='/api')
    application.add_exception_handler(CodedHTTPException, coded_http_error)  # type: ignore[arg-type]
    application.dependency_overrides[get_current_user] = lambda: dict(identity)
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        yield SchedulesApi(client, identity)
