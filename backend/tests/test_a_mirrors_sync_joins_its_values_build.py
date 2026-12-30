"""A mirror's sync joins the values it brings into the kept lists of values (follower_sync.join_kept_lists), so that the
sidebar has them before the next statistics run. One test database plays both parts, as in test_follower_sync.py:
dataset 1 is the primary's. What a list should hold is what a statistics run of the mirror then makes of it."""

import os
from typing import Any

import pytest

from backend import field_registry, follower_sync, statistics_measure
from backend.routers import datasets, followers
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests import test_follower_sync
from backend.tests.statistics_helpers import run_refresh
from backend.tests.test_upload_reads_its_own_rows_build import without_autovacuum

registry_database = registry_helpers.registry_database
USER = registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
BOX = {'bbox': [0, 0, 1, 1]}
KNOWN: dict[str, Any] = {
    'media_type': 'image',
    'tags': ['day'],
    'reviewed': ['ada'],
    'color': 'red',
    'code': 7,
    'flag': True,
    'label': 'car',
    'mask': 'road',
    'taken': '2026-05-01T00:00:00Z',
}
NEW = {
    'media_type': 'video',
    'tags': ['night'],
    'reviewed': ['bob'],
    'color': 'blue',
    'code': 12.5,
    'flag': False,
    'label': 'truck',
    'mask': 'sky',
    'taken': '2026-09-01T00:00:00Z',
}
# What NEW adds to each kept list, beside KNOWN's.
LISTS = {
    'media_type': ['image', 'video'],
    'tags': ['day', 'night'],
    'reviewed': ['ada', 'bob'],
    'color': ['blue', 'red'],
    'code': ['12.5', '7'],
    'flag': ['false', 'true'],
    'boxes.label': ['car', 'truck'],
    'segmentation.labels': ['road', 'sky'],
}


def a_sample(path, **changed):
    values = {**KNOWN, **changed}
    return {
        'filepath': f's3://images/{path}',
        'media_type': values['media_type'],
        'tags': values['tags'],
        'array_fields': {'reviewed': values['reviewed']},
        'metadata': {
            **{name: values[name] for name in ('color', 'code', 'flag', 'taken')},
            'boxes': [{'label': values['label'], **BOX}, {**BOX}],
            'segmentation': {'maskPath': 'm.png', 'labels': [values['mask']]},
        },
    }


async def upload(*samples):
    return (await datasets.add_samples(1, {'samples': list(samples)}, user=USER))['ids']


async def kept_lists(database, dataset_id):
    """Each kept row: its identity, its list and whether that says it is complete."""
    rows = await database.fetch(
        'SELECT field_name, xmin::text AS identity, unique_values, values_complete FROM dataset_field_stats '
        'WHERE dataset_id = $1',
        dataset_id,
    )
    return {row['field_name']: (row['identity'], row['unique_values'], row['values_complete']) for row in rows}


async def on_the_page(dataset_id):
    fields = await datasets._get_dataset_field_stats_impl(dataset_id, None)
    return {field['name']: field for field in fields}


def lists_of(kept):
    """The lists without their rows' identities, in no order: a run and a page order them each their way."""
    return {name: (values and sorted(values), complete) for name, (_, values, complete) in kept.items()}


async def a_counted_mirror(monkeypatch, database, *samples):
    """A mirror of the primary's dataset, every list counted and complete. (its id, what brings it up to date)."""
    _, link_id = await test_follower_sync.setup(monkeypatch, database)
    await datasets.create_array_field(1, datasets.CreateArrayFieldRequest(field_name='reviewed'), user=USER)
    first = (await upload(*(samples or [a_sample('a.jpg'), a_sample('b.jpg')])))[0]
    await upload({'filepath': 's3://images/object.jpg', 'metadata': {'parent_id': first}})
    await database.execute("UPDATE dataset_fields SET display_type = 'enum' WHERE field_name = 'code'")
    follower = await database.fetchval('SELECT id FROM followers')
    await followers.follow_dataset(follower, 1, followers.FollowOptions(), user=USER)

    async def sync():
        result = await test_follower_sync.sync(database, link_id)
        assert result.result == {'failed': [], 'waiting': 0}, result

    await sync()
    mirror = (await test_follower_sync.mirror_of(database))['dataset_id']
    await run_refresh(database, mirror)
    # A datetime's two bounds never say complete.
    kept = await kept_lists(database, mirror)
    assert {name for name, (_, _, complete) in kept.items() if not complete} <= {'taken'}, kept
    return mirror, sync


