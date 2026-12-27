"""Bulk jobs that have nothing to decide first stay as they were (contract g47, rules 4 and 15).

Written from what the release before does, recorded there. Only a filter that reads other rows than the sample's own
(test_bulk_decided_once_spec.py says which) makes a job find its samples before it changes any. A job by any other
filter, by a list of ids, by both, by a Select-All token or over everything:

4. sends the same statements, in the same order: every unit of 32 jobs is pinned here by its statements' first words
   and the lock each takes on rows, what is read before the unit's transaction included. One has another text since:
   the walk to a job's next samples is asked of a database function, `next_sample_ids`, with the same arguments, and
   the order of the ids is the function's own, not said in the statement;
15. changes samples from its first unit on, judges a filter by the sample's values in its unit, and asks nothing of
   the ids of a list or of a selection: they are changed as named, whatever another writer does meanwhile.
"""

import asyncio
import os
from typing import Any, Awaitable, Callable

import pytest

from backend import bulk_jobs, job_queue
from backend.routers import datasets
from backend.tests import test_bulk_decided_once_spec, test_bulk_jobs
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_bulk_decided_once_spec import (
    HAS_X,
    ORDERS,
    VECTORS,
    an_image,
    an_object,
    assign,
    contents,
    dealt,
    delete,
    delete_vectors,
    due,
    edited,
    images_or_objects_of,
    one_unit,
    plant,
    require_exact,
    tag,
    to_the_end,
)
from backend.tests.test_bulk_delete_by_rows_spec import CORN, both, row_lock
from backend.tests.test_bulk_finding_phase_spec import NOTHING_YET

registry_database = registry_helpers.registry_database
spec = test_bulk_decided_once_spec.spec
USER = registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)

ASK: dict[str, Callable[..., Awaitable[Any]]] = {
    'tag': lambda **target: tag(add=['done'], remove=['seen'], **target),
    'set': lambda **target: assign({'done': True}, **target),
    'delete': lambda **target: delete(**target),
    'delete vectors': lambda **target: delete_vectors(VECTORS, **target),
}
LISTED = [key for key in range(1, 13) if key % 7]
TARGETS: dict[str, dict[str, Any]] = {
    'a filter': {'filters': both(CORN)},
    'a filter with a list': {'filters': both(CORN), 'sample_ids': LISTED},
    'a list': {'sample_ids': LISTED},
    'everything': {'filters': {}},
}

# --- Rule 4: the statements ---

# A short name for each statement: its first words and, after the dots, the lock it takes on rows. The first that fits.
NAMES = {
    'begin': 'BEGIN',
    'limits': "SET LOCAL lock_timeout='100ms'; SET LOCAL statement_timeout='5s'; "
    "SET LOCAL idle_in_transaction_session_timeout='10000ms'",
    'commit': 'COMMIT',
    'candidates': 'SELECT id FROM next_sample_ids($1,$2,$3,$4) id',
    'listed': 'SELECT sample_id AS id FROM bulk_job_targets',
    'objects': 'SELECT parent_id,id FROM samples',
    'job': 'SELECT jobs.*, controls.cancel_requested FROM jobs ... FOR NO KEY UPDATE',
    'clock': 'SELECT clock_timestamp()',
    'writable': 'SELECT require_writable_dataset(',
    'fields-lock': 'SELECT pg_try_advisory_xact_lock_shared(20261016,',
    'ranks-lock': 'SELECT pg_try_advisory_xact_lock_shared(20261020,',
    'gate': 'SELECT pg_try_advisory_xact_lock(20261016,',
    'plan': 'SET LOCAL plan_cache_mode = force_custom_plan',
    'lock-for-delete': 'SELECT id FROM samples ... FOR UPDATE',
    'lock-for-edit': 'SELECT id FROM samples ... FOR NO KEY UPDATE',
    'again': 'SELECT id,parent_id FROM samples',
    'ask': 'SELECT id FROM samples',
    'delete': 'DELETE FROM samples',
    'delete-vectors': 'DELETE FROM embeddings',
    'tag': 'UPDATE samples SET "tags"=',
    'set': 'UPDATE samples SET metadata=',
    'dataset-tags': 'INSERT INTO dataset_tags',
    'new-layout': 'SELECT bump_map_layout(',
    'no-3d-layout': 'UPDATE embedding_layouts SET layout3_id = NULL',
    'fields': 'SELECT field_name, field_type, is_promoted FROM dataset_fields',
    'types': 'SELECT field_name, field_type, origin FROM dataset_fields',
    'stats': 'SELECT field_name, unique_values FROM dataset_field_stats',
    'lock-stats': 'SELECT field_name FROM dataset_field_stats ... FOR UPDATE',
    'add-stats': 'INSERT INTO dataset_field_stats',
    'stale-stats': 'UPDATE dataset_field_stats SET values_complete = FALSE',
    'drop-stats': 'DELETE FROM dataset_field_stats',
    'bulk-dataset': "SELECT set_config('fridge.bulk_dataset'",
    'no-scan': 'SET LOCAL enable_seqscan=off',
    'unused': 'SELECT field_name FROM dataset_fields',
    'held': 'SELECT 1 FROM samples',
    'forget': "UPDATE dataset_fields SET field_type = 'unknown'",
    'forget-rest': 'DELETE FROM dataset_fields',
    'cancel': 'SELECT cancel_requested FROM job_controls',
    'save': 'UPDATE jobs SET checkpoint=',
    'targets': 'SELECT sample_id FROM bulk_job_targets',
    'drop-targets': 'DELETE FROM bulk_job_targets',
    'drop-pins': 'DELETE FROM bulk_selection_pins',
}


