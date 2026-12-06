"""Image metrics as a server job (contract g14, first pull request), part five: the SDK (rules 1.5 and 3.3). Written
from the contract, not from the code. The SDK is driven as a script drives it, its requests served by the app in the
test's own process (test_protected_metadata_keys_spec.sdk: the region tests' world, a database of its own per test),
as the SDK's spec tests here are; runs and statistics are run by runner slots of the app's own beside it
(test_image_metrics_spec.upkeep). The SDK suite run against a live server (python/fridge/test_sdk.py) is not added
to: the files a run reads must be in the server's data root, which a client outside the server cannot put there.

The rule. `Dataset.compute_metrics(..., on_server=True, wait=True)` asks for a run and returns its result (2.9, read as
9.2 pins it); with `wait=False` what the SDK's other job methods return then, the job (9.8, a `fridge.core.job.Job`).
`on_server` defaults to False and `wait` to True (9.8). It keeps `image_loader=None, batch_size=100,
skip_existing=True` and gains no `recompute`: `skip_existing=False` is "compute again for all", on the server the
request's `recompute`. With `on_server` an `image_loader` is a ValueError and `batch_size` is ignored. Without
`on_server` it computes on the caller's machine as today, but (3.3): it skips a sample that has the eight numbers, not
one that has `brightness` alone; it sends a sample only the keys it lacks; before it loads an image it checks the
eight fields' types from the dataset's fields and raises `fridge.FieldTypeError` for one that is neither number nor
unknown, having written nothing (9.5).

Where the contract leaves a point open, these tests read it this way:
- With `on_server`, "the request's recompute" is seen through 1.4 and 9.6: a request with the same `recompute`
  answers with the run the SDK asked for, one with the other is refused (409 image_metrics_running) naming it.
- The FieldTypeError names the field: in its message or in its `fields`.
"""

import asyncio
import inspect
import json
from pathlib import Path
from typing import Any

import fridge
import pytest
from fridge.core.dataset import Dataset
from fridge.core.job import Job
from PIL import Image

from backend.tests import test_image_metrics_spec as spec
from backend.tests.test_image_metrics_spec import (
    FOUR,
    GRADIENT,
    LOST,
    METRICS,
    PHOTO,
    RUNNING,
    answer_at_once,
    ask,
    expected_metrics,
    farm,
    holds_the_numbers_of,
    naming_a_job,
    ok,
    runs,
    stored,
    upkeep,
)
from backend.tests.test_protected_metadata_keys_spec import sdk
from backend.tests.test_regions_spec import Regions
from backend.tests.test_write_keeps_type_spec import everything, field_type

database = spec.database
regions_world = spec.regions_world
pytestmark = spec.pytestmark


def job_id_of(value: object) -> str:
    """What compute_metrics(on_server=True, wait=False) returned is the SDK's job handle (9.8); its id."""
    assert isinstance(value, Job), (type(value), value)
    return value.id


class Loader:
    """An image_loader for the SDK's own run that opens local files and records each path it was asked for."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    def __call__(self, filepath: str) -> Image.Image:
        self.asked.append(filepath)
        return Image.open(Path(filepath))


def script(r: Regions, monkeypatch: Any) -> None:
    """The SDK's global client signed in as the admin, its requests served by the app in this event loop."""
    sdk(r, asyncio.get_running_loop(), monkeypatch)


# --- 1.5 on the server ---


def test_1_5_compute_metrics_keeps_its_parameters_gains_on_server_and_wait_and_no_recompute():
    parameters = inspect.signature(Dataset.compute_metrics).parameters
    assert 'recompute' not in parameters, list(parameters)
    assert {'on_server', 'wait'} <= set(parameters), list(parameters)
    kept = {name: parameters[name].default for name in ('image_loader', 'batch_size', 'skip_existing')}
    assert kept == {'image_loader': None, 'batch_size': 100, 'skip_existing': True}, kept
    assert (parameters['on_server'].default, parameters['wait'].default) == (False, True), parameters


def test_1_5_on_server_with_wait_returns_the_runs_result(regions_world, monkeypatch):
    async def scenario(r):
        f = await farm(r, (PHOTO, LOST))
        script(r, monkeypatch)
        async with upkeep(r, runs_too=True):
            result = await asyncio.to_thread(lambda: Dataset('metrics').compute_metrics(on_server=True, wait=True))
        found = spec.read_result(result)
        assert (found.computed, found.unread) == (1, 1), found
        await holds_the_numbers_of(r, f, PHOTO)
        assert len(await runs(r, f.dataset_id)) == 1

    regions_world(scenario)


def test_1_5_on_server_without_wait_returns_the_jobs_id(regions_world, monkeypatch):
    async def scenario(r):
        f = await farm(r, (PHOTO,))
        answer_at_once(r)
        script(r, monkeypatch)
        value = await asyncio.to_thread(lambda: Dataset('metrics').compute_metrics(on_server=True, wait=False))
        assert await runs(r, f.dataset_id) == [job_id_of(value)]
        await spec.holds_none(r, f.ids[PHOTO])

    regions_world(scenario)


