"""What a revert, the comparisons and the status read to bring a version together with the dataset's samples or with
another version: each statement reads the version about once and one sample for each of its rows, whatever the planner's
statistics have seen, and nothing of other versions and datasets. Rows are counted, and never time.

The state is placed by the test: autovacuum is off on both tables, so no automatic ANALYZE comes between, and a large
dataset with a version of its own lies beside, seen by an ANALYZE. The rows are the measured transaction's own counters
(pg_stat_xact_user_tables), which its session has at once: nothing is flushed or waited for. A counter does not show a
statement that reads each table once and then compares every row with every other, so each statement's plan is looked at
too, as it ran (auto_explain): what its busiest step goes through. No statement here asks for parallel workers, whose
rows another session would count. Each case prints what every statement read (-s)."""

import asyncio
import json
import os
import re
from collections import Counter
from contextlib import asynccontextmanager

import pytest

from backend.routers import versions
from backend.tests import test_field_registry_postgres as registry_helpers

registry_database = registry_helpers.registry_database
USER = registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
# The ordinary state first: whoever makes a version and goes back to it within the minute, however old the dataset.
VERSION_NOT_SEEN, NOT_SEEN, SEEN = 'the version not seen', 'neither seen', 'both seen'
STATES = [VERSION_NOT_SEEN, NOT_SEEN, SEEN]
EACH, BESIDE = 2, 30_000  # the objects of an image; the other dataset's samples
SMALL, LARGE = 1000, 2000  # images of the dataset at work
# (state, images, whether the other dataset has objects): without any, the planner takes the indexes of objects for
# nearly empty in a dataset it has not seen.
PLACES = [
    *((state, images, True) for state in STATES for images in (SMALL, LARGE)),
    *((state, LARGE, False) for state in STATES),
]
SO_FAR = """
    SELECT relname, (seq_tup_read + idx_tup_fetch)::bigint FROM pg_stat_xact_user_tables
     WHERE relid IN ('samples'::regclass, 'version_snapshots'::regclass)
    UNION ALL
    SELECT 'written', (n_tup_ins + n_tup_upd + n_tup_del)::bigint FROM pg_stat_xact_user_tables
     WHERE relid = 'samples'::regclass"""
MEASURED = """
    LOAD 'auto_explain';
    SET auto_explain.log_min_duration = 0;
    SET auto_explain.log_analyze = on;
    SET auto_explain.log_timing = off;
    SET auto_explain.log_format = json;
    SET auto_explain.log_level = notice;
    SET auto_explain.log_parameter_max_length = 0;
    SET max_parallel_workers_per_gather = 0;
    SET statement_timeout = '5min';
    SET random_page_cost = """


def busiest(plan):
    """The rows the busiest step of a plan goes through, those it leaves out included, each time it runs; and whether
    a step compares each row, one by one, with an array made while the statement runs."""
    left_out = ('Rows Removed by Filter', 'Rows Removed by Join Filter', 'Rows Removed by Index Recheck')
    rows = (plan.get('Actual Rows', 0) + sum(plan.get(name, 0) for name in left_out)) * plan.get('Actual Loops', 0)
    array = bool(re.search(r'(ANY|ALL) \(\(InitPlan', plan.get('Filter', '') + plan.get('Join Filter', '')))
    inner = [busiest(step) for step in plan.get('Plans', ())]
    return max([rows, *(more for more, _ in inner)]), any([array, *(one for _, one in inner)])


def joins(plan):
    """The kinds of its joins: Inner, Left, Anti, Full."""
    kinds = {plan['Join Type']} if 'Join Type' in plan else set()
    return kinds.union(*(joins(step) for step in plan.get('Plans', ())))