FREE_SPACE = ("SELECT setting FROM pg_settings WHERE name = 'data_directory'", '_fridge_df')  # diskspace.py's probe


def names_of(statements: list[str]) -> str:
    """The statements' short names, and one that has none itself, between angle brackets. The probe of the free disk
    space, which is backend/diskspace.py's own matter, is one name."""
    names: list[str] = []
    for statement in statements:
        if any(part in statement for part in FREE_SPACE):
            if names[-1:] != ['free-space']:
                names.append('free-space')
            continue
        for name, expected in NAMES.items():
            first_words, _, lock = expected.partition(' ... ')
            if statement.startswith(first_words) and row_lock(statement) == lock:
                names.append(name)
                break
        else:
            names.append(f'<{statement[:120]} {row_lock(statement)}>')
    return ' '.join(names)


# What each kind of unit sends, as the release before sends it (recorded there).
VALUES = 'fields stats fields stats lock-stats add-stats stale-stats'
EDITS_WORK = {
    'tag': f'fields-lock plan lock-for-edit again tag dataset-tags {VALUES}',
    'set': f'fields-lock plan lock-for-edit again set types {VALUES}',
    'delete vectors': 'fields-lock ranks-lock plan lock-for-edit again delete-vectors',
}
# A delete reads its candidates' objects; where not all of them fit in a unit, which candidates the filter selects; and
# where it leaves some out, the objects of those it selects.
FIT, TOO_MANY, SOME_LEFT_OUT = 'objects', 'objects ask', 'objects ask objects'
# Then the unit: `ask` before the delete is of images that come later, whose objects it holds; after the lock on the
# objects of its images, of those objects, when it has any beside its own rows.
NOTHING_THERE = ''
LEFT_FOR_THEIR_IMAGES = 'again ask'
ROWS = f'again lock-for-delete delete {VALUES}'
WITH_OBJECTS = f'again lock-for-delete ask delete {VALUES}'
SOME_LEFT = f'again ask lock-for-delete delete {VALUES}'
SOME_LEFT_WITH_OBJECTS = f'again ask lock-for-delete ask delete {VALUES}'
DELETES: dict[tuple[str, str], list[tuple[str, str]]] = {
    ('a filter', 'images first'): [(TOO_MANY, WITH_OBJECTS), (SOME_LEFT_OUT, WITH_OBJECTS), (FIT, ROWS)],
    ('a filter', 'objects first'): [
        (FIT, LEFT_FOR_THEIR_IMAGES),
        (SOME_LEFT_OUT, SOME_LEFT_WITH_OBJECTS),
        (SOME_LEFT_OUT, WITH_OBJECTS),
        (SOME_LEFT_OUT, WITH_OBJECTS),
    ],
    ('a filter with a list', 'images first'): [
        (TOO_MANY, WITH_OBJECTS),
        (SOME_LEFT_OUT, WITH_OBJECTS),
        (SOME_LEFT_OUT, WITH_OBJECTS),
        (FIT, NOTHING_THERE),
    ],
    ('a filter with a list', 'objects first'): [
        (FIT, SOME_LEFT),
        (SOME_LEFT_OUT, SOME_LEFT_WITH_OBJECTS),
        (SOME_LEFT_OUT, WITH_OBJECTS),
        (FIT, WITH_OBJECTS),
    ],
    ('a list', 'images first'): [
        (TOO_MANY, WITH_OBJECTS),
        (TOO_MANY, WITH_OBJECTS),
        (SOME_LEFT_OUT, WITH_OBJECTS),
        (FIT, NOTHING_THERE),
    ],
    ('a list', 'objects first'): [
        (FIT, SOME_LEFT),
        (TOO_MANY, SOME_LEFT_WITH_OBJECTS),
        (TOO_MANY, WITH_OBJECTS),
        (FIT, WITH_OBJECTS),
    ],
    ('everything', 'images first'): [(TOO_MANY, WITH_OBJECTS), (TOO_MANY, WITH_OBJECTS), (FIT, ROWS)],
    ('everything', 'objects first'): [
        (FIT, LEFT_FOR_THEIR_IMAGES),
        (TOO_MANY, SOME_LEFT_WITH_OBJECTS),
        (TOO_MANY, WITH_OBJECTS),
        (TOO_MANY, WITH_OBJECTS),
        (FIT, WITH_OBJECTS),
    ],
}
# The fields of the rows a delete took, crop and parent_id, each in a unit at its end: some row still has it, or none.
GATE = 'gate bulk-dataset no-scan unused held'
HELD, GONE = GATE, f'{GATE} forget forget forget-rest drop-stats'
FIELDS_LEFT = {
    ('a list', 'images first'): [GONE, GONE],
    ('a list', 'objects first'): [HELD, GONE],
    ('everything', 'images first'): [GONE, GONE],
    ('everything', 'objects first'): [GONE, GONE],
}


