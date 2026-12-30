"""A list of a field's values is never said to be complete while it is not, whatever writes beside a statistics run
(piece g60, part g60b; the contract's cases 1 to 7, 14 and 15).

Written from the contract, not from the code. A writer and a run meet only on the field's kept row. Where there is no
row they do not meet: the writer finds none to tell of its value, the run sees neither the writer's sample nor its
pending work, as they are not committed, and says the list is complete; then the writer commits. On the base that ends
EMPTY on a new dataset and SHORT on one that is not new, whose rows the app takes away in ordinary use.

Every writer is one of the app's own, held at its commit by a lock of the test's and seen waiting for it before the run
goes on (complete_lists_spec_helpers). Each case ends: never EMPTY, never SHORT, in the kept row, on the page and by the
field's own request; and the next run, with nothing beside it, leaves the list complete and right. That a delete leaves
a list TOO LONG until then is not asserted either way.

All of it turns green with g60b. The cases that are right on the base say so (a pin).
"""

import asyncio
import os
import re
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from backend import image_metrics, job_queue, main, media_read
from backend.label_fields import DISCOVERY_SQL
from backend.routers import datasets, quality, versions
from backend.tests import complete_lists_spec_helpers as lists
from backend.tests import test_bulk_jobs
from backend.tests.complete_lists_spec_helpers import BOXES, COUNTED, Beside, base, box, edit, sample, upload
from backend.tests.test_field_registry_postgres import USER

registry_database = lists.registry_database
lists_database = lists.lists_database
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')


async def ends_right(database: Any, names: Any, did: str = '', dataset_id: int = 1) -> None:
    """After the writer's commit: never short; after the next run: complete and right."""
    lists.never_short(await lists.read(database, names, "after the writer's commit", dataset_id), did)
    await lists.run(database, dataset_id)
    lists.all_right(await lists.read(database, names, 'after the next run', dataset_id))


# --- Case 1: a new dataset ---

NEW_LISTS = ('media_type', 'tags', 'reviewed', 'color', 'boxes.label', BOXES)


def first_upload() -> list[dict[str, Any]]:
    return [
        sample(
            f'first-{index}.jpg',
            tags=['day'],
            array_fields={'reviewed': ['seen']},
            metadata={'color': color, 'boxes': [box('car')]},
        )
        for index, color in enumerate(('red', 'reddish', 'infrared', 'blue', 'green'))
    ]


def test_g60b_a_run_beside_the_first_upload_as_the_browser_test_met_it(lists_database):
    async def scenario(database):
        plain = [sample(f'plain-{index}.jpg', metadata={'color': f'c{index}'}) for index in range(5)]
        async with lists.holding(database, lambda: upload(plain)) as writer:
            did = await lists.go(database, await lists.ask(database))
            await writer.release()
        await ends_right(database, ['media_type'], did)

    lists_database(scenario)


def test_g60b_a_run_beside_the_first_upload_with_every_kind_of_list(lists_database):
    async def scenario(database):
        await lists.list_field()
        async with lists.holding(database, lambda: upload(first_upload())) as writer:
            did = await lists.go(database, await lists.ask(database))
            await writer.release()
        await ends_right(database, NEW_LISTS, did)

    lists_database(scenario)


def test_g60b_a_run_beside_an_open_first_upload_ends(lists_database):
    """A pin (case 7, rule B7): the run does not wait for the upload, nor for the gate the upload shares."""

    async def scenario(database):
        await lists.list_field()
        async with lists.holding(database, lambda: upload(first_upload())):
            assert await lists.go(database, await lists.ask(database), through=True) == 'ended'

    lists_database(scenario)


def test_g60b_an_upload_that_comes_inside_a_first_rows_publication(lists_database):
    """The run has written media_type's first row and not committed it when the first upload comes. The upload waits, if
    at all, for that one field's publication (rule B7): it is through while the run is still at the next field."""

    async def scenario(database):
        uploading: list[asyncio.Task] = []

        async def comes(connection: Any) -> None:
            uploading.append(asyncio.create_task(upload([sample('in.jpg', tags=['day'])])))
            publishing = connection.get_server_pid()

            async def waits_or_is_through() -> Any:
                return uploading[0].done() or await lists.blocked_by(database, publishing)

            await lists.until(waits_or_is_through, 'the upload neither waited for the publication nor ended')

        async def is_through() -> None:
            done, _ = await asyncio.wait(uploading, timeout=lists.CEILING)
            assert done, "the upload still waits after the publication of the field it met: the gate isn't let go"

        try:
            job = await lists.ask(database)
            await lists.go(
                database,
                job,
                Beside('media_type', written=comes),
                Beside('tags', measured=is_through),
                through=True,
            )
            await uploading[0]
        finally:
            for task in uploading:
                task.cancel()
            await asyncio.gather(*uploading, return_exceptions=True)
        await ends_right(database, ['media_type', 'tags'])

    lists_database(scenario)


