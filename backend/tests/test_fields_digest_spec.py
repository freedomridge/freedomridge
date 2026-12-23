"""An open page follows when a field's kind changes: the server's fields digest (piece g26, rules 1 to 5).

Written from the contract, not from the code, and tested where a reader meets it: the HTTP API, signed in with real
API tokens, on the test database. The rules held here:

1. The server has one fields digest for a dataset: a short text, equal for two moments exactly when these facts are
   equal: every field's name, registered type, display type and whether it is promoted; a mirror's own `@local.`
   fields, the same; the names in each of the eight overlay records.
2. Nothing that moves with values is in it (no counts, ranges, value lists, time, nor whether a field has statistics
   yet). A write that brings no new field and changes no kind, in insert or update mode (list fields and replaced tags
   included), and any number of statistics runs after it, leave it as it was.
3. GET /api/datasets/{id}/jobs/active carries it as `fields_digest`; POST /api/datasets/{id}/field-stats carries it in
   the header X-Fields-Digest, on every answer (the whole sidebar, one section's facet, streamed or not).
4. Said as an order: every read of a digest fact that the answer shows comes after the digest's read, or is in one
   snapshot with it; only the answer's own publications of overlay records may come before it. So a field written
   while an answer is made is never left out of an answer that carries the digest that has it.
5. Who may read the dataset may read it, and it is the same for every reader.
12a. A dataset being deleted stays readable: its sidebar answer shows the overlay kinds its scan finds and the read
   writes nothing; a record the scan could not publish has no names in the digest, in the header and in the poll.

Each change is made through the app's own routes, and each statistics run is the real handler run to its end
(statistics_helpers). A scenario reads the digest at its marks; the same scenario with marks that do nothing is a test
of what the server does today (test_fields_digest_spec_kept.py), so a scenario that stops doing what its name says
fails there, not here.

Where the contract leaves a reading open, these tests read it this way: "short" is at most 256 characters; "exactly
when" means that a description (not among the facts) leaves the digest, and that a field demoted again has the digest
it had before it was promoted; "every answer" of the fields route is every 200 answer.
"""

import asyncio
import os
import sys
import time
from typing import Any, Awaitable, Callable, Optional

import pytest

from backend import index_actions, index_jobs, job_queue, label_fields, statistics
from backend.routers import datasets
from backend.tests import job_helpers, test_access_rule_spec, test_field_registry_postgres
from backend.tests.statistics_helpers import run_refresh
from backend.tests.test_access_rule_spec import ADMIN, GUEST, POWER, World
from backend.tests.test_job_runner import make_worker

registry_database = test_field_registry_postgres.registry_database
world = test_access_rule_spec.world
pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')

D = 10  # the dataset
ADMIN_USER = {'id': ADMIN, 'role': 'admin', 'username': f'user-{ADMIN}'}
# The eight overlay records (backend/label_fields.py): internal rows of the dataset's statistics listing field names.
RECORDS = [
    '__detection_fields__',
    '__polyline_fields__',
    '__keypoint_fields__',
    '__cuboid_fields__',
    '__heatmap_fields__',
    '__probability_fields__',
    '__mask_overlay_fields__',
    '__classification_fields__',
]
# The record each overlay field of trial B joins once counted.
OVERLAY_RECORDS = [
    ('__probability_fields__', 'weeds'),
    ('__detection_fields__', 'boxes'),
    ('__mask_overlay_fields__', 'segs'),
]
PROBABILITIES = {'type': 'class_probabilities', 'probPath': 'g26-probs.png', 'classes': 2}
SCORE_FILTER = {'logic': 'AND', 'filters': [{'field': 'score', 'operator': '>=', 'value': 2}]}
FACTS_SQL = """SELECT field_name, field_type, display_type, is_promoted FROM dataset_fields
               WHERE dataset_id = $1 ORDER BY field_name"""
ALL_STATISTICS_SQL = 'SELECT * FROM dataset_field_stats WHERE dataset_id = $1 ORDER BY id'
STATISTICS_ROWS_SQL = """SELECT field_name, unique_values FROM dataset_field_stats
                         WHERE dataset_id = $1 AND field_name = ANY($2)"""