class Watched:
    """A connection that notes what each statement of a transaction reads of the two tables and writes of the samples,
    and its plan as it ran."""

    def __init__(self, connection):
        self.connection = connection
        self.told: list[tuple[str, Counter]] = []
        self.steps: dict[str, tuple] = {}
        self.joins: dict[str, set] = {}

    def __getattr__(self, name):
        return getattr(self.connection, name)

    def plan(self, _, message):
        text = str(message.message)
        if text.startswith('duration') and 'plan:' in text:
            plan = json.loads(text.split('plan:', 1)[1])
            before = self.steps.get(plan['Query Text'], (0, False))
            self.steps[plan['Query Text']] = max(before, busiest(plan['Plan']))
            self.joins[plan['Query Text']] = joins(plan['Plan'])

    async def _noted(self, send, query, *args, **kwargs):
        if not self.connection.is_in_transaction():
            return await send(query, *args, **kwargs)
        before = Counter(dict(await self.connection.fetch(SO_FAR)))
        done = await send(query, *args, **kwargs)
        self.told.append((query, Counter(dict(await self.connection.fetch(SO_FAR))) - before))
        return done

    async def execute(self, query, *args, **kwargs):
        return await self._noted(self.connection.execute, query, *args, **kwargs)

    async def fetch(self, query, *args, **kwargs):
        return await self._noted(self.connection.fetch, query, *args, **kwargs)

    async def fetchrow(self, query, *args, **kwargs):
        return await self._noted(self.connection.fetchrow, query, *args, **kwargs)

    async def fetchval(self, query, *args, **kwargs):
        return await self._noted(self.connection.fetchval, query, *args, **kwargs)


class Watching:
    """The pool, each of whose connections is watched and plans at the page cost given."""

    def __init__(self, pool, page):
        self.pool, self.page = pool, page
        self.watched: list[Watched] = []

    def __getattr__(self, name):
        return getattr(self.pool, name)

    @asynccontextmanager
    async def _acquired(self, *args, **kwargs):
        async with self.pool.acquire(*args, **kwargs) as connection:
            await connection.execute(MEASURED + self.page)
            one = Watched(connection)
            self.watched.append(one)
            connection.add_log_listener(one.plan)
            try:
                yield one
                await asyncio.sleep(0)  # the last plan is handed over by the loop
            finally:
                connection.remove_log_listener(one.plan)

    def acquire(self, *args, **kwargs):
        return self._acquired(*args, **kwargs)


@asynccontextmanager
async def watched(database, page='4'):
    """The connections used inside it, each with what its statements read."""
    pool = database.pool
    database.pool = watching = Watching(pool, page)
    try:
        yield watching.watched
    finally:
        database.pool = pool


@asynccontextmanager
async def asked(database, page='4'):
    """The same for what a page asks: one transaction, which the module's own `db` asks on as well."""
    async with watched(database, page) as connections, database.pool.acquire() as connection:
        async with connection.transaction(isolation='repeatable_read'):
            for name in ('execute', 'fetch', 'fetchrow', 'fetchval'):
                setattr(database, name, getattr(connection, name))
            try:
                yield connections, connection
            finally:
                for name in ('execute', 'fetch', 'fetchrow', 'fetchval'):
                    delattr(database, name)


def held_to_the_rule(what, connections, version_rows, live, times=1):
    """Every statement reads at most `times` a version's rows of version_snapshots, about the dataset's rows of samples
    (and a few for each row it writes), and has no step that goes through more than that. All together, and written."""
    every: Counter[str] = Counter()
    lines, wrong = [], []
    rows = max(version_rows, live)
    for one in connections:
        for query, read in one.told:
            every.update(read)
            assert query in one.steps or not read, f'no plan was told: {query}'
            step, array = one.steps.get(query, (0, False))
            name = ' '.join(query.split())[:110]
            if sum(read.values()) >= 100 or step >= rows:
                lines.append(
                    f'ROWS {what} | {read["version_snapshots"]:,} / {read["samples"]:,}, written {read["written"]:,}, '
                    f'busiest step {int(step):,} | {name}',
                )
            if (
                read['version_snapshots'] > times * version_rows
                or read['samples'] > 1.02 * rows + 4 * read['written']
                or step > (times + 2) * rows
                or array
            ):
                wrong.append((name, dict(read), step, array))
    print(f'\nROWS {what} | in all | {every["version_snapshots"]:,} / {every["samples"]:,}', *lines, sep='\n')
    assert not wrong, wrong
    return every


def brought_together_by_full_joins(connections, words):
    """Whatever the rows: every statement with these words in it kept its full join, which PostgreSQL never loops. A
    condition that needs a row of one side makes it an ordinary join, right or wrong by what the planner expects."""
    found = [(query, one.joins[query]) for one in connections for query, _ in one.told if words in query]
    assert found and all('Full' in kinds for _, kinds in found), found


