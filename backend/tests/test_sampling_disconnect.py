"""Real TCP disconnects through the app's HTTP middleware must stop sampling work."""

import asyncio
import socket
import threading
from unittest.mock import AsyncMock

import httpx
import pytest
import uvicorn

from backend import main
from backend.access import require_dataset_access
from backend.database import db
from backend.routers import sampling
from backend.routers.auth import get_optional_user

# Seconds; each only ends a test that fails. A worker nobody tells to stop gives up before the test does, and the
# budget is longer than the wait for the worker and the worker's own together: it runs out when the test says so.
CEILING, WORKER_CEILING, BUDGET = 60, 30, 120


async def until(condition, what):
    try:
        async with asyncio.timeout(CEILING):
            while not condition():
                await asyncio.sleep(0.005)
    except TimeoutError:
        pytest.fail(f'Waited {CEILING} s for {what}')


@pytest.mark.parametrize(
    'role,env,demo,disconnect',
    [
        ('admin', 'development', 'false', True),
        ('power_user', 'development', 'false', True),
        ('guest', 'development', 'true', True),
        ('guest', 'development', 'true', False),
        ('admin', 'production', 'false', False),
    ],
)
async def test_sampling_stops_through_real_middleware(monkeypatch, role, env, demo, disconnect):
    monkeypatch.setattr(sampling, '_SAMPLING_SLOTS', asyncio.Semaphore(1))
    monkeypatch.setenv('FRIDGE_ENV', env)
    monkeypatch.setenv('DEMO_MODE', demo)
    monkeypatch.setenv('FRIDGE_SAMPLING_BUDGET_SECONDS', str(BUDGET))
    monkeypatch.setattr(sampling, 'get_dataset_array_columns', AsyncMock(return_value=[]))
    monkeypatch.setattr(db, 'fetch', AsyncMock(return_value=[{'id': 1, 'meta_score': '2'}]))
    started, told_to_stop, finished = threading.Event(), threading.Event(), threading.Event()

    def calculate(rows, dimensions, request, stop, t0):
        started.set()
        try:
            assert stop.wait(WORKER_CEILING), 'Worker outlived disconnect/budget'
            told_to_stop.set()
            sampling._check_cancelled(stop)
        finally:
            finished.set()

    monkeypatch.setattr(sampling, '_calculate_sample', calculate)
    monkeypatch.setitem(main.app.dependency_overrides, require_dataset_access, lambda: None)
    monkeypatch.setitem(main.app.dependency_overrides, get_optional_user, lambda: {'role': role})
    # The idle connection stays open for the next request, however long this test takes to send it.
    config = uvicorn.Config(main.app, lifespan='off', log_level='error', timeout_keep_alive=BUDGET)
    server = uvicorn.Server(config)
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            await until(lambda: server.started, 'the server to listen')
            async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{port}', timeout=CEILING) as client:
                request = {'fields': ['score'], 'count': 1}
                # Without a limit of the client's own: the waits below are its ceilings.
                post = asyncio.create_task(client.post('/api/datasets/1/sparse-sample', json=request, timeout=None))
                await until(lambda: started.is_set() or post.done(), 'the worker to start')
                assert started.is_set(), f'The request ended before its worker started: {post}'
                if disconnect:
                    # The client closes its socket on the unanswered request, as it does when its read times out.
                    post.cancel()
                    await asyncio.wait({post}, timeout=CEILING)
                    assert post.cancelled()
                else:
                    # The budget is a timer of the event loop, which the server shares with this test: move the loop's
                    # clock on by the budget, now that the worker runs.
                    loop = asyncio.get_running_loop()
                    now = loop.time
                    monkeypatch.setattr(loop, 'time', lambda: now() + BUDGET)
                    await asyncio.wait({post}, timeout=CEILING)
                    assert post.done(), 'The budget did not end the request'
                    response = post.result()
                    assert response.status_code == 503
                    assert response.json()['detail'] == 'Sparse sample took too long; try a smaller count or percentage'
                    assert response.headers['Retry-After'] == '5'
                await until(finished.is_set, 'the worker to end')
                assert told_to_stop.is_set(), 'Worker outlived disconnect/budget'
                await until(lambda: not sampling._SAMPLING_SLOTS.locked(), 'the slot to be free')
                monkeypatch.setattr(sampling, '_calculate_sample', lambda *args: {'sample_ids': [1], 'count': 1})
                response = await client.post('/api/datasets/1/sparse-sample', json=request)
                assert response.status_code == 200 and response.json()['sample_ids'] == [1]
        finally:
            server.should_exit = True
            await task


@pytest.mark.parametrize('role', ['admin', 'power_user', 'guest'])
@pytest.mark.parametrize('env', ['development', 'production', 'prod'])
@pytest.mark.parametrize('demo', ['false', 'true'])
@pytest.mark.parametrize('configured', [False, True])
async def test_sampling_budget_is_scoped_without_truncating_results(monkeypatch, role, env, demo, configured):
    from fastapi import HTTPException

    monkeypatch.setenv('FRIDGE_ENV', env)
    monkeypatch.setenv('DEMO_MODE', demo)
    monkeypatch.delenv('FRIDGE_SAMPLING_BUDGET_SECONDS', raising=False)
    if configured:
        monkeypatch.setenv('FRIDGE_SAMPLING_BUDGET_SECONDS', '0.01')
    user = {'role': role}
    limited = (demo == 'true' and role == 'guest') or (env in ('production', 'prod') and configured)
    assert sampling._sampling_budget(user) == ((0.01 if configured else 60) if limited else None)
    monkeypatch.setattr(sampling, '_SAMPLING_SLOTS', asyncio.Semaphore(1))
    result = {'sample_ids': list(range(100)), 'count': 100, 'candidate_count': 100}
    stops = []

    async def calculate(dataset_id, request, stop):
        stops.append(stop)
        await asyncio.sleep(0.03)
        return result

    monkeypatch.setattr(sampling, '_sparse_sample', calculate)
    request = sampling.SparseSampleRequest(fields=['score'], percentage=100)
    if limited and configured:
        with pytest.raises(HTTPException) as error:
            await sampling.sparse_sample(1, request, user=user)
        assert error.value.status_code == 503
    else:
        assert await sampling.sparse_sample(1, request, user=user) == result
    assert stops[0].is_set()
    assert not sampling._SAMPLING_SLOTS.locked()