def test_g60b_an_upload_that_comes_between_measurement_and_publication(lists_database):
    """A pin: the run sees the committed upload's pending work."""

    async def scenario(database):
        whole = Beside('media_type', measured=lambda: upload([sample('between.jpg', tags=['day'])]))
        await lists.go(database, await lists.ask(database), whole, through=True)
        await ends_right(database, ['media_type', 'tags'])

    lists_database(scenario)


@pytest.mark.parametrize('name', ['media_type', BOXES])
def test_g60b_a_page_opened_beside_the_first_upload(lists_database, name):
    """The page fills the lists itself. media_type is a pin; the overlay record is rule B6: kept only behind the gate
    alone, so after the upload's commit it is right, or there is none and the page finds the overlays itself."""

    async def scenario(database):
        boxed = [sample('one.jpg', metadata={'boxes': [box('car')]})]
        async with lists.holding(database, lambda: upload(boxed)) as writer:
            await lists.page()
            await writer.release()
        names = ['media_type'] if name == 'media_type' else [BOXES, 'boxes.label']
        lists.never_short(await lists.read(database, names, "after the upload's commit"))
        await lists.run(database)
        lists.all_right(await lists.read(database, names, 'after the next run'))

    lists_database(scenario)


# --- Case 3: not new, the kept row there ---

BRINGS: dict[str, dict[str, Any]] = {  # an upload's sample with a new value for the list
    'media_type': sample('new.mp4'),
    'tags': sample('new.jpg', tags=['night']),
    'reviewed': sample('new.jpg', array_fields={'reviewed': ['checked']}),
    'color': sample('new.jpg', metadata={'color': 'blue'}),
    'code': sample('new.jpg', metadata={'code': 'new'}),
    'boxes.label': sample('new.jpg', metadata={'boxes': [box('truck')]}),
}


@pytest.mark.parametrize('name', ['media_type', 'tags', 'reviewed', 'color', 'boxes.label'])
def test_g60b_a_list_whose_row_is_there_stays_right_beside_an_upload(lists_database, name):
    """A pin: the run meets the upload's lock on the row, waits, and joins what the upload wrote."""

    async def scenario(database):
        await lists.counted(database)
        did = await lists.beside_a_run(database, name, lambda: upload([BRINGS[name]]))
        await ends_right(database, [name], did)

    lists_database(scenario)


# --- Cases 2 and 6: not new, the kept list taken away as the app takes it, and each writer beside a run ---
#
# Two ways in on the base. A writer that updates the row finds none, and the run says complete meanwhile. A writer that
# adds the row itself makes the run wait for its commit, and the run then writes over what it has not read (rule B4).


def writer_test(names: list[str]):
    return pytest.mark.parametrize('name', names)


async def without_its_list(database: Any, name: str, write: Any) -> None:
    """The field's list taken away by an ordinary edit before; then `write(ids)` beside a run."""
    ids = await lists.counted(database)
    await lists.list_taken_away(database, name, ids)
    did = await lists.beside_a_run(database, name, lambda: write(ids))
    await ends_right(database, [name], did)


@writer_test(['media_type', 'tags', 'reviewed', 'code', 'boxes.label'])
def test_g60b_an_upload_in_insert_mode_beside_a_run(lists_database, name):
    async def scenario(database):
        await without_its_list(database, name, lambda ids: upload([BRINGS[name]]))

    lists_database(scenario)