Mark = Callable[[str], Awaitable[None]]
Scenario = Callable[[World, Mark], Awaitable[None]]


def box(label: str) -> dict[str, Any]:
    return {'label': label, 'bbox': [0.1, 0.1, 0.3, 0.3]}


def mask(label: str) -> dict[str, Any]:
    return {'label': label, 'maskPath': f'g26-{label}.png'}


def sample(index: int, prefix: str = 'g26', **changes: Any) -> dict[str, Any]:
    """A sample with a field of each kind the page draws: text, a number, a text that is a number, a list of texts, a
    list kept in a column of its own (`keywords`), class probabilities, a list of boxes, a list of masks, and tags.
    `changes`: metadata values put in place of these."""
    return {
        'filepath': f'{prefix}-{index}.jpg',
        'tags': ['seen'],
        'array_fields': {'keywords': [('wet', 'dry')[index % 2]]},
        'metadata': {
            'note': ('alpha', 'beta', 'gamma')[index % 3],
            'score': 1.5 + index,
            'code': str(7 + index),
            'kw': [('red', 'blue')[index % 2]],
            'weeds': PROBABILITIES,
            'boxes': [box(('car', 'van')[index % 2])],
            'segs': [mask(('leaf', 'stem')[index % 2])],
            **changes,
        },
    }


def rewritten(index: int) -> dict[str, Any]:
    """sample(index) as an update-mode write sends it again: new values in every list, the tags replaced."""
    again = sample(index, note='epsilon', kw=['green', 'gold'], boxes=[box('truck')], segs=[mask('root')])
    return {**again, 'tags': ['checked'], 'array_fields': {'keywords': ['muddy', 'flooded']}}


def scores_sample(index: int) -> dict[str, Any]:
    """An object of no overlay kind under the name `weeds`, with the keys class probabilities have."""
    weeds = {'type': 'scores', 'probPath': f'g26-scores-{index}.png', 'classes': 2}
    return {'filepath': f'g26-{index}.jpg', 'metadata': {'note': 'alpha', 'weeds': weeds}}


def overlay_sample(index: int) -> dict[str, Any]:
    metadata = {'note': 'beta', 'weeds': PROBABILITIES, 'boxes': [box('car')], 'segs': [mask('leaf')]}
    return {'filepath': f'g26-overlay-{index}.jpg', 'metadata': metadata}


def short_text(value: Any, where: str) -> str:
    assert isinstance(value, str) and 0 < len(value) <= 256, f'{where}: not a short text: {value!r}'
    return value


async def digest(w: World, user: int = ADMIN, dataset_id: int = D) -> str:
    """The fields digest of the active-jobs answer (rule 3)."""
    response = await w.call(user, 'GET', f'/api/datasets/{dataset_id}/jobs/active')
    assert response.status_code == 200, response.text
    body = response.json()
    assert isinstance(body, dict), body
    assert 'fields_digest' in body, f'the active-jobs answer has no fields_digest: {sorted(body)}'
    return short_text(body['fields_digest'], 'fields_digest')


async def header_digest(w: World, user: int, body: dict[str, Any], dataset_id: int = D) -> str:
    """The X-Fields-Digest of a fields answer (rule 3), the answer read to its end."""
    response = await w.call(user, 'POST', f'/api/datasets/{dataset_id}/field-stats', json=body)
    assert response.status_code == 200, (body, response.text)
    assert 'x-fields-digest' in response.headers, f'no X-Fields-Digest on {body}: {sorted(response.headers)}'
    return short_text(response.headers['x-fields-digest'], f'X-Fields-Digest of {body}')


async def write(w: World, samples: list[dict[str, Any]], **options: Any) -> list[int]:
    response = await w.call(ADMIN, 'POST', f'/api/datasets/{D}/samples', json={'samples': samples, **options})
    assert response.status_code == 200, response.text
    return response.json()['ids']


