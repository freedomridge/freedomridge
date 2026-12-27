"""conftest.py's fixed_host_memory is in force: in a test a re-fit runs, and the SDK's worker takes an image, whatever
memory this machine has available."""

import inspect
import io
import os
import sys
from unittest.mock import Mock

import pytest
from fridge import image_metrics_worker

from backend import map_refit
from backend.map_artifacts import LocalArtifactStore
from backend.tests import test_field_registry_postgres, test_map_refit
from backend.tests.test_map_refit import map_points, run_job, seed, submit

registry_database = test_field_registry_postgres.registry_database
fake_fit = test_map_refit.fake_fit
GB = 1024**3


@pytest.fixture
def little_memory(monkeypatch):
    """The real look-ups answer a machine with 100 MB more available than the fifth that is kept free."""
    total, kept_free = 64 * GB, int(map_refit.KEEP_FREE_FRACTION * 64 * GB)
    meminfo = f'MemTotal: {total // 1024} kB\nMemAvailable: {kept_free // 1024 + 100 * 1024} kB\nSwapTotal: 0 kB\n'

    def opened(path, *args, **kwargs):
        return io.StringIO(meminfo) if path == '/proc/meminfo' else open(path, *args, **kwargs)

    monkeypatch.setitem(sys.modules, 'psutil', None)  # the SDK asks it first where it is installed
    for module in (map_refit, image_metrics_worker):
        monkeypatch.setattr(module, 'open', opened, raising=False)  # the module's own name for it, no other's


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


def test_the_sdks_worker_takes_an_image_although_the_machine_has_little_memory(monkeypatch, little_memory):
    memory = image_metrics_worker._Memory(Mock(), wait_seconds=0)
    # What the machine itself would have made of it: the image waits.
    with monkeypatch.context() as patch:
        patch.setattr(image_metrics_worker, '_host_memory', inspect.unwrap(image_metrics_worker._host_memory))
        assert not memory.try_take(GB)

    assert memory.try_take(GB)


@pytest.mark.parametrize(
    ('module', 'name'),
    [(map_refit, 'host_memory'), (image_metrics_worker, '_host_memory')],
    ids=['map_refit', 'image_metrics_worker'],
)
def test_a_tests_own_machine_wins_and_its_undo_brings_the_fixed_one_back(monkeypatch, module, name):
    fixed = getattr(module, name)
    assert inspect.unwrap(fixed) is not fixed  # not the real one
    monkeypatch.setattr(module, name, lambda: (8 * GB, GB))
    assert getattr(module, name)() == (8 * GB, GB)
    monkeypatch.undo()
    assert getattr(module, name) is fixed