# --- The state ---


async def by_setup(database, *statements, past_triggers=False):
    async with registry_helpers.bulk_setup(database) as connection:
        await connection.execute('SET LOCAL max_parallel_workers_per_gather = 0')
        if past_triggers:
            await connection.execute('ALTER TABLE samples DISABLE TRIGGER USER')
            await connection.execute('SET LOCAL plan_cache_mode = force_generic_plan')
        for statement in statements:
            await connection.execute(statement)
        if past_triggers:
            await connection.execute('ALTER TABLE samples ENABLE TRIGGER USER')


async def fill(database, dataset_id, images, each, name):
    """Images and then their objects, written past the triggers with the links the triggers would make."""
    first = await database.fetchval('SELECT COALESCE(max(id), 0) + 1 FROM samples')
    await by_setup(
        database,
        f"""INSERT INTO samples (id, dataset_id, filepath, media_type, tags, metadata)
            SELECT {first} + g, {dataset_id}, 's3://{name}/' || g, 'image', '{{x}}', '{{"n": 1}}'
              FROM generate_series(0, {images} - 1) g""",
        f"""INSERT INTO samples (id, dataset_id, filepath, media_type, metadata, parent_id)
            SELECT {first} + {images} + g * {each} + k, {dataset_id}, 's3://{name}/' || g || '-' || k, 'object',
                   jsonb_build_object('parent_id', {first} + g), {first} + g
              FROM generate_series(0, {images} - 1) g, generate_series(0, {each} - 1) k""",
        "SELECT setval('samples_id_seq', (SELECT max(id) FROM samples))",
        past_triggers=True,
    )
    return first


async def analyse(database):
    for table in ('samples', 'version_snapshots'):
        await by_setup(database, f'ANALYZE {table}')


async def saved(name):
    return (await versions.create_version(1, versions.CreateVersionRequest(name=name)))['id']