async def kinds(w: World) -> dict[str, list[str]]:
    """Each field's types as the sidebar's fields answer gives them (a name may be given more than once)."""
    response = await w.call(ADMIN, 'POST', f'/api/datasets/{D}/field-stats', json={})
    assert response.status_code == 200, response.text
    found: dict[str, list[str]] = {}
    for entry in response.json():
        found.setdefault(entry['name'], []).append(entry['type'])
    return {name: sorted(types) for name, types in found.items()}


async def records(w: World) -> dict[str, Optional[list[str]]]:
    rows = await w.database.fetch(STATISTICS_ROWS_SQL, D, RECORDS)
    return {row['field_name']: row['unique_values'] for row in rows}


async def field_facts(w: World) -> list[tuple[Any, ...]]:
    """Rule 1's facts of every field row: name, registered type, display type, promoted."""
    return [tuple(row) for row in await w.database.fetch(FACTS_SQL, D)]


async def facts_of(w: World, name: str) -> tuple[Any, ...]:
    return next(fact for fact in await field_facts(w) if fact[0] == name)


async def statistics_rows(w: World, names: list[str]) -> set[str]:
    return {row['field_name'] for row in await w.database.fetch(STATISTICS_ROWS_SQL, D, names)}


async def statistics_run(w: World) -> None:
    await run_refresh(w.database, D)


async def run_asked_before(w: World, during: Callable[[], Awaitable[None]]) -> None:
    """Trial B's order: a statistics run asked for (its barrier taken) before `during`, then run to its end."""
    job = await statistics.request_refresh(w.database.pool, D)
    await during()
    worker = await make_worker(
        w.database,
        {statistics.KIND: statistics.handler(w.database.pool)},
        policies={statistics.KIND: statistics.POLICY},
    )
    deadline = time.monotonic() + 30
    while True:
        row = await w.database.fetchrow('SELECT state, error FROM jobs WHERE id = $1', job['id'])
        if row['state'] in ('succeeded', 'failed', 'cancelled'):
            assert row['state'] == 'succeeded', dict(row)
            return
        assert time.monotonic() < deadline, 'the statistics run asked for before the write did not end in 30 s'
        await worker.run_once()


async def settle(w: World) -> None:
    """A statistics run, the sidebar's first read of the fields, and a run after it: what a test changes from."""
    await statistics_run(w)
    await kinds(w)
    await statistics_run(w)


async def plant(w: World, count: int = 2) -> list[int]:
    """The dataset (private; the admins have it, a power user and a guest at view) with `count` samples, settled."""
    await w.dataset(D)
    await w.share(D, POWER, 'view')
    await w.share(D, GUEST, 'view')
    made = await w.call(ADMIN, 'POST', f'/api/datasets/{D}/array-fields', json={'field_name': 'keywords'})
    assert made.status_code == 200, made.text
    ids = await write(w, [sample(index) for index in range(count)])
    await settle(w)
    return ids


# --- Scenarios. Each makes one change through the app's routes and calls `mark` where the digest is read. ---


async def new_samples_same_fields(w: World, mark: Mark) -> None:
    """Insert mode: new samples whose fields and kinds the dataset has, new values in each."""
    await plant(w)
    facts, kept = await field_facts(w), await records(w)
    await mark('before')
    await write(w, [sample(index, prefix='g26-more', note='delta', kw=['green']) for index in range(2, 5)])
    assert await field_facts(w) == facts
    assert await records(w) == kept
    await mark('written')
    await statistics_run(w)
    assert await field_facts(w) == facts
    assert await records(w) == kept
    await mark('counted')


async def statistics_runs(w: World, mark: Mark) -> None:
    await plant(w)
    await mark('before')
    await statistics_run(w)
    await mark('one run')
    await statistics_run(w)
    await mark('two runs')


async def tag_edit(w: World, mark: Mark) -> None:
    ids = await plant(w)
    await mark('before')
    tagged = await w.call(
        ADMIN,
        'POST',
        f'/api/datasets/{D}/samples/bulk-tag',
        json={'sample_ids': [ids[0]], 'add_tags': ['checked'], 'remove_tags': ['seen']},
    )
    assert tagged.status_code == 200, tagged.text
    await mark('tagged')
    await statistics_run(w)
    await mark('counted')