async def changed_rows(database, mirror, before):
    after = await kept_lists(database, mirror)
    assert after.keys() == before.keys()
    return {name for name in after if after[name] != before[name]}


async def as_a_run_counts(database, mirror):
    """The kept lists are what a run of the mirror, every block measured anew, makes of them. (A datetime's two bounds
    wait for the run.)"""
    kept = lists_of(await kept_lists(database, mirror))
    await run_refresh(database, mirror, force=True)
    counted = lists_of(await kept_lists(database, mirror))
    assert {**kept, 'taken': None} == {**{name: counted[name] for name in kept}, 'taken': None}


def test_a_sync_joins_its_new_values_into_every_kind_of_list(monkeypatch, registry_database):
    async def scenario(database):
        mirror, sync = await a_counted_mirror(monkeypatch, database)
        before = await kept_lists(database, mirror)
        await upload(a_sample('new.mp4', **NEW))
        await sync()
        kept = lists_of(await kept_lists(database, mirror))
        assert {name: kept[name] for name in LISTS} == {name: (values, True) for name, values in LISTS.items()}
        # The two bounds of a datetime are no list of values: nothing is joined to them.
        assert await changed_rows(database, mirror, before) == set(LISTS)
        page = await on_the_page(mirror)
        for name, values in LISTS.items():
            if name != 'flag':  # the page is sent no values of a boolean
                assert (sorted(page[name]['values']), page[name]['values_complete']) == (values, True), page[name]
        await as_a_run_counts(database, mirror)

    registry_database(scenario)


def test_a_sync_of_known_values_leaves_every_list_as_it_was(monkeypatch, registry_database):
    async def scenario(database):
        mirror, sync = await a_counted_mirror(monkeypatch, database)
        before = await kept_lists(database, mirror)
        await upload(a_sample('c.jpg'))
        await sync()
        assert await database.fetchval('SELECT count(*) FROM samples WHERE dataset_id = $1', mirror) == 4
        assert await changed_rows(database, mirror, before) == set()  # not one row was written

    registry_database(scenario)


@pytest.mark.parametrize('changed', [{'color': 'blue'}, {'label': 'truck'}, {'tags': ['day', 'night']}])
def test_one_new_value_changes_its_own_list_alone(monkeypatch, registry_database, changed):
    async def scenario(database):
        mirror, sync = await a_counted_mirror(monkeypatch, database)
        before = await kept_lists(database, mirror)
        await upload(a_sample('c.jpg', **changed))
        await sync()
        name = 'boxes.label' if 'label' in changed else next(iter(changed))
        assert await changed_rows(database, mirror, before) == {name}
        assert lists_of(await kept_lists(database, mirror))[name] == (LISTS[name], True)

    registry_database(scenario)


def test_a_change_of_a_sample_the_mirror_has_joins_its_new_value(monkeypatch, registry_database):
    async def scenario(database):
        mirror, sync = await a_counted_mirror(monkeypatch, database)
        first = await database.fetchval('SELECT min(id) FROM samples WHERE dataset_id = 1')
        edit = datasets.SampleUpdate(metadata={'color': 'blue'}, tags=['night'])
        await datasets.update_sample(1, first, edit, user=USER)
        await sync()
        kept = lists_of(await kept_lists(database, mirror))
        assert (kept['color'], kept['tags']) == ((['blue', 'red'], True), (['day', 'night'], True))

    registry_database(scenario)