async def placed(database, state, images, objects_beside=True, since_the_older=None):
    """Dataset 1 with an older version and the one it goes back to, beside the large one. Returns the first image's id
    and both versions'."""
    for table in ('samples', 'version_snapshots'):
        await database.execute(f'ALTER TABLE {table} SET (autovacuum_enabled = false)')
    await database.execute(
        """INSERT INTO dataset_fields (dataset_id, field_name, field_type)
           SELECT d, name, 'number' FROM generate_series(1, 2) d, unnest(ARRAY['n', 'parent_id']) name""",
    )
    await fill(database, 2, BESIDE // (1 + EACH) if objects_beside else BESIDE, EACH if objects_beside else 0, 'beside')
    await by_setup(
        database,
        """INSERT INTO dataset_versions (dataset_id, name, sample_count, include_metadata, snapshot_format)
           SELECT 2, 'theirs', count(*), TRUE, 3 FROM samples WHERE dataset_id = 2""",
        """INSERT INTO version_snapshots (version_id, sample_id, metadata_hash, metadata, tags, filepath, media_type)
           SELECT v.id, s.id, md5(s.metadata::text), s.metadata, s.tags, s.filepath, s.media_type
             FROM samples s, dataset_versions v WHERE s.dataset_id = 2 AND v.name = 'theirs'""",
    )
    await analyse(database)
    first = await fill(database, 1, images, EACH, 'own')
    older = await saved('older')
    if state == VERSION_NOT_SEEN:
        await analyse(database)
    if since_the_older:
        await since_the_older(database, first, images)
    before = await saved('before')
    if state == SEEN:
        await analyse(database)
    return first, older, before


# --- What changed since ---


async def nothing(database, first, images):
    pass


async def one_object_deleted(database, first, images):
    await by_setup(database, f'DELETE FROM samples WHERE id = {first + images + 7}')


async def one_image_deleted(database, first, images):
    await by_setup(database, f'DELETE FROM samples WHERE id = {first + 5}')


async def the_objects_deleted(database, first, images):
    await by_setup(database, "DELETE FROM samples WHERE dataset_id = 1 AND media_type = 'object'")


async def as_many_added(database, first, images):
    await fill(database, 1, images, EACH, 'added')


async def some_of_everything(database, first, images):
    """Edits, a deleted image with its objects, images added with objects, and objects of the version moved to one."""
    added = await fill(database, 1, 50, EACH, 'added')
    await by_setup(
        database,
        f"UPDATE samples SET tags = '{{b,a}}' WHERE id BETWEEN {first} AND {first + 9}",
        f"""UPDATE samples SET metadata = metadata || '{{"n": 2}}' WHERE id BETWEEN {first + 5} AND {first + 19}""",
        f'DELETE FROM samples WHERE id = {first + 30}',
        f"""UPDATE samples SET metadata = jsonb_build_object('parent_id', {added})
             WHERE dataset_id = 1 AND parent_id BETWEEN {first + 40} AND {first + 44}""",
        f'UPDATE samples SET heading = 3 WHERE id = {first + 60}',
    )


# Each: the change, restore_deleted, exact_membership; the rows it writes (edited, brought back, deleted), by how many
# images there are; and what the whole revert read of version_snapshots and of the samples, in the version's rows, while
# the planner chose its joins, in its best state: seen by an ANALYZE, and without the samples of other datasets it read
# then. The ceiling is that and once the version more in each: the count of its samples still there is a statement of
# its own.
CHANGES = {
    'nothing changed': (nothing, False, False, lambda images: 0, (2, 5)),
    'one object deleted': (one_object_deleted, True, False, lambda images: 1, (2, 5.67)),
    'one image deleted with its objects': (one_image_deleted, True, False, lambda images: 3, (2, 5.67)),
    'one object deleted, exact': (one_object_deleted, False, True, lambda images: 1, (5, 7.33)),
    'the objects deleted': (the_objects_deleted, True, False, lambda images: 2 * images, (2, 4.33)),
    'as many added, exact': (as_many_added, False, True, lambda images: 3 * images, (5, 10.33)),
    'some of everything': (some_of_everything, False, False, lambda images: 31, (2, 5.08)),
    'some of everything, exact': (some_of_everything, False, True, lambda images: 194, (5, 7.4)),
}


@pytest.mark.parametrize('state,images,objects_beside', PLACES)
def test_a_revert_reads_the_version_once_a_statement_and_writes_what_differs(
    registry_database,
    state,
    images,
    objects_beside,
):
    rows = images * (1 + EACH)

    async def scenario(database):
        first, _, before = await placed(database, state, images, objects_beside)
        for name, (change, restore_deleted, exact, wrote, (version_times, sample_times)) in CHANGES.items():
            await change(database, first, images)
            live = await database.fetchval('SELECT count(*) FROM samples WHERE dataset_id = 1')
            async with watched(database, '1.1' if images == SMALL else '4') as connections:
                answer = await versions.revert_to_version(
                    1,
                    before,
                    restore_deleted=restore_deleted,
                    exact_membership=exact,
                    user=USER,
                )
            what = f'revert, {name}, {images * EACH:,} objects{"" if objects_beside else ", none beside"}, {state}'
            every = held_to_the_rule(what, connections, rows, live)
            assert every['written'] == wrote(images), answer
            assert every['version_snapshots'] <= (version_times + 1) * rows
            assert every['samples'] <= 1.05 * (sample_times + 1) * rows
            if name == 'some of everything':  # its additions stay
                await by_setup(database, "DELETE FROM samples WHERE dataset_id = 1 AND filepath LIKE 's3://added/%'")
                await versions.revert_to_version(1, before, restore_deleted=True, user=USER)
            there = await versions.diff_current(1, before)
            assert (there['added'], there['removed'], there['modified'], there['unchanged']) == (0, 0, 0, rows)

    registry_database(scenario)


@pytest.mark.parametrize('objects_beside', [True, False])
def test_an_exact_revert_after_one_deleted_sample_has_no_step_that_compares_all_with_all(
    registry_database,
    objects_beside,
):
    """At 12,000 samples the planner used to read each table once here and then compare every sample with every row of
    the version, in memory, where no counter shows it."""
    images = 4000
    rows = images * (1 + EACH)

    async def scenario(database):
        first, _, before = await placed(database, VERSION_NOT_SEEN, images, objects_beside)
        await one_object_deleted(database, first, images)
        async with watched(database) as connections:
            answer = await versions.revert_to_version(1, before, exact_membership=True, user=USER)
        assert (answer['samples_restored'], answer['samples_removed']) == (1, 0)
        what = f'revert, one object deleted, exact, {images * EACH:,} objects, {objects_beside=}, {VERSION_NOT_SEEN}'
        held_to_the_rule(what, connections, rows, rows)

    registry_database(scenario)


def test_a_small_revert_marks_neither_table_as_read_from_end_to_end(registry_database):
    """A revert is SERIALIZABLE: a table marked so conflicts with whatever another transaction writes in it, another
    dataset's revert included. Above some thirty pages of a table a transaction marks the whole of it in any case."""
    marked = """SELECT DISTINCT relation::regclass::text AS name FROM pg_locks
                 WHERE mode = 'SIReadLock' AND locktype = 'relation' AND pid = pg_backend_pid()
                   AND relation IN ('samples'::regclass, 'version_snapshots'::regclass)"""

    async def scenario(database):
        found, repair = [], versions._repair_restored

        async def at_the_end(connection, dataset_id):
            answer = await repair(connection, dataset_id)
            found.append([row['name'] for row in await connection.fetch(marked)])
            return answer

        first, _, before = await placed(database, SEEN, 60)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(versions, '_repair_restored', at_the_end)
            for change, exact in ((one_object_deleted, True), (one_image_deleted, False), (as_many_added, True)):
                await change(database, first, 60)
                await versions.revert_to_version(1, before, restore_deleted=True, exact_membership=exact, user=USER)
        assert found == [[], [], []]

    registry_database(scenario)


# --- The comparison with the dataset as it is, and the status ---


def ids(rows):
    return [row['sample_id'] for row in rows]


async def kept_by(connection, selected):
    """The samples a page's "select them all" put aside, by the token it answered with."""
    query = 'SELECT sample_id FROM region_selections WHERE token = $1 ORDER BY sample_id'
    found = ids(await connection.fetch(query, selected['token']))
    assert len(found) == selected['total']
    return found


async def live_differences(database, first, images):
    """Which samples some_of_everything added, removed and changed since: by the ids it chose."""
    added = await database.fetch(
        "SELECT id AS sample_id FROM samples WHERE dataset_id = 1 AND filepath LIKE 's3://added/%' ORDER BY id",
    )
    objects = first + images
    moved = [objects + number * EACH + k for number in range(40, 45) for k in range(EACH)]
    return {
        'added': ids(added),
        'removed': [first + 30, *(objects + 30 * EACH + k for k in range(EACH))],
        'modified': sorted([*range(first, first + 20), *moved, first + 60]),
    }


@pytest.mark.parametrize('state,images,objects_beside', PLACES)
def test_the_comparison_and_its_lists_read_the_version_and_the_dataset_once(
    registry_database,
    state,
    images,
    objects_beside,
):
    rows = images * (1 + EACH)

    async def scenario(database):
        first, _, before = await placed(database, state, images, objects_beside)
        await some_of_everything(database, first, images)
        expected = await live_differences(database, first, images)
        live = rows + len(expected['added']) - len(expected['removed'])
        for page in ('4', '1.1'):
            async with asked(database, page) as (connections, connection):
                counted = await versions._diff_current(connection, 1, before)
                for kind, sample_ids in expected.items():
                    assert counted[kind] == len(sample_ids)
                    for limit in (10_000, 5):
                        listed = await versions.diff_current_samples(1, before, kind, limit)
                        assert listed['sample_ids'] == sample_ids[:limit]
                    selected = await versions.diff_current_select(1, before, kind)
                    assert await kept_by(connection, selected) == sample_ids
                    of_the_version = [] if kind == 'added' else sample_ids
                    shown = await versions.get_version_samples(1, before, change_type=kind)
                    assert (shown['sample_ids'], shown['total']) == (of_the_version[:100], len(of_the_version))
            assert counted['unchanged'] == rows - len(expected['removed']) - len(expected['modified'])
            # A version's samples kept to a change ask the version twice: for them, and for the change.
            held_to_the_rule(f'comparison, {images * EACH:,} objects, {state}, {page}', connections, rows, live, 2)

    registry_database(scenario)


@pytest.mark.parametrize('state,images,objects_beside', PLACES)
def test_the_status_reads_both_once_and_stops_at_the_first_difference(registry_database, state, images, objects_beside):
    rows = images * (1 + EACH)

    async def scenario(database):
        _, _, before = await placed(database, state, images, objects_beside)
        for page in ('4', '1.1'):
            async with asked(database, page) as (connections, _):
                status = await versions._version_status(database, 1)
            assert status['current_version']['id'] == before and not status['has_changes']
            what = f'status, {images * EACH:,} objects, {state}, {page}'
            held_to_the_rule(f'{what}, nothing changed', connections, rows, rows, 2)  # its rows, and how many
        await by_setup(database, "UPDATE samples SET tags = '{y}' WHERE dataset_id = 1")
        async with asked(database) as (connections, _):
            assert (await versions._version_status(database, 1))['has_changes']
        every = held_to_the_rule(f'{what}, all changed', connections, rows, rows, 2)
        # Two versions looked at, a sample or two of each; and the count of the dataset's samples.
        assert every['version_snapshots'] <= 10 and every['samples'] <= rows + 10

    registry_database(scenario)


# --- Two versions, and a version's samples kept to those of a change or of a view ---


async def kept_of(database, version_id):
    return {
        row['sample_id']: (row['metadata_hash'], sorted(row['tags'] or []), row['media_type'], row['heading'])
        for row in await database.fetch('SELECT * FROM version_snapshots WHERE version_id = $1', version_id)
    }


@pytest.mark.parametrize('state,images,objects_beside', PLACES)
def test_two_versions_are_read_once_each(registry_database, state, images, objects_beside):
    """In the ordinary state the older one is seen and the new one is not."""
    rows = images * (1 + EACH)
    only_images = {'viewStages': [{'type': 'filter', 'filter': {'field': 'n', 'operator': '>=', 'value': 1}}]}

    async def scenario(database):
        await database.execute(
            """INSERT INTO views (dataset_id, user_id, name, slug, content, is_public)
               VALUES (1, 1, 'images', 'images', $1, TRUE)""",
            only_images,
        )
        _, older, newer = await placed(database, state, images, objects_beside, some_of_everything)
        a, b = await kept_of(database, older), await kept_of(database, newer)
        expected = {
            'added': sorted(b.keys() - a.keys()),
            'removed': sorted(a.keys() - b.keys()),
            'modified': sorted(one for one in a.keys() & b.keys() if a[one] != b[one]),
        }
        assert [len(found) for found in expected.values()] == [150, 3, 31]
        viewed = sorted(one for one in b if b[one][2] == 'image')
        for page in ('4', '1.1'):
            async with asked(database, page) as (connections, connection):
                counted = await versions._diff_versions(connection, 1, older, newer)
                assert counted['unchanged'] == len(a.keys() & b.keys()) - len(expected['modified'])
                for kind, found in expected.items():
                    assert counted[kind] == len(found)
                    for limit in (10_000, 5):
                        listed = await versions.diff_samples(1, older, newer, kind, limit)
                        assert listed['sample_ids'] == found[:limit]
                    selected = await versions.diff_pair_select(1, older, newer, kind)
                    assert await kept_by(connection, selected) == found
            what = f'{images * EACH:,} objects, {state}, {page}'
            held_to_the_rule(f'pair, {what}', connections, max(len(a), len(b)), 0, 2)
            brought_together_by_full_joins(connections, 'FROM version_snapshots WHERE version_id = $2')
            async with asked(database, page) as (connections, _):
                for kind, found in expected.items():
                    of = sorted(set(found) & b.keys())
                    change = {'change_type': kind, 'diff_base': older, 'diff_target': newer}
                    shown = await versions.get_version_samples(1, newer, **change)
                    assert (shown['sample_ids'], shown['total']) == (of[:100], len(of))
                    whole = await versions.get_version_samples(1, newer, limit=5, offset=2, full=True, **change)
                    assert [item['id'] for item in whole['items']] == of[2:7]
                shown = await versions.get_version_samples(1, newer, view='images')
                assert (shown['sample_ids'], shown['total']) == (viewed[:100], len(viewed))
                both = await versions.get_version_samples(1, newer, view='images', q='s3://added', after_id=viewed[-10])
                assert (both['sample_ids'], both['total']) == (viewed[-9:], 50)
            held_to_the_rule(f"a version's samples, {what}", connections, max(len(a), len(b)), rows, 3)
            brought_together_by_full_joins(connections, 'kept_0')

    registry_database(scenario)