@pytest.mark.parametrize('skip_existing', [True, False])
def test_1_5_skip_existing_false_is_compute_again_for_all_on_the_server(regions_world, monkeypatch, skip_existing):
    """The run the SDK asked for is the one a request with recompute = not skip_existing answers with; a request with
    the other recompute is refused naming it."""

    async def scenario(r):
        f = await farm(r, (PHOTO,))
        answer_at_once(r)
        script(r, monkeypatch)
        value = await asyncio.to_thread(
            lambda: Dataset('metrics').compute_metrics(on_server=True, wait=False, skip_existing=skip_existing),
        )
        job_id = job_id_of(value)
        same = await ok(await ask(r, f.dataset_id, recompute=not skip_existing), 202)
        assert str(same['job_id']) == job_id, same
        naming_a_job(await ask(r, f.dataset_id, recompute=skip_existing), job_id, RUNNING)

    regions_world(scenario)


def test_1_5_an_image_loader_with_on_server_is_a_value_error_and_nothing_is_asked(regions_world, monkeypatch):
    async def scenario(r):
        f = await farm(r, (PHOTO,))
        answer_at_once(r)
        script(r, monkeypatch)
        loader = Loader()

        def call() -> None:
            with pytest.raises(ValueError):
                Dataset('metrics').compute_metrics(image_loader=loader, on_server=True, wait=False)

        await asyncio.to_thread(call)
        assert loader.asked == []
        assert await runs(r, f.dataset_id) == []

    regions_world(scenario)


def test_1_5_batch_size_with_on_server_is_ignored(regions_world, monkeypatch):
    async def scenario(r):
        f = await farm(r, (PHOTO, GRADIENT))
        script(r, monkeypatch)
        async with upkeep(r, runs_too=True):
            result = await asyncio.to_thread(
                lambda: Dataset('metrics').compute_metrics(on_server=True, wait=True, batch_size=1),
            )
        assert spec.read_result(result).computed == 2
        assert len(await runs(r, f.dataset_id)) == 1

    regions_world(scenario)


# --- 3.3 the SDK's own run ---


def test_3_3_the_sdks_own_run_skips_a_sample_with_the_eight_not_one_with_brightness_alone(regions_world, monkeypatch):
    """The photo has the eight numbers: not loaded, left as it is. The gradient has a brightness typed by a person and
    nothing else: loaded, its seven other keys written, its brightness kept (only the missing keys are sent)."""

    async def scenario(r):
        eight = dict.fromkeys(METRICS, 3.0)
        f = await farm(r, (PHOTO, GRADIENT), metadata={PHOTO: eight, GRADIENT: {'brightness': 0.5}})
        script(r, monkeypatch)
        loader = Loader()
        async with upkeep(r):
            await asyncio.to_thread(lambda: Dataset('metrics').compute_metrics(image_loader=loader))
        assert loader.asked == [f.paths[GRADIENT]], loader.asked
        assert await stored(r, f.ids[PHOTO]) == eight
        assert await stored(r, f.ids[GRADIENT]) == {**expected_metrics(f.file(GRADIENT)), 'brightness': 0.5}

    regions_world(scenario)


def test_3_3_the_sdks_own_run_with_skip_existing_false_computes_again_for_all(regions_world, monkeypatch):
    async def scenario(r):
        eight = dict.fromkeys(METRICS, 3.0)
        f = await farm(r, (PHOTO, GRADIENT), metadata={PHOTO: eight, GRADIENT: {'brightness': 0.5}})
        script(r, monkeypatch)
        loader = Loader()
        async with upkeep(r):
            await asyncio.to_thread(
                lambda: Dataset('metrics').compute_metrics(image_loader=loader, skip_existing=False),
            )
        assert sorted(loader.asked) == sorted([f.paths[PHOTO], f.paths[GRADIENT]]), loader.asked
        for name in (PHOTO, GRADIENT):
            await holds_the_numbers_of(r, f, name)

    regions_world(scenario)


def test_3_3_the_sdks_own_run_refuses_before_it_starts_when_one_of_the_eight_is_a_text_field(
    regions_world,
    monkeypatch,
):
    """`brightness` is a text field: the call raises fridge.FieldTypeError naming it before any image is loaded, and
    nothing is written (where today it wrote numbers into the text field)."""

    async def scenario(r):
        f = await farm(r, FOUR, metadata={PHOTO: {'brightness': 'bright'}})
        assert await field_type(r, f.dataset_id, 'brightness') == 'string'
        before = await everything(r, f.dataset_id)
        script(r, monkeypatch)
        loader = Loader()

        def call() -> str:
            with pytest.raises(fridge.FieldTypeError) as raised:
                Dataset('metrics').compute_metrics(image_loader=loader)
            return str(raised.value) + json.dumps(getattr(raised.value, 'fields', None), default=str)

        message = await asyncio.to_thread(call)
        assert 'brightness' in message, message
        assert loader.asked == []
        assert await everything(r, f.dataset_id) == before

    regions_world(scenario)