async def update_mode_write(w: World, mark: Mark) -> None:
    """Update mode: the same samples, the same fields and kinds, new values in every list (the column-kept one, the
    metadata ones) and the tags replaced. Rule 2's premise: the write deletes the statistics row of the list fields it
    writes, and the next run writes them again."""
    await plant(w)
    facts, kept = await field_facts(w), await records(w)
    assert await statistics_rows(w, ['keywords', 'tags']) == {'keywords', 'tags'}
    await mark('before')
    await write(w, [rewritten(index) for index in range(2)], on_duplicate='update', replace_tags=True)
    assert await statistics_rows(w, ['keywords', 'tags']) == set(), "premise: the lists' rows were not deleted"
    assert await field_facts(w) == facts
    assert await records(w) == kept
    await mark('written')
    await statistics_run(w)
    assert await statistics_rows(w, ['keywords', 'tags']) == {'keywords', 'tags'}
    assert await field_facts(w) == facts
    assert await records(w) == kept
    await mark('counted')


async def description(w: World, mark: Mark) -> None:
    """A field's description and unit: not among rule 1's facts."""
    await plant(w)
    await mark('before')
    described = await w.call(
        ADMIN,
        'PATCH',
        f'/api/datasets/{D}/fields/note/description',
        json={'description': 'What the scout wrote.', 'unit': 'words'},
    )
    assert described.status_code == 200, described.text
    await mark('described')


async def new_field(w: World, mark: Mark) -> None:
    await plant(w)
    names = {fact[0] for fact in await field_facts(w)}
    await mark('before')
    await write(w, [{'filepath': 'g26-extra.jpg', 'metadata': {'extra': 3}}])
    assert {fact[0] for fact in await field_facts(w)} == names | {'extra'}
    await mark('written')


async def type_changed(w: World, mark: Mark) -> None:
    await plant(w)
    await mark('before')
    changed = await w.call(ADMIN, 'PATCH', f'/api/datasets/{D}/fields/code/type', json={'field_type': 'number'})
    assert changed.status_code == 200, changed.text
    assert (await facts_of(w, 'code'))[1] == 'number'
    await mark('changed')


async def display_type_changed(w: World, mark: Mark) -> None:
    await plant(w)
    await mark('before')
    changed = await w.call(
        ADMIN,
        'POST',
        f'/api/datasets/{D}/fields/score/display-type',
        json={'display_type': 'enum'},
    )
    assert changed.status_code == 200, changed.text
    assert (await facts_of(w, 'score'))[2] == 'enum'
    await mark('changed')


async def promoted_and_demoted(w: World, mark: Mark) -> None:
    """Indexed and its index removed through the app's routes, each job run to its end (job_helpers.finish)."""
    await plant(w)
    facts = await field_facts(w)
    await mark('before')
    asked = await w.call(ADMIN, 'POST', f'/api/datasets/{D}/fields/score/promote', params={'wait': 'false'})
    assert asked.status_code in (200, 202), asked.text
    assert (await job_helpers.finish(w.database, index_jobs.FIELD_KIND))['state'] == 'succeeded'
    assert (await facts_of(w, 'score'))[3] is True
    await mark('promoted')
    asked = await w.call(ADMIN, 'POST', f'/api/datasets/{D}/fields/score/demote', params={'wait': 'false'})
    assert asked.status_code in (200, 202), asked.text
    assert (await job_helpers.finish(w.database, index_actions.DROP_KIND))['state'] == 'succeeded'
    assert await field_facts(w) == facts, 'premise: demoted, the fields are as they were before the promotion'
    await mark('demoted')


async def record_gained_by_write(w: World, mark: Mark) -> None:
    """A field the dataset has, an object of no overlay kind, written as class probabilities: the record of class
    probabilities gains its name at the write (it exists, from statistics), and no field is new or changes type."""
    await w.dataset(D)
    await write(w, [scores_sample(index) for index in range(2)])
    await settle(w)
    facts, before = await field_facts(w), await records(w)
    assert before['__probability_fields__'] is not None, before
    assert 'weeds' not in before['__probability_fields__'], before
    await mark('before')
    await write(w, [{'filepath': 'g26-probs.jpg', 'metadata': {'note': 'beta', 'weeds': PROBABILITIES}}])
    assert await field_facts(w) == facts
    assert 'weeds' in ((await records(w))['__probability_fields__'] or [])
    await mark('written')