def units_sent(operation: str, target: str, order: str) -> list[str]:
    """Every unit of a job: what the runner's connection sent for the unit's reading, and after the bar for its
    publication."""
    listed = target in ('a list', 'a filter with a list')

    def unit(read: str, work: str) -> str:
        source = 'listed' if listed else 'candidates'
        sent = f'begin limits {source} {read} | begin limits job clock writable {work} cancel save commit'
        return ' '.join(sent.split())

    if operation == 'delete':
        units = [
            unit(f'{read} commit', f'fields-lock ranks-lock plan lock-for-delete {work}')
            for read, work in DELETES[target, order]
        ]
        units += [unit('commit', work) for work in FIELDS_LEFT.get((target, order), [HELD, HELD])]
    else:
        work = EDITS_WORK[operation]
        if operation == 'delete vectors' and target == 'everything':
            work += ' new-layout no-3d-layout'
        units = [unit('commit free-space' if operation == 'set' else 'commit', work)] * 3
        if operation == 'set':  # the field it wrote, new with this job
            units.append(unit('commit', HELD))
    reads_targets = 'commit begin limits targets commit'
    return units + [unit(reads_targets, 'drop-targets')] * (3 if listed else 0) + [unit(reads_targets, 'drop-pins')]


async def statements_of(database, ask: Callable[[], Awaitable[Any]]) -> list[str]:
    """Every unit of the job, from the first to the last: the names of what it sent. The pool has one connection."""
    await ask()
    job = await test_bulk_jobs.claim(database)
    logged: list[Any] = []
    async with database.pool.acquire() as connection:
        connection.add_query_logger(logged.append)

    async def sent() -> str:
        await asyncio.sleep(0)  # not a wait: the query logger's callbacks run on the loop's next turn
        statements = [' '.join(record.query.split()) for record in logged]
        logged.clear()
        # Without what the pool sends when a connection goes back to it.
        return names_of([each for each in statements if not each.startswith('SELECT pg_advisory_unlock_all')])

    await sent()
    units: list[str] = []
    while job['state'] != 'succeeded':
        assert len(units) < 50, 'the job did not end in 50 units'
        unit = await bulk_jobs.handler(database.pool)(job)
        before = await sent()
        job = await job_queue.publish_step(
            database.pool,
            job['id'],
            job['lease_token'],
            checkpoint=unit.checkpoint,
            done=unit.done,
            total=unit.total,
            message=unit.message,
            result=unit.result,
            finished=unit.finished,
            publisher=unit.publish,
        )
        units.append(f'{before} | {await sent()}')
    return units