@pytest.mark.parametrize('name, limit, keeps', [('color', 100, False), ('code', 100, True), ('tags', 200, True)])
def test_a_list_past_its_limit_is_no_longer_complete(monkeypatch, registry_database, name, limit, keeps):
    """The limit and what is left past it are the statistics' own: of a text field nothing, else the first values."""

    async def scenario(database):
        mirror, sync = await a_counted_mirror(monkeypatch, database)
        there = [str(1000 + n) for n in range(limit - 1)]
        await database.execute(
            'UPDATE dataset_field_stats SET unique_values = $3 WHERE dataset_id = $1 AND field_name = $2',
            mirror,
            name,
            there,
        )
        known = str(KNOWN['tags'][0] if name == 'tags' else KNOWN[name])  # the sync reads the whole block again
        await upload(a_sample('c.jpg'))
        await sync()
        full = sorted([*there, known])
        assert (await kept_lists(database, mirror))[name][1:] == (full, True)
        one_more: Any = {'color': 'blue', 'code': 1, 'tags': ['night']}[name]
        await upload(a_sample('d.jpg', **{name: one_more}))
        await sync()
        more = str(one_more[0] if name == 'tags' else one_more)
        left = sorted([*full, more])[:limit] if keeps else None
        assert (await kept_lists(database, mirror))[name][1:] == (left, False)
        # And what was not complete stays so.
        await upload(a_sample('e.jpg', **NEW))
        await sync()
        assert (await kept_lists(database, mirror))[name][2] is False

    registry_database(scenario)


def test_a_list_that_is_not_complete_gets_the_values_and_stays_so(monkeypatch, registry_database):
    async def scenario(database):
        mirror, sync = await a_counted_mirror(monkeypatch, database)
        await database.execute('UPDATE dataset_field_stats SET values_complete = FALSE WHERE dataset_id = $1', mirror)
        await upload(a_sample('new.mp4', **NEW))
        await sync()
        kept = lists_of(await kept_lists(database, mirror))
        assert {name: kept[name] for name in LISTS} == {name: (values, False) for name, values in LISTS.items()}

    registry_database(scenario)


def test_the_first_list_of_boxes_reaches_the_overlay_record(monkeypatch, registry_database):
    """The feed brings the samples before the field's definition: the record has the field from the samples on."""

    async def scenario(database):
        plain = {'filepath': 's3://images/plain.jpg', 'metadata': {'color': 'red'}}
        mirror, sync = await a_counted_mirror(monkeypatch, database, plain)
        before = await kept_lists(database, mirror)
        assert before['__detection_fields__'][1:] == before['__heatmap_fields__'][1:] == ([], True)
        heat = {'type': 'heatmap', 'maskPath': 'h.png'}
        metadata = {'color': 'red', 'boxes': [{'label': 'car', **BOX}], 'heat': heat}
        await upload({'filepath': 's3://images/boxes.jpg', 'metadata': metadata})
        await sync()
        assert await changed_rows(database, mirror, before) == {'__detection_fields__', '__heatmap_fields__'}
        kept = await kept_lists(database, mirror)
        assert kept['__detection_fields__'][1:] == (['boxes'], True)
        assert kept['__heatmap_fields__'][1:] == (['heat'], True)
        page = await on_the_page(mirror)
        assert (page['boxes']['type'], page['heat']['type']) == ('detections', 'heatmap')
        assert (page['boxes.label']['values'], page['boxes.label']['values_complete']) == (['car'], True)
        await as_a_run_counts(database, mirror)

    registry_database(scenario)


