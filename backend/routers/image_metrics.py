"""Image metrics computed by a job on the server (backend/image_metrics.py; docs/DATASET_MANAGEMENT.md, "Image
metrics"): what the page shows before starting, and the request for a run."""

import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .. import image_metrics, job_queue, job_wait
from ..access import require_dataset_access, require_level
from ..database import db

router = APIRouter(
    prefix='/datasets/{id}/image-metrics',
    tags=['image metrics'],
    dependencies=[Depends(require_dataset_access)],
)


class RunRequest(BaseModel):
    # Compute again for all: every sample of a run's kinds gets all eight numbers, whatever it holds (a number someone
    # typed included). Without it the run only fills in what is missing.
    recompute: bool = False


@router.get('')
async def image_metrics_overview(id: int):
    """How many samples are of a run's kinds (images, objects, unknown), how many have the eight numbers and how
    many lack them, how many are video or audio, and the unfinished run, if any (`{job_id, recompute}`)."""
    return await image_metrics.overview(db, id)


@router.post('')
async def start_image_metrics(
    id: int,
    request: Optional[RunRequest] = None,
    user: dict = Depends(require_level('edit')),
    wait: bool = True,
):
    """Ask for a run. It answers as the app's other jobs do: within five seconds with the run's result if it ended,
    else 202 with the job's id. One run a dataset: while one is unfinished, a request with the same `recompute`
    answers with it (202 with its id to a user who didn't start it, who may follow and cancel it but reads no
    result), and one with the other is refused (409 image_metrics_running). Refused on a mirror (its primary
    computes, and the numbers arrive with the next sync), for a field of the eight that is not a number field (422
    value_does_not_fit), and while a field job renames, clears or clones onto one of them (409 field_job_unfinished)."""
    started = time.monotonic()
    recompute = bool(request and request.recompute)
    if await db.fetchval('SELECT EXISTS (SELECT 1 FROM mirrors WHERE dataset_id = $1)', id):
        raise HTTPException(
            status_code=409,
            detail='This dataset is a read-only mirror of a dataset on another Freedom Ridge instance: compute its '
            'image metrics there, and the numbers arrive with the next sync',
        )
    try:
        async with db.pool.acquire() as connection, connection.transaction():
            job, joined = await image_metrics.request_run(connection, id, user, recompute)
    except job_queue.QueueBusy as error:
        raise HTTPException(
            status_code=409,
            detail='The request is busy; retry',
            headers={'Retry-After': '1'},
        ) from error
    if joined and user['role'] != 'admin' and job['created_by'] != user['id']:
        return job_wait.accepted(job)  # its result is for its starter and administrators (contract 9.7)
    return await job_wait.answer(db.pool, job, started, user=user, wait=wait)