async def record_gained_by_run(w: World, mark: Mark) -> None:
    """Trial B: a statistics run asked for before a write publishes the overlay records without the write's fields
    (the server calls them a plain object or list); the next run adds them. No field changes between the two. As in
    the first round's trials, the run is asked for on the new dataset before anything is written to it."""
    await w.dataset(D)

    async def overlays_written() -> None:
        await write(w, [overlay_sample(index) for index in range(2)])

    await run_asked_before(w, overlays_written)
    published = await records(w)
    for record, name in OVERLAY_RECORDS:
        assert name not in (published.get(record) or []), ('premise: published with it', record, published)
    shown = await kinds(w)
    assert 'class_probabilities' not in shown['weeds'], shown
    assert 'detections' not in shown['boxes'], shown
    assert 'masks' not in shown['segs'], shown
    facts = await field_facts(w)
    await mark('published without them')
    await statistics_run(w)
    counted = await records(w)
    for record, name in OVERLAY_RECORDS:
        assert name in (counted.get(record) or []), ('premise: the next run did not add it', record, counted)
    shown = await kinds(w)
    assert [shown['weeds'], shown['boxes'], shown['segs']] == [['class_probabilities'], ['detections'], ['masks']]
    assert await field_facts(w) == facts
    await mark('counted')


async def record_lost_by_run(w: World, mark: Mark) -> None:
    """Trial C: class probabilities rewritten as a classification (update mode); the statistics run that follows takes
    the name out of the record of class probabilities. No field changes between the write and the run."""
    await plant(w)
    assert (await kinds(w))['weeds'] == ['class_probabilities']
    await write(w, [sample(index, weeds={'label': 'weed'}) for index in range(2)], on_duplicate='update')
    facts = await field_facts(w)
    await mark('written')
    await statistics_run(w)
    shown = await kinds(w)
    assert 'classification' in shown['weeds'], shown
    assert 'class_probabilities' not in shown['weeds'], shown
    assert 'weeds' not in ((await records(w))['__probability_fields__'] or [])
    assert await field_facts(w) == facts
    await mark('counted')


async def mirror_own_field(w: World, mark: Mark) -> None:
    """A mirror of a dataset on another server (its samples copied before it became one) gains a field of its own."""
    ids = await plant(w)
    await w.database.execute('INSERT INTO mirrors (dataset_id, origin_dataset_id, feed_cursor) VALUES ($1, 9, 0)', D)
    await w.database.execute("UPDATE dataset_fields SET owner = 'primary' WHERE dataset_id = $1", D)
    await mark('before')
    own = await w.call(ADMIN, 'PATCH', f'/api/datasets/{D}/samples/{ids[0]}', json={'metadata': {'@local.weeds': 3}})
    assert own.status_code == 200, own.text
    assert '@local.weeds' in await kinds(w)
    await mark('written')


SCENARIOS: dict[str, Scenario] = {
    'new samples with the same fields': new_samples_same_fields,
    'statistics runs': statistics_runs,
    'a tag edit': tag_edit,
    'an update-mode write': update_mode_write,
    'a description': description,
    'a new field': new_field,
    'a type changed': type_changed,
    'a display type changed': display_type_changed,
    'promoted and demoted': promoted_and_demoted,
    'a record gained by a write': record_gained_by_write,
    'a record gained by a run': record_gained_by_run,
    'a record lost by a run': record_lost_by_run,
    "a mirror's own field": mirror_own_field,
}


def digests_of(world: Callable[..., None], scenario: Scenario) -> dict[str, str]:
    """{mark: the digest read there} of the scenario's run."""
    seen: dict[str, str] = {}

    async def run(w: World) -> None:
        async def mark(step: str) -> None:
            seen[step] = await digest(w)

        await scenario(w, mark)

    world(run)
    return seen