def test_a_list_from_before_the_fields_definition_gets_the_values(monkeypatch, registry_database):
    """A field that the primary dropped and has again: its definition here went, its kept row waits for the next run to
    go too, and the samples come before the definition does."""

    async def scenario(database):
        mirror, sync = await a_counted_mirror(monkeypatch, database)
        await database.execute(
            """INSERT INTO dataset_field_stats (dataset_id, field_name, field_type, unique_values, values_complete)
               VALUES ($1, 'farm', 'string', '{north}', TRUE), ($1, 'row', 'number', '{1}', TRUE)""",
            mirror,
        )
        sample = a_sample('c.jpg')
        sample['metadata'].update(farm='south', row=2)
        await upload(sample)
        await sync()
        page = await on_the_page(mirror)
        assert (page['farm']['values'], page['farm']['values_complete']) == (['north', 'south'], True)
        assert (await kept_lists(database, mirror))['row'][1:] == (['1', '2'], True)

    registry_database(scenario)


def test_the_mirrors_own_fields_are_not_touched(monkeypatch, registry_database):
    """Also where an older primary has a metadata key by the name of one."""

    async def scenario(database):
        mirror, sync = await a_counted_mirror(monkeypatch, database)
        sample_id = await database.fetchval('SELECT min(id) FROM samples WHERE dataset_id = $1', mirror)
        for edit in ({'metadata': {'@local.note': 'mine', '@local.row': 3}}, {'array_fields': {'@local.tags': ['x']}}):
            await datasets.update_sample(mirror, sample_id, datasets.SampleUpdate(**edit), user=USER)
        await run_refresh(database, mirror)
        await database.execute(
            """UPDATE dataset_field_stats SET unique_values = NULL, values_complete = FALSE
               WHERE dataset_id = $1 AND field_name = '@local.row'""",
            mirror,
        )
        before = await kept_lists(database, mirror)
        own = {'@local.note', '@local.row', '@local.tags'}
        assert own <= before.keys()
        call = follower_sync.call

        async def older(client, method, path, **sent):
            answer = await call(client, method, path, **sent)
            if path.endswith('/blocks/samples'):
                for sample in answer['samples']:
                    sample['metadata'].update({'@local.note': 'theirs', '@local.row': 4, '@local.tags': ['theirs']})
            return answer

        monkeypatch.setattr(follower_sync, 'call', older)
        await upload(a_sample('new.mp4', **NEW))
        await sync()
        assert await changed_rows(database, mirror, before) == set(LISTS)

    registry_database(scenario)


# --- A page that counts a list meanwhile -----------------------------------------------------------------------------

MEASURED = ['media_type', 'tags', 'reviewed', 'boxes.label', 'segmentation.labels']


async def a_page_beside(monkeypatch, mirror, meanwhile):
    """The page's fields, `meanwhile` done between its measuring of a list and its keeping it."""
    original = field_registry._briefly_try_lifecycle
    done: list[bool] = []

    async def held(connection, dataset_id, function):
        if function == 'pg_try_advisory_xact_lock_shared' and not done:
            done.append(True)
            await meanwhile()
        return await original(connection, dataset_id, function)

    with monkeypatch.context() as patch:
        patch.setattr(field_registry, '_briefly_try_lifecycle', held)
        page = await on_the_page(mirror)
    assert done, 'the page measured no list'
    return page


@pytest.mark.parametrize('name', MEASURED)
def test_a_count_from_before_the_sync_is_not_kept_in_a_row_without_a_list(monkeypatch, registry_database, name):
    async def scenario(database):
        mirror, sync = await a_counted_mirror(monkeypatch, database)
        await database.execute(
            """UPDATE dataset_field_stats SET unique_values = NULL, values_complete = FALSE
               WHERE dataset_id = $1 AND field_name = $2""",
            mirror,
            name,
        )
        before = await kept_lists(database, mirror)
        await upload(a_sample('new.mp4', **NEW))
        page = await a_page_beside(monkeypatch, mirror, sync)
        assert page[name]['values_complete'] is False, page[name]
        # The row was written and has no list: the sync's own few values are not one.
        after = await kept_lists(database, mirror)
        assert after[name][1:] == (None, False) and after[name][0] != before[name][0]
        page = await on_the_page(mirror)
        assert (sorted(page[name]['values']), page[name]['values_complete']) == (LISTS[name], True)

    registry_database(scenario)