@writer_test(['media_type', 'tags', 'reviewed', 'code', 'boxes.label'])
def test_g60b_an_upload_in_update_mode_beside_a_run(lists_database, name):
    """A pin: it has the gate alone, so no run publishes beside it. The second image takes the new value."""

    async def scenario(database):
        changed = {**base()[1], **{key: value for key, value in BRINGS[name].items() if key != 'filepath'}}
        if name == 'media_type':
            changed['media_type'] = 'video'
        await without_its_list(database, name, lambda ids: upload([changed], on_duplicate='update'))

    lists_database(scenario)


def tagging(ids: list[int], name: str, tag: str = 'night', **options: Any) -> Any:
    request = datasets.BulkTagRequest(sample_ids=[ids[1]], add_tags=[tag], field_name=name, **options)
    return datasets.bulk_tag_samples(1, request, USER)


async def as_a_job(database: Any, asked: Any) -> None:
    """The bulk job the request asks for, to its end."""
    test_bulk_jobs.submitted(await asked)
    await test_bulk_jobs.finish_retrying_contention(database)


@writer_test(['tags', 'reviewed'])
def test_g60b_a_bulk_tag_in_the_request_beside_a_run(lists_database, name):
    async def scenario(database):
        await without_its_list(database, name, lambda ids: tagging(ids, name))

    lists_database(scenario)


@writer_test(['tags', 'reviewed'])
def test_g60b_a_bulk_tag_as_a_job_beside_a_run(lists_database, name):
    async def scenario(database):
        await without_its_list(database, name, lambda ids: as_a_job(database, tagging(ids, name, background=True)))

    lists_database(scenario)


SETS: dict[str, dict[str, Any]] = {
    'code': {'code': 'new'},
    'boxes.label': {'boxes': [box('truck')]},
    'grade': {'grade': 6},
}


def setting(ids: list[int], name: str, **options: Any) -> Any:
    request = datasets.BulkSetRequest(sample_ids=[ids[1]], metadata=SETS[name], **options)
    return datasets.bulk_set_metadata(1, request, USER)


@writer_test(['code', 'boxes.label'])
def test_g60b_a_bulk_set_in_the_request_beside_a_run(lists_database, name):
    async def scenario(database):
        await without_its_list(database, name, lambda ids: setting(ids, name))

    lists_database(scenario)


@writer_test(['code', 'boxes.label'])
def test_g60b_a_bulk_set_as_a_job_beside_a_run(lists_database, name):
    async def scenario(database):
        await without_its_list(database, name, lambda ids: as_a_job(database, setting(ids, name, background=True)))

    lists_database(scenario)


@writer_test(['tags', 'reviewed', 'code', 'grade', 'boxes.label'])
def test_g60b_an_edit_of_one_sample_beside_a_run(lists_database, name):
    async def scenario(database):
        change: dict[str, Any] = {'metadata': SETS.get(name)}
        if name in ('tags', 'reviewed'):
            change = {'tags': ['night']} if name == 'tags' else {'array_fields': {'reviewed': ['checked']}}
        await without_its_list(database, name, lambda ids: edit(ids[1], **change))

    lists_database(scenario)


@pytest.mark.parametrize('score', ['representativeness', 'normalize'])
def test_g60b_quality_scores_beside_a_run(lists_database, score):
    """Scores written into `grade`, a number field shown as a list."""

    async def scenario(database):
        async def write(ids: list[int]) -> None:
            if score == 'normalize':
                asked = quality.NormalizeRequest(metadata_field='grade', lo=0, span=10)
                assert (await quality.normalize(1, asked, USER))['processed'] == 2
                return
            centre = await quality.representativeness_centroid(1, quality.CentroidRequest(field='clip'))
            scores = quality.RepresentativenessComputeRequest(
                field='clip',
                centroid=centre['centroid'],
                metadata_field='grade',
            )
            assert (await quality.representativeness_compute(1, scores, USER))['processed'] == 2

        ids = await lists.counted(database)
        await database.execute(
            'INSERT INTO embeddings (dataset_id, sample_id, field_name, vector) '
            "SELECT 1, id, 'clip', vector::vector FROM unnest($1::int[], $2::text[]) AS made(id, vector)",
            ids,
            ['[1,0]', '[0.5,0.25]'],
        )
        await lists.list_taken_away(database, 'grade', ids)
        did = await lists.beside_a_run(database, 'grade', lambda: write(ids))
        await ends_right(database, ['grade'], did)

    lists_database(scenario)