# --- Rule 2: what leaves the digest as it was ---


def test_a_write_of_new_samples_with_no_new_field_and_no_new_kind_leaves_the_digest_and_so_does_the_run_after(world):
    seen = digests_of(world, new_samples_same_fields)
    assert seen['written'] == seen['before'], seen
    assert seen['counted'] == seen['before'], seen


def test_a_statistics_run_and_a_second_one_leave_the_digest(world):
    seen = digests_of(world, statistics_runs)
    assert seen['one run'] == seen['before'], seen
    assert seen['two runs'] == seen['before'], seen


def test_a_tag_edit_leaves_the_digest(world):
    seen = digests_of(world, tag_edit)
    assert seen['tagged'] == seen['before'], seen
    assert seen['counted'] == seen['before'], seen


def test_an_update_mode_write_of_the_same_samples_leaves_the_digest_before_the_next_run_and_after_it(world):
    seen = digests_of(world, update_mode_write)
    assert seen['written'] == seen['before'], 'the write moved the digest (its lists had no statistics until the run)'
    assert seen['counted'] == seen['before'], seen


def test_a_description_is_not_among_the_facts_and_leaves_the_digest(world):
    seen = digests_of(world, description)
    assert seen['described'] == seen['before'], seen


# --- Rule 1: what moves it ---


def test_a_write_that_brings_a_new_field_changes_the_digest(world):
    seen = digests_of(world, new_field)
    assert seen['written'] != seen['before'], seen


def test_a_fields_type_changed_changes_the_digest(world):
    seen = digests_of(world, type_changed)
    assert seen['changed'] != seen['before'], seen


def test_a_display_type_changed_changes_the_digest(world):
    seen = digests_of(world, display_type_changed)
    assert seen['changed'] != seen['before'], seen


def test_promoting_changes_the_digest_and_demoting_brings_back_the_one_before(world):
    seen = digests_of(world, promoted_and_demoted)
    assert seen['promoted'] != seen['before'], seen
    assert seen['demoted'] != seen['promoted'], seen
    assert seen['demoted'] == seen['before'], 'the facts are as before the promotion, the digest is not'


def test_an_overlay_record_gaining_a_name_by_a_write_changes_the_digest(world):
    seen = digests_of(world, record_gained_by_write)
    assert seen['written'] != seen['before'], seen


def test_an_overlay_record_gaining_a_name_by_a_statistics_run_changes_the_digest(world):
    seen = digests_of(world, record_gained_by_run)
    assert seen['counted'] != seen['published without them'], seen


def test_an_overlay_record_losing_a_name_by_a_statistics_run_changes_the_digest(world):
    seen = digests_of(world, record_lost_by_run)
    assert seen['counted'] != seen['written'], seen


def test_a_mirror_gaining_a_field_of_its_own_changes_the_digest(world):
    seen = digests_of(world, mirror_own_field)
    assert seen['written'] != seen['before'], seen


# --- Rules 3 and 5: one digest, in the active-jobs answer and on every fields answer, for every reader ---

READS: dict[str, dict[str, Any]] = {
    'the whole sidebar': {},
    'the whole sidebar, filtered, lightning off': {'filters': SCORE_FILTER, 'lightning_mode': False},
    "one section's facet": {'fields': ['note']},
    "the opened sections' facets, filtered and streamed": {
        'filters': SCORE_FILTER,
        'lightning_mode': True,
        'fields': ['note', 'score'],
        'stream': True,
    },
}


def test_the_active_answer_and_every_fields_answer_carry_one_digest_the_same_for_every_reader(world):
    async def scenario(w: World) -> None:
        await plant(w)
        seen: dict[tuple[int, str], str] = {}
        for user in (ADMIN, POWER, GUEST):
            for read, body in READS.items():
                before = await digest(w, user)
                header = await header_digest(w, user, body)
                after = await digest(w, user)
                assert after == before, f'{read} as user {user}: the digest moved while nothing changed'
                assert header == before, f'{read} as user {user}: header {header}, active-jobs answer {before}'
                seen[(user, read)] = header
        assert len(set(seen.values())) == 1, seen

    world(scenario)


