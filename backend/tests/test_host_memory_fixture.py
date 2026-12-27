"""conftest.py's fixed_host_memory is in force: a re-fit in a test runs whatever memory this machine has available."""

import inspect
import io
import os

import pytest

from backend import map_refit
from backend.map_artifacts import LocalArtifactStore
from backend.tests import test_field_registry_postgres, test_map_refit
from backend.tests.test_map_refit import map_points, run_job, seed, submit

registry_database = test_field_registry_postgres.registry_database
fake_fit = test_map_refit.fake_fit
GB = 1024**3


@pytest.fixture
def little_memory(monkeypatch):
    """The real host_memory answers a machine with 100 MB more available than the fifth a re-fit keeps free."""
    total, kept_free = 64 * GB, int(map_refit.KEEP_FREE_FRACTION * 64 * GB)
    meminfo = f'MemTotal: {total // 1024} kB\nMemAvailable: {kept_free // 1024 + 100 * 1024} kB\nSwapTotal: 0 kB\n'

    def opened(path, *args, **kwargs):
        return io.StringIO(meminfo) if path == '/proc/meminfo' else open(path, *args, **kwargs)

    monkeypatch.setattr(map_refit, 'open', opened, raising=False)  # map_refit's own name for it, no other module's


@pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Disposable PostgreSQL required')
def test_a_re_fit_in_a_test_runs_although_the_machine_has_little_memory(
    registry_database,
    tmp_path,
    monkeypatch,
    fake_fit,
    little_memory,
):
    store = LocalArtifactStore(tmp_path)

    async def scenario(database):
        await seed(database, n=40)
        # What the machine itself would have made of it: the real function's answer, which a test may ask for.
        with monkeypatch.context() as patch:
            patch.setattr(map_refit, 'host_memory', inspect.unwrap(map_refit.host_memory))
            skipped = await run_job(database, await submit(database), store)
        assert skipped['state'] == 'succeeded' and skipped['result']['skipped'].startswith('Not enough memory')
        assert fake_fit == []

        finished = await run_job(database, await submit(database), store)
        assert finished['state'] == 'succeeded' and 'skipped' not in finished['result'], finished['message']
        assert len(fake_fit) == 1
        assert all(x > 900 for x, _ in (await map_points(database)).values())  # on the new map

    registry_database(scenario)


def test_a_tests_own_machine_wins_and_its_undo_brings_the_fixed_one_back(monkeypatch):
    fixed = map_refit.host_memory
    assert inspect.unwrap(fixed) is not fixed  # not the real one
    monkeypatch.setattr(map_refit, 'host_memory', lambda: (8 * GB, GB))
    assert map_refit.host_memory() == (8 * GB, GB)
    monkeypatch.undo()
    assert map_refit.host_memory is fixed