def test_g60b_image_metrics_beside_a_run(lists_database, monkeypatch, tmp_path):
    """The server's own job computes the numbers of two images into `brightness`, which one of them has already."""

    async def scenario(database):
        for module in (main, media_read):
            monkeypatch.setattr(module, 'DATA_ROOT', str(tmp_path))
        for n, colour in enumerate(((90, 140, 200), (30, 60, 90))):
            Image.new('RGB', (24, 16), colour).save(Path(tmp_path) / f'image-{n}.png')
        await upload([sample('image-0.png', metadata={'brightness': 5}), sample('image-1.png')])
        await lists.run(database)
        await lists.set_type('brightness', 'string')
        await lists.set_type('brightness', 'number')
        await lists.shown_as_a_list('brightness')
        async with database.pool.acquire() as connection, connection.transaction():
            await image_metrics.request_run(connection, 1, USER, False)
        step = image_metrics.handler(database.pool)

        async def compute() -> None:
            job = await job_queue.claim_job(database.pool, 'spec', kinds=[image_metrics.KIND], lease_seconds=600)
            assert job is not None
            while not job['checkpoint'].get('wrote'):
                unit = await step(job)
                job = await job_queue.publish_step(
                    database.pool,
                    job['id'],
                    job['lease_token'],
                    checkpoint=unit.checkpoint,
                    finished=unit.finished,
                    publisher=unit.publish,
                )
                assert not unit.finished or job['checkpoint'].get('wrote'), 'the job ended and wrote no number'

        try:
            did = await lists.beside_a_run(database, 'brightness', compute)
        finally:
            image_metrics.end_processes()
        assert len(await lists.held_by_samples(database, 'brightness')) == 2
        await ends_right(database, ['brightness'], did)

    lists_database(scenario)


def test_g60b_a_mirrors_sync_beside_a_run_where_the_rows_are_missing(lists_database, monkeypatch):
    """A new mirror, nothing counted there yet: the second sync brings new values beside the first run. The run beside a
    sync whose rows are there, and the sync alone, are g60a's."""

    async def scenario(database):
        await lists.list_field()
        await upload(base())
        mirror = await lists.mirrored(monkeypatch, database)
        metadata = {'color': 'blue', 'code': 'new', 'grade': 6, 'boxes': [box('truck')]}
        await upload([sample('new.mp4', tags=['night'], array_fields={'reviewed': ['checked']}, metadata=metadata)])
        async with lists.holding(database, mirror.sync) as writer:
            did = await lists.go(database, await lists.ask(database, mirror.id))
            await writer.release()
        await ends_right(database, COUNTED, did, mirror.id)

    lists_database(scenario)


def test_g60b_a_revert_beside_a_run(lists_database):
    """A pin: it has the gate alone to its end."""

    async def scenario(database):
        ids, version = await lists.with_a_version(database)
        await lists.list_taken_away(database, 'media_type', ids)
        did = await lists.beside_a_run(
            database,
            'media_type',
            lambda: versions.revert_to_version(1, version, restore_deleted=True, user=USER),
        )
        await ends_right(database, COUNTED, did)

    lists_database(scenario)


@writer_test(['media_type', 'tags', 'color'])
@pytest.mark.parametrize('how', ['one sample', 'a bulk job'])
def test_g60b_a_delete_beside_a_run_never_leaves_a_list_short(lists_database, how, name):
    """A pin. A list that still holds the deleted value until the next run is TOO LONG, which is not looked at."""

    async def scenario(database):
        await lists.counted(database)
        last = await upload([sample('last.mp4', tags=['night'], metadata={'color': 'blue'})])
        await lists.run(database)

        async def delete() -> None:
            if how == 'one sample':
                await datasets.delete_sample(1, last[0], USER)
            else:
                target = datasets.BulkTargetRequest(sample_ids=last)
                await as_a_job(database, datasets.bulk_delete_samples(1, target, USER))

        did = await lists.beside_a_run(database, name, delete)
        lists.never_short(await lists.read(database, [name], "after the delete's commit"), did)
        await lists.run(database)
        lists.never_short(await lists.read(database, [name], 'after the next run'))

    lists_database(scenario)


# --- Case 4: a third writer adds the row while an upload is open ---