def test_a_count_from_before_the_sync_is_not_kept_where_the_list_had_the_value(monkeypatch, registry_database):
    """A list that is not complete and has a value no sample had: the sync brings a sample with it. Nothing in the list
    changes, and the count, which did not find the value, must not take its place."""

    async def scenario(database):
        mirror, sync = await a_counted_mirror(monkeypatch, database)
        await database.execute(
            """UPDATE dataset_field_stats SET unique_values = '{image,video}', values_complete = FALSE
               WHERE dataset_id = $1 AND field_name = 'media_type'""",
            mirror,
        )
        await upload(a_sample('new.mp4', **NEW))
        page = await a_page_beside(monkeypatch, mirror, sync)
        assert page['media_type']['values_complete'] is False, page['media_type']
        assert (await kept_lists(database, mirror))['media_type'][1:] == (['image', 'video'], False)

    registry_database(scenario)


def test_a_missing_row_stays_missing(monkeypatch, registry_database):
    async def scenario(database):
        mirror, sync = await a_counted_mirror(monkeypatch, database)
        await database.execute(
            'DELETE FROM dataset_field_stats WHERE dataset_id = $1 AND field_name = ANY($2::text[])',
            mirror,
            MEASURED,
        )
        await upload(a_sample('new.mp4', **NEW))
        await sync()
        assert not (await kept_lists(database, mirror)).keys() & set(MEASURED)
        page = await on_the_page(mirror)
        for name in MEASURED:
            assert (sorted(page[name]['values']), page[name]['values_complete']) == (LISTS[name], True)

    registry_database(scenario)


# --- A statistics run meanwhile --------------------------------------------------------------------------------------


@pytest.mark.parametrize('name', ['media_type', 'tags', 'reviewed', 'color', 'boxes.label'])
def test_a_run_that_measured_before_the_sync_keeps_what_it_joined(monkeypatch, registry_database, name):
    async def scenario(database):
        mirror, sync = await a_counted_mirror(monkeypatch, database)
        await upload(a_sample('new.mp4', **NEW))
        aggregate = statistics_measure.aggregate_field
        done: list[bool] = []

        async def measured(pool, dataset_id, field, *args, **options):
            result = await aggregate(pool, dataset_id, field, *args, **options)
            if (dataset_id, field) == (mirror, name) and not done:
                done.append(True)
                await sync()
            return result

        with monkeypatch.context() as patch:
            patch.setattr(statistics_measure, 'aggregate_field', measured)
            await run_refresh(database, mirror, force=True)
        assert done
        assert lists_of(await kept_lists(database, mirror))[name] == (LISTS[name], True)
        await as_a_run_counts(database, mirror)

    registry_database(scenario)


# --- The write itself ------------------------------------------------------------------------------------------------


def of_the_primary(block, **sample):
    """A sample as a block of the primary's brings it, in a block of its own."""
    nothing: dict[str, Any] = {name: None for name, _ in follower_sync.SAMPLE_COLUMNS}
    at = '2026-01-01T00:00:00Z'
    lists = sample.pop('array_fields', {'reviewed': None})
    return {**nothing, 'id': block * follower_sync.BLOCK, 'created_at': at, 'last_modified_at': at, **sample, **lists}