@pytest.mark.parametrize('order', ORDERS)
@pytest.mark.parametrize('target', list(TARGETS))
@pytest.mark.parametrize('operation', list(ASK))
def test_4_a_job_with_nothing_to_decide_sends_what_it_sent(registry_database, monkeypatch, operation, target, order):
    """Six images with an object each, the fifth image and its object of wheat and the others of corn; units of 4. The
    list names every sample but the seventh: an object where the images come first, an image where they come last."""
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 4)
    numbers = range(1, 7)
    ids = dealt(order, [('image', n) for n in numbers], [('object', n) for n in numbers])
    rows = []
    for (kind, n), key in ids.items():
        crop = 'wheat' if n == 5 else 'corn'
        rows.append(an_image(key, crop=crop) if kind == 'image' else an_object(key, ids['image', n], crop=crop))

    async def scenario(database):
        await plant(database, rows, vectors=VECTORS)
        units = await statements_of(database, lambda: ASK[operation](**TARGETS[target]))
        expected = units_sent(operation, target, order)
        listed = 'expected:\n  {}\nsent:\n  {}'.format('\n  '.join(expected), '\n  '.join(units))
        assert units == expected, listed

    registry_database(lambda database: asyncio.wait_for(scenario(database), 60), pool_size=1)


# --- Rule 15: from the first unit on, and what is asked of whom ---


@pytest.mark.parametrize('operation', ['tag', 'delete'])
@pytest.mark.parametrize('target', [*TARGETS, 'a selection'])
def test_15_such_a_job_changes_samples_from_its_first_unit(spec, target, operation):
    """Twelve images, 5 and 10 of wheat and the others of corn, in units of 4. When the first unit has changed four,
    another writer makes image 6 soy and image 10 corn. A filter judges them in their unit; the ids of a list or of a
    selection are changed as they were named (7 is not in the list)."""
    rows = [an_image(key, crop='wheat' if key % 5 == 0 else 'corn') for key in range(1, 13)]
    corn, now_of_corn = {1, 2, 3, 4, 6, 7, 8, 9, 11, 12}, {1, 2, 3, 4, 7, 8, 9, 10, 11, 12}
    due_by = {
        'a filter': now_of_corn,
        'a filter with a list': now_of_corn - {7},
        'a list': set(LISTED),
        'everything': set(range(1, 13)),
        'a selection': corn,
    }

    async def changed(database) -> set[int]:
        now = await contents(database)
        return {key for key in range(1, 13) if key not in now or 'done' in now[key].tags}

    async def scenario(database):
        await plant(database, rows)
        if target == 'a selection':
            request = datasets.SelectionTokenRequest(filters=both(CORN))
            made = await datasets.create_selection_token(1, request, user=USER)
            await ASK[operation](selection_token=made['token'])
        else:
            await ASK[operation](**TARGETS[target])
        job = await one_unit(database, await test_bulk_jobs.claim(database))
        assert await changed(database) == {1, 2, 3, 4}
        assert not NOTHING_YET.search(job['message']), job['message']
        for key, crop in ((6, 'soy'), (10, 'corn')):
            await database.execute(
                "UPDATE samples SET metadata = metadata || jsonb_build_object('crop', $2::text) WHERE id = $1",
                key,
                crop,
            )
        job = await to_the_end(database, job)
        assert await changed(database) == due_by[target]
        assert job['result']['deleted_count' if operation == 'delete' else 'updated_count'] == len(due_by[target])

    spec(scenario, 4)


@pytest.mark.parametrize('operation', ['tag', 'delete'])
def test_15_a_selection_was_decided_when_it_was_made(spec, operation):
    """Select-All under a filter that reads other rows: the selection holds what the page showed, and the job by it
    changes that, though its own first units change what the filter would find."""
    rows, _, _ = edited('remove a tag', 'images first', 6, 2)
    node = images_or_objects_of(HAS_X)

    async def scenario(database):
        await plant(database, rows)
        expected = await due(database, operation, node)
        made = await datasets.create_selection_token(1, datasets.SelectionTokenRequest(filters=node), user=USER)
        assert made['count'] == len(expected.matched)
        if operation == 'tag':
            await tag(remove=['x'], selection_token=made['token'])
        else:
            await delete(selection_token=made['token'])
        await require_exact(database, expected, await to_the_end(database))

    spec(scenario, 1)