@pytest.mark.parametrize('reader', ['a run', 'an opened page'])
def test_g60b_a_row_a_third_writer_added_says_nothing_of_an_open_upload(lists_database, reader):
    """An upload is open past its look at the tags' row, of which there was none; a bulk job's tag, asked for before,
    adds the row and commits; a run, or the opened page, counts the list; the upload commits."""

    async def scenario(database):
        ids = await upload([sample('early-0.jpg', tags=['day']), sample('early-1.jpg', tags=['day'])])
        test_bulk_jobs.submitted(await tagging(ids, 'tags', 'dusk', background=True))
        async with lists.holding(database, lambda: upload([sample('late.jpg', tags=['night'])])) as writer:
            await test_bulk_jobs.finish_retrying_contention(database)
            if reader == 'a run':
                await lists.go(database, await lists.ask(database))
            else:
                await lists.page()
            await writer.release()
        await ends_right(database, ['tags'])

    lists_database(scenario)


# --- Cases 14 and 15: the upload commits between what the page measured and its keeping it ---


def test_g60b_an_upload_that_never_met_the_row_commits_while_the_page_counts(lists_database):
    """Case 14: case 4's moment, the commit earlier. The upload looked when the tags had no row; a bulk job made the
    row; the page measures the list; the upload commits; the page keeps what it measured. The upload did not write the
    row, so its identity says nothing, and the gate is free by the time the page keeps: the page must have had the gate
    before it measured (rule B3)."""

    async def scenario(database):
        ids = await upload([sample('early-0.jpg', tags=['day']), sample('early-1.jpg', tags=['day'])])
        test_bulk_jobs.submitted(await tagging(ids, 'tags', 'dusk', background=True))
        async with lists.holding(database, lambda: upload([sample('late.jpg', tags=['night'])])) as writer:
            await test_bulk_jobs.finish_retrying_contention(database)
            with lists.while_the_page_counts('tags', writer.release):
                answered = await lists.page()
        said = lists.on_the_page(answered, 'tags', await lists.held_by_samples(database, 'tags'))
        kept = await lists.kept(database, 'tags')
        assert not {'EMPTY', 'SHORT'} & {said.split()[0], kept.split()[0]}, f'kept row {kept}; the page answered {said}'
        await ends_right(database, ['tags'])

    lists_database(scenario)


def test_g60b_an_upload_with_the_first_boxes_commits_while_the_page_looks_for_them(lists_database, monkeypatch):
    """Case 15: the same moment for the overlay record. The page has looked for fields of boxes and found none; the
    upload that brings the first ones commits; the page keeps its record."""
    monkeypatch.setitem(lists.PAGE_COUNTS, BOXES, re.sub(r'\s+', ' ', DISCOVERY_SQL[BOXES]))

    async def scenario(database):
        await upload([sample('early.jpg', tags=['day'])])
        first_boxes = [sample('late.jpg', metadata={'boxes': [box('car')]})]
        async with lists.holding(database, lambda: upload(first_boxes)) as writer:
            with lists.while_the_page_counts(BOXES, writer.release):
                await lists.page()
        await ends_right(database, [BOXES, 'boxes.label'])

    lists_database(scenario)


# --- Case 5: a whole revert between a run's measurement and its publication ---


def test_g60b_a_revert_between_measurement_and_publication(lists_database):
    """A pin."""

    async def scenario(database):
        ids, version = await lists.with_a_version(database)
        await edit(ids[0], metadata={'color': 'red'})

        async def bring_back() -> None:
            await versions.revert_to_version(1, version, restore_deleted=True, user=USER)

        await lists.go(database, await lists.ask(database), Beside('media_type', measured=bring_back), through=True)
        await ends_right(database, COUNTED)

    lists_database(scenario)


# --- Case 7: uploads of known values ---


def test_g60b_uploads_of_known_values_leave_every_list_complete(lists_database):
    """A pin: no run is needed between them, and one beside such an upload takes nothing away."""

    async def scenario(database):
        await lists.counted(database)
        known = {key: value for key, value in base()[0].items() if key != 'filepath'}
        for n in range(3):
            await upload([sample(f'known-{n}.jpg', **known)])
            lists.all_right(await lists.read(database, COUNTED, f'after upload {n + 1} of known values'))
        await lists.beside_a_run(database, 'tags', lambda: upload([sample('beside.jpg', **known)]))
        lists.all_right(await lists.read(database, COUNTED, 'after an upload of known values beside a run'))

    lists_database(scenario)