async def write_here(connection, mirror, sample):
    data = {'array_fields': ['reviewed'], 'samples': [sample]}
    await follower_sync.begin_mirror_write(connection, mirror)
    await follower_sync.write_samples(connection, mirror, [sample['id'] // follower_sync.BLOCK], data)
    await follower_sync.join_kept_lists(connection, mirror, data)


READ = """SELECT relname, seq_tup_read + idx_tup_fetch FROM pg_stat_xact_user_tables
           WHERE relid IN ('samples'::regclass, 'mirror_samples'::regclass)"""


@pytest.fixture
def rows_read(monkeypatch):
    """The rows each join reads of samples and mirror_samples, by their indexes however small the tables are."""
    join = follower_sync.join_kept_lists
    read: list[dict[str, int]] = []

    async def watched(connection, dataset_id, data):
        await connection.execute('SET LOCAL enable_seqscan = off')
        before = dict(await connection.fetch(READ))
        await join(connection, dataset_id, data)
        after = dict(await connection.fetch(READ))
        await connection.execute('SET LOCAL enable_seqscan = on')
        read.append({table: after[table] - before[table] for table in after})

    monkeypatch.setattr(follower_sync, 'join_kept_lists', watched)
    return read


def test_the_rows_are_locked_whether_their_lists_change_or_not(monkeypatch, registry_database):
    """A run then waits for the sync, and joins what the sync brought to what it counted."""

    async def scenario(database):
        mirror, _ = await a_counted_mirror(monkeypatch, database)
        await database.execute(
            """INSERT INTO dataset_field_stats (dataset_id, field_name, field_type)
               VALUES ($1, '@local.note', 'string'), ($1, 'elsewhere', 'string')""",
            mirror,
        )
        async with database.pool.acquire() as connection, connection.transaction():
            await write_here(connection, mirror, of_the_primary(200, **a_sample('c.jpg')))
            free = await database.fetch(
                'SELECT field_name FROM dataset_field_stats WHERE dataset_id = $1 FOR UPDATE SKIP LOCKED',
                mirror,
            )
        assert {row['field_name'] for row in free} == {'@local.note', 'elsewhere'}  # the samples have neither

    registry_database(scenario)


def test_a_mirror_without_kept_rows_reads_no_sample_for_them(monkeypatch, registry_database, rows_read):
    """As at the start of a first copy: no row is made, so nothing is looked up for one. The mirror's own field has a
    row, which is no business of the sync's."""

    async def scenario(database):
        mirror, sync = await a_counted_mirror(monkeypatch, database)
        assert rows_read[0] == {'samples': 0, 'mirror_samples': 0}, rows_read  # the first copy, before any run
        await database.execute('DELETE FROM dataset_field_stats WHERE dataset_id = $1', mirror)
        await database.execute(
            "INSERT INTO dataset_field_stats (dataset_id, field_name, field_type) VALUES ($1, '@local.note', 'string')",
            mirror,
        )
        rows_read.clear()
        before = await kept_lists(database, mirror)
        await upload(a_sample('new.mp4', **NEW))
        await sync()
        assert rows_read == [{'samples': 0, 'mirror_samples': 0}]
        assert await kept_lists(database, mirror) == before
        page = await on_the_page(mirror)
        for name in MEASURED:
            assert (sorted(page[name]['values']), page[name]['values_complete']) == (LISTS[name], True)

    registry_database(scenario)


@pytest.mark.parametrize('list_of_parents', ['complete', 'not complete', 'without a list', 'missing'])
def test_an_image_that_comes_after_its_object(monkeypatch, registry_database, rows_read, list_of_parents):
    """The object, of a block written before, is pointed at the image here: a value no sample of this block holds. It is
    read for a list of parents that says it is complete, and for no other."""

    async def scenario(database):
        mirror, _ = await a_counted_mirror(monkeypatch, database)
        an_object = {'parent_id': 300 * follower_sync.BLOCK}
        early = of_the_primary(200, filepath='s3://images/early', media_type='image', tags=[], metadata=an_object)
        image = of_the_primary(300, filepath='s3://images/late.jpg', media_type='image', tags=[], metadata={})
        async with database.pool.acquire() as connection, connection.transaction():
            await write_here(connection, mirror, early)
        change = {
            'complete': None,
            'not complete': 'UPDATE dataset_field_stats SET values_complete = FALSE',
            'without a list': 'UPDATE dataset_field_stats SET unique_values = NULL, values_complete = FALSE',
            'missing': 'DELETE FROM dataset_field_stats',
        }[list_of_parents]
        if change:
            await database.execute(f"{change} WHERE dataset_id = $1 AND field_name = 'parent_id'", mirror)
        rows_read.clear()
        async with database.pool.acquire() as connection, connection.transaction():
            await write_here(connection, mirror, image)
        here = await database.fetchval("SELECT id FROM samples WHERE filepath = 's3://images/late.jpg'")
        points_at = "SELECT (metadata->>'parent_id')::int FROM samples WHERE filepath = 's3://images/early'"
        assert await database.fetchval(points_at) == here
        kept = (await kept_lists(database, mirror)).get('parent_id')
        if list_of_parents == 'complete':
            assert rows_read == [{'samples': 2, 'mirror_samples': 2}]
            assert str(here) in kept[1] and kept[2] is True
            await as_a_run_counts(database, mirror)
        else:
            assert rows_read == [{'samples': 1, 'mirror_samples': 1}]
            assert kept is None if list_of_parents == 'missing' else kept[2] is False

    registry_database(scenario)


def test_the_join_reads_the_blocks_own_rows_however_large_the_mirror(monkeypatch, registry_database, rows_read):
    """In an installation whose planner knows another mirror and not this one. Rows are counted, never time."""
    monkeypatch.setattr(follower_sync, 'BLOCK', 256)

    async def copy(database, dataset_id, blocks):
        """Blocks of images, each followed by a block of an object of each, a transaction a block. The list of parents
        is complete each time, so the objects of the images are asked for."""
        await database.execute(
            'INSERT INTO mirrors (dataset_id, origin_dataset_id, feed_cursor) VALUES ($1, 7, 0)',
            dataset_id,
        )
        async with database.pool.acquire() as connection:
            for block in range(1, blocks + 1):
                samples = [
                    {
                        **of_the_primary(block, filepath=f'{block}-{n}', media_type='image', tags=['day']),
                        'id': block * 256 + n,
                        'metadata': {'parent_id': (block - 1) * 256 + n, 'n': n} if block % 2 == 0 else {'n': n},
                    }
                    for n in range(256)
                ]
                data = {'array_fields': [], 'samples': samples}
                async with connection.transaction():
                    await connection.execute(
                        """INSERT INTO dataset_field_stats
                               (dataset_id, field_name, field_type, unique_values, values_complete)
                           VALUES ($1, 'parent_id', 'number', '{}', TRUE) ON CONFLICT (dataset_id, field_name)
                           DO UPDATE SET unique_values = '{}', values_complete = TRUE""",
                        dataset_id,
                    )
                    await follower_sync.begin_mirror_write(connection, dataset_id)
                    await follower_sync.write_samples(connection, dataset_id, [block], data)
                    await follower_sync.join_kept_lists(connection, dataset_id, data)

    async def scenario(database):
        await without_autovacuum(database)
        await database.execute('ALTER TABLE mirror_samples SET (autovacuum_enabled = false)')
        await database.execute("INSERT INTO datasets (id, name) VALUES (11, 'seen'), (12, 'new')")
        await copy(database, 11, 40)
        await database.execute('ANALYZE samples')
        await database.execute('ANALYZE mirror_samples')
        rows_read.clear()
        await copy(database, 12, 40)
        # Each sample once, and in mirror_samples the sample itself and the objects of the images among them (none
        # yet): the last blocks as the first.
        assert len(rows_read) == 40 and min(count['samples'] for count in rows_read) == 256, rows_read
        assert max(count['samples'] for count in rows_read) <= 2 * 256, rows_read
        assert max(count['mirror_samples'] for count in rows_read) <= 3 * 256, rows_read

    registry_database(scenario, pool_size=1)