# --- Rule 4: a field written while a sidebar answer is made, its overlay records never published ---

# The write the answer meets: a new field, a list of boxes, committed by the samples route's handler.
FRESH = {'filepath': 'g26-fresh.jpg', 'metadata': {'note': 'gamma', 'fresh': [box('truck')]}}


class RacedScan:
    """The sidebar's own scan of the overlay records (label_fields.discover_fields, main's name) wrapped wherever it is
    held, so that FRESH is committed while the answer for dataset D is made: `before`, every scanning call waits for it
    before its scan starts; `after`, the last scanning call in flight commits it once the scan has published. A
    scanning call is one that finds its record unpublished; a call handed its published record is no scan and passes
    through (`published <record>` in `events`), however many there are. `events` says what happened in which order;
    `unpublished` the records the scanning calls found unpublished."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, placement: str) -> None:
        self.placement = placement
        self.events: list[str] = []
        self.unpublished: list[str] = []
        self.write: Optional[asyncio.Task[None]] = None
        self.in_flight = 0
        original = label_fields.discover_fields

        async def wrapped(pool: Any, dataset_id: int, cache: str, cached: Any = None) -> Any:
            if dataset_id != D:
                return await original(pool, dataset_id, cache, cached)
            if cached is not None and cached.get('unique_values') is not None:
                self.events.append(f'published {cache}')
                return await original(pool, dataset_id, cache, cached)
            self.unpublished.append(cache)
            if placement == 'before':
                await self.written()
            self.in_flight += 1
            self.events.append(f'scan {cache}')
            try:
                found = await original(pool, dataset_id, cache, cached)
            finally:
                self.in_flight -= 1
                self.events.append(f'scanned {cache}')
            if placement == 'after' and self.in_flight == 0:
                await self.written()
            return found

        for module in list(sys.modules.values()):
            if getattr(module, '__dict__', {}).get('discover_fields') is original:
                monkeypatch.setattr(module, 'discover_fields', wrapped)

    async def written(self) -> None:
        if self.write is None:
            self.write = asyncio.ensure_future(self.commit())
        await self.write

    async def commit(self) -> None:
        await datasets.add_samples(D, {'samples': [FRESH]}, user=ADMIN_USER)
        self.events.append('written')


async def raced_answer(w: World, monkeypatch: pytest.MonkeyPatch, placement: str) -> tuple[Any, list[str]]:
    """The sidebar's fields answer on a dataset with overlay fields whose records were never published (no statistics
    run, no fields answer before), FRESH committed while it is made; and FRESH's kinds as the server gives them after.
    Checks the premises: the scan was reached, the write landed where `placement` says, and the server then holds the
    new field (a list of boxes) with its record."""
    await w.dataset(D)
    await write(w, [overlay_sample(index) for index in range(2)])
    assert await records(w) == {}, 'premise: the overlay records were published before the answer'
    race = RacedScan(monkeypatch, placement)
    response = await w.call(ADMIN, 'POST', f'/api/datasets/{D}/field-stats', json={})
    assert response.status_code == 200, response.text
    assert race.write is not None and race.write.done(), f'premise: the scan was never reached: {race.events}'
    assert sorted(race.unpublished) == sorted(RECORDS), race.unpublished
    written = race.events.index('written')
    scans = [index for index, event in enumerate(race.events) if event.startswith('scan ')]
    scanned = [index for index, event in enumerate(race.events) if event.startswith('scanned ')]
    if placement == 'before':
        assert written < min(scans), race.events
    else:
        assert written > max(scanned), race.events
    published = await records(w)
    assert sorted(published) == sorted(RECORDS), published
    assert 'fresh' in (published['__detection_fields__'] or []), published
    assert 'fresh' in {fact[0] for fact in await field_facts(w)}
    final = (await kinds(w)).get('fresh', [])
    assert final == ['detections'], final
    return response, final


@pytest.mark.parametrize('placement', ['before', 'after'])
def test_a_field_written_while_an_answer_is_made_is_never_left_out_under_the_digest_that_has_it(
    world,
    monkeypatch,
    placement,
):
    """When the answer does not show the new field with the kind the server gives it afterwards, its X-Fields-Digest
    is not the fields_digest polled afterwards (so the page asks again)."""

    async def scenario(w: World) -> None:
        response, final = await raced_answer(w, monkeypatch, placement)
        assert 'x-fields-digest' in response.headers, f'no X-Fields-Digest: {sorted(response.headers)}'
        header = short_text(response.headers['x-fields-digest'], 'X-Fields-Digest')
        after = await digest(w)
        await kinds(w)
        assert await digest(w) == after, 'the digest moved after the answer while nothing changed'
        shown = sorted(entry['type'] for entry in response.json() if entry['name'] == 'fresh')
        if shown != final:
            assert header != after, f'the answer shows fresh as {shown}, the server as {final}, under its digest'

    world(scenario)


# --- Rule 12a: a dataset being deleted stays readable; the records its scan could not publish have no names ---

DELETING_KINDS = {'weeds': 'class_probabilities', 'boxes': 'detections', 'segs': 'masks', 'heat': 'heatmap'}


def deleting_sample(index: int) -> dict[str, Any]:
    """Class probabilities, a list of boxes, a list of masks and a heatmap."""
    heat = {'type': 'heatmap', 'map_path': f's3://read-only/g26-heat-{index}.npy', 'range': [0, 1]}
    return {'filepath': f'g26-deleting-{index}.jpg', 'metadata': {**overlay_sample(index)['metadata'], 'heat': heat}}


async def deleting_read(w: World, mark: Mark) -> Any:
    """Beside test_dataset_deletion_review.py's test_deleting_dataset_post_reads_and_access_controls: a dataset with
    overlay fields whose records were never published (no statistics run, no fields answer), put into deletion as that
    test does (the deletion asked for, its job cancelled), then one sidebar answer, `mark('before')` just before it.
    Checks what is kept: the dataset is still polled (the active-jobs route answers 200), each field has its overlay
    kind in the answer, and the read changes no statistics row. Returns the answer."""
    await w.dataset(D)
    await write(w, [deleting_sample(index) for index in range(2)])
    assert await records(w) == {}, 'premise: the overlay records were published before the answer'
    submitted = await datasets.delete_dataset(D, ADMIN_USER)
    await job_queue.cancel_job(w.database.pool, submitted['job_id'])
    assert await w.database.fetchval('SELECT deleting FROM datasets WHERE id = $1', D) is True
    polled = await w.call(ADMIN, 'GET', f'/api/datasets/{D}/jobs/active')
    assert polled.status_code == 200, polled.text
    before = await w.database.fetch(ALL_STATISTICS_SQL, D)
    await mark('before')
    response = await w.call(ADMIN, 'POST', f'/api/datasets/{D}/field-stats', json={})
    assert response.status_code == 200, response.text
    shown = {entry['name']: entry['type'] for entry in response.json() if entry['name'] in DELETING_KINDS}
    assert shown == DELETING_KINDS, shown
    assert await w.database.fetch(ALL_STATISTICS_SQL, D) == before, 'the read wrote to dataset_field_stats'
    assert await records(w) == {}, 'the read published an overlay record'
    return response


def test_a_dataset_being_deleted_answers_with_the_digest_of_its_fields_with_no_overlay_record(world):
    """The answer's X-Fields-Digest equals the fields_digest polled after it, and both equal the digest polled before
    the read, while the records were missing: by rule 1 the digest of the same fields with no overlay record, so it
    holds no names of the records the read could not publish."""

    async def scenario(w: World) -> None:
        seen: dict[str, str] = {}

        async def mark(step: str) -> None:
            seen[step] = await digest(w)

        response = await deleting_read(w, mark)
        assert 'x-fields-digest' in response.headers, f'no X-Fields-Digest: {sorted(response.headers)}'
        header = short_text(response.headers['x-fields-digest'], 'X-Fields-Digest')
        after = await digest(w)
        assert header == after, f'header {header}, polled after it {after}'
        assert after == seen['before'], 'the digest names records the read could not publish'

    world(scenario)
