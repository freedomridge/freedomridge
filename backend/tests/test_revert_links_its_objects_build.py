"""A revert leaves every object linked to its image by its own statements and their triggers: nothing is left for a
linking of the whole dataset (link_object_parents) to do after it, which it called until this was shown. After each
revert the column of every sample is compared with the rule, in SQL of the test's own, and that function is asked how
many objects it would link. The controls run the same reverts with a trigger off, and must go red."""

import os
import random

import asyncpg
import pytest

from backend.routers import versions
from backend.tests import test_field_registry_postgres as registry_helpers

registry_database = registry_helpers.registry_database
USER = registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
# Every sample whose column is not what the rule says (schema.sql, above samples_set_parent), read without the triggers'
# or link_objects' own SQL: the image is looked up by its id, then its dataset and kind are compared.
AGAINST_THE_RULE = """
    SELECT s.id, s.dataset_id, s.media_type, s.metadata->>'parent_id' AS names, s.parent_id, right_one.id AS should
      FROM samples s LEFT JOIN LATERAL (
           SELECT p.id FROM samples p
            WHERE p.id = CASE WHEN s.metadata->>'parent_id' ~ '^[0-9]{1,10}$'
                              THEN (s.metadata->>'parent_id')::bigint END
              AND p.dataset_id = s.dataset_id AND p.media_type <> 'object' AND s.media_type = 'object'
           ) right_one ON TRUE
     WHERE s.parent_id IS DISTINCT FROM right_one.id"""
# Three rows that come back with every case where `database.company` is set: an image, an object below it that names it
# with zeros in front and so is written before it, and one above it. Without samples_link_new_children the first object
# stays without its image, whatever else the case is about.
COMPANY = {900: ('image', {}), 850: ('object', {'parent_id': '00900'}), 950: ('object', {'parent_id': 900})}
ARRIVAL = 'trg_samples_children_insert'
TRIGGERS = ('trg_samples_parent_insert', 'trg_samples_parent_update', ARRIVAL, 'trg_samples_children_update')


async def revert(database, version_id, restore_deleted=False, exact=False):
    """A revert by the route's own function, with the trigger `database.without` off while it runs. Its answer, the
    company not counted."""
    if getattr(database, 'company', False) and not getattr(database, 'company_left', False):
        await gone(database, 900)  # its objects go with it
        database.company_left = True
    here = 'SELECT count(*) FROM samples WHERE id = ANY($1::int[])'
    before = await database.fetchval(here, list(COMPANY))
    trigger = getattr(database, 'without', None)
    if trigger:
        await database.execute(f'ALTER TABLE samples DISABLE TRIGGER {trigger}')
    try:
        answer = await versions.revert_to_version(
            1,
            version_id,
            restore_deleted=restore_deleted,
            exact_membership=exact,
            user=USER,
        )
    finally:
        if trigger:
            await database.execute(f'ALTER TABLE samples ENABLE TRIGGER {trigger}')
    came = await database.fetchval(here, list(COMPANY)) - before
    return {**answer, 'samples_restored': answer['samples_restored'] - came}


async def left_to_link(database, function='link_object_parents(1)'):
    """How many objects of dataset 1 the function would link now; what it does is undone."""
    async with database.pool.acquire() as connection:
        transaction = connection.transaction()
        await transaction.start()
        try:
            return await connection.fetchval(f'SELECT {function}')
        finally:
            await transaction.rollback()


async def nothing_left(database, what):
    wrong = [dict(row) for row in await database.fetch(AGAINST_THE_RULE)]
    assert not wrong, f'{what}: {wrong}'
    assert await left_to_link(database) == 0, what


async def put(database, sample_id, media_type='image', metadata=None, dataset_id=1, path=None):
    await database.execute(
        'INSERT INTO samples (id, dataset_id, filepath, media_type, metadata) VALUES ($1, $2, $3, $4, $5)',
        sample_id,
        dataset_id,
        path or f's3://links/{sample_id}',
        media_type,
        metadata or {},
    )


async def names(database, sample_id, parent):
    await database.execute(
        "UPDATE samples SET metadata = metadata || jsonb_build_object('parent_id', $2::jsonb) WHERE id = $1",
        sample_id,
        parent,
    )


async def parents(database, *sample_ids):
    found = dict(await database.fetch('SELECT id, parent_id FROM samples WHERE id = ANY($1::int[])', sample_ids))
    return [found.get(sample_id, 'gone') for sample_id in sample_ids]


async def version(database, name):
    if getattr(database, 'company', False) and not await database.fetchval('SELECT 1 FROM samples WHERE id = 900'):
        for sample_id, (media_type, metadata) in COMPANY.items():
            await put(database, sample_id, media_type, metadata)
    made = (await versions.create_version(1, versions.CreateVersionRequest(name=name)))['id']
    # The objects' rows before the images', so that an object below its image comes back before it whether the version
    # is read in the order of its rows or of its ids: only then does anything wait for the image.
    await database.execute(
        """WITH moved AS (
               DELETE FROM version_snapshots WHERE version_id = $1 AND media_type <> 'object' RETURNING *)
           INSERT INTO version_snapshots SELECT * FROM moved""",
        made,
    )
    return made


async def gone(database, *sample_ids):
    await database.execute('DELETE FROM samples WHERE id = ANY($1::int[])', sample_ids)


# --- Each case. Ids are chosen: an object below its image is restored before it. ---


async def objects_come_back(database):
    await put(database, 100)
    for sample_id in (50, 150):
        await put(database, sample_id, 'object', {'parent_id': 100})
    before = await version(database, 'before')
    await gone(database, 50, 150)
    answer = await revert(database, before, restore_deleted=True)
    assert answer['samples_restored'] == 2 and await parents(database, 50, 150) == [100, 100]


async def an_image_and_its_objects_come_back(database):
    await put(database, 100)
    await put(database, 50, 'object', {'parent_id': '00100'})
    await put(database, 150, 'object', {'parent_id': 100})
    before = await version(database, 'before')
    await gone(database, 100)
    assert await parents(database, 50, 100, 150) == ['gone'] * 3
    answer = await revert(database, before, exact=True)
    assert answer['samples_restored'] == 3 and await parents(database, 50, 150) == [100, 100]


async def leading_zeros_name_an_image_that_comes_back(database):
    """Below and above the image, live and restored. Eleven digits are no id to the object's own trigger, though the
    image's side trims them to the same number: that object stays without an image."""
    await put(database, 100)
    for sample_id, name in ((50, '0100'), (51, '00000000100'), (150, '000100'), (151, 100)):
        await put(database, sample_id, 'object', {'parent_id': name})
    before = await version(database, 'before')
    await gone(database, 50, 51, 100)
    await put(database, 160, 'object', {'parent_id': '00100'})
    await revert(database, before, restore_deleted=True)
    assert await parents(database, 50, 51, 150, 151, 160) == [100, None, 100, 100, 100]


async def objects_added_since_name_an_id_that_was_gone(database):
    """Not brought back by the revert, and not touched by it: only their image comes back."""
    await put(database, 100)
    before = await version(database, 'before')
    await gone(database, 100)
    await put(database, 160, 'object', {'parent_id': 100})
    await put(database, 161, 'object', {'parent_id': '0100'})
    await put(database, 60, 'object', {'parent_id': 100}, dataset_id=2)
    assert await parents(database, 160, 161, 60) == [None] * 3
    await revert(database, before, restore_deleted=True)
    assert await parents(database, 160, 161, 60) == [100, 100, None]  # not the other dataset's


async def an_object_of_the_version_was_moved_to_an_image_added_since(database):
    await put(database, 100)
    await put(database, 150, 'object', {'parent_id': 100})
    before = await version(database, 'before')
    await put(database, 200)
    await put(database, 250, 'object', {'parent_id': 200})
    await names(database, 150, 200)
    await gone(database, 100)
    assert await parents(database, 150) == [200]
    answer = await revert(database, before, exact=True)
    assert await parents(database, 150, 200, 250) == [100, 'gone', 'gone'] and answer['samples_removed'] == 2


async def the_version_is_from_before_the_link(database):
    await put(database, 100)
    await put(database, 101)
    await put(database, 150, 'object', {'label': 'x'})
    await put(database, 151, 'object', {'parent_id': None})
    before = await version(database, 'before')
    await names(database, 150, 100)
    await names(database, 151, 101)
    await gone(database, 101)  # with 151, linked to it
    assert await parents(database, 150, 151) == [100, 'gone']
    await revert(database, before, restore_deleted=True)
    assert await parents(database, 150, 151) == [None, None]


async def the_version_is_from_before_the_image(database):
    await put(database, 150, 'object', {'parent_id': 300})
    before = await version(database, 'before')
    await put(database, 300)
    assert await parents(database, 150) == [300]
    await revert(database, before, restore_deleted=True)
    assert await parents(database, 150) == [300]
    await revert(database, before, exact=True)
    assert await parents(database, 150, 300) == [None, 'gone']


async def two_reverts_in_a_row(database):
    await put(database, 100)
    await put(database, 150, 'object', {'parent_id': 100})
    first = await version(database, 'first')
    await put(database, 200)
    await names(database, 150, 200)
    await gone(database, 100)
    second = await version(database, 'second')
    for which, parent in ((first, 100), (second, 200), (first, 100), (second, 200)):
        await revert(database, which, exact=True)
        assert await parents(database, 150) == [parent]


async def objects_that_name_objects(database):
    """100 is an image in the version and an object now, 110 the other way round; each is named by an object."""
    await put(database, 100)
    await put(database, 110, 'object', {'parent_id': 100})
    await put(database, 50, 'object', {'parent_id': 100})
    await put(database, 51, 'object', {'parent_id': 110})
    await put(database, 52, 'object', {'parent_id': 110})
    before = await version(database, 'before')
    assert await parents(database, 50, 51, 110) == [100, None, 100]
    await database.execute("UPDATE samples SET media_type = 'object' WHERE id = 100")
    await database.execute("UPDATE samples SET media_type = 'image' WHERE id = 110")
    await gone(database, 52)
    assert await parents(database, 50, 51, 110) == [None, 110, None]
    await revert(database, before, restore_deleted=True)
    assert await parents(database, 50, 51, 52, 110) == [100, None, None, 100]


async def an_image_whose_path_is_taken_stays_away(database):
    await put(database, 100)
    await put(database, 150, 'object', {'parent_id': 100})
    before = await version(database, 'before')
    await gone(database, 100)
    await put(database, 200, path='s3://links/100')
    answer = await revert(database, before, restore_deleted=True)
    assert answer['samples_restored'] == 1 and await parents(database, 100, 150) == ['gone', None]


async def a_version_that_recorded_no_kinds(database):
    """One from before 046: a restored object's kind is guessed from its path, 'unknown' here, so it is no object."""
    await put(database, 100)
    await put(database, 150, 'object', {'parent_id': 100})
    await put(database, 151, 'object', {'parent_id': 150})
    before = await version(database, 'before')
    await database.execute('UPDATE version_snapshots SET media_type = NULL WHERE version_id = $1', before)
    await database.execute('UPDATE dataset_versions SET snapshot_format = 1 WHERE id = $1', before)
    await gone(database, 150)
    await revert(database, before, restore_deleted=True)
    kind = await database.fetchval('SELECT media_type FROM samples WHERE id = 150')
    assert (kind, await parents(database, 150, 151)) == ('unknown', [None, 150])


CASES = [
    objects_come_back,
    an_image_and_its_objects_come_back,
    leading_zeros_name_an_image_that_comes_back,
    objects_added_since_name_an_id_that_was_gone,
    an_object_of_the_version_was_moved_to_an_image_added_since,
    the_version_is_from_before_the_link,
    the_version_is_from_before_the_image,
    two_reverts_in_a_row,
    objects_that_name_objects,
    an_image_whose_path_is_taken_stays_away,
    a_version_that_recorded_no_kinds,
]
# These end with no object linked by the revert, so on their own rows no missing trigger can show in them.
LINK_NOTHING = {an_image_whose_path_is_taken_stays_away, the_version_is_from_before_the_image}


async def emptied(database):
    """The next round of a case begins with nothing."""
    for table in ('samples', 'dataset_versions', 'dataset_fields', 'dataset_field_stats'):
        await database.execute(f'DELETE FROM {table}')
    database.company_left = False


@pytest.mark.parametrize('case', CASES, ids=lambda case: case.__name__)
def test_a_revert_leaves_nothing_to_link(registry_database, case):
    async def scenario(database):
        for database.company in (False, True):
            await case(database)
            await nothing_left(database, case.__name__)
            await emptied(database)

    registry_database(scenario)


async def goes_red(database, case):
    """Whether the case, or the question what is left to link, fails."""
    try:
        await case(database)
        await nothing_left(database, case.__name__)
    except (AssertionError, asyncpg.PostgresError):
        return True
    return False


@pytest.mark.parametrize('case', CASES, ids=lambda case: case.__name__)
def test_control_the_same_reverts_with_a_trigger_off_go_red(registry_database, case):
    """Every case with its company goes red without the trigger that links the objects waiting for an image that
    arrives. And, for what each case's own rows can see, the case alone with each of the four triggers off."""

    async def scenario(database):
        database.company, database.without = True, ARRIVAL
        assert await goes_red(database, case)
        await emptied(database)
        database.company, alone = False, []
        for database.without in TRIGGERS:
            alone.append(await goes_red(database, case))
            await emptied(database)
        assert case in LINK_NOTHING or any(alone)

    registry_database(scenario)


def test_a_column_that_was_wrong_before_a_revert_stays_so_on_a_row_it_leaves(registry_database):
    """As rows loaded with the triggers off leave it: what the linking of the whole dataset put right in passing, and
    still does when it is called. The finder of objects without an image links the first of the two, and does not see
    the second, which names a wrong image. The control for the tests above: what they ask would show both."""

    async def scenario(database):
        await put(database, 100)
        await put(database, 101)
        for sample_id in (150, 151, 152):
            await put(database, sample_id, 'object', {'parent_id': 100})
        before = await version(database, 'before')
        async with database.pool.acquire() as connection, connection.transaction():
            await connection.execute('ALTER TABLE samples DISABLE TRIGGER trg_samples_parent_update')
            await connection.execute('UPDATE samples SET parent_id = NULL WHERE id = 150')
            await connection.execute('UPDATE samples SET parent_id = 101 WHERE id = 151')
            await connection.execute('ALTER TABLE samples ENABLE TRIGGER trg_samples_parent_update')
        await gone(database, 152)
        await revert(database, before, restore_deleted=True)
        assert await parents(database, 150, 151, 152) == [None, 101, 100]
        assert (await left_to_link(database), await left_to_link(database, 'link_objects(1, TRUE)')) == (2, 1)
        with pytest.raises(AssertionError):
            await nothing_left(database, 'the control')

    registry_database(scenario)


# The histories of the first twelve in which the rule breaks with the arrival's trigger off: only these say something
# about it. In the others no revert brings back an image that an object waits for alone.
TELLING = (0, 2, 4, 6, 7, 8, 9, 11)


@pytest.mark.parametrize('without', [None, ARRIVAL])
@pytest.mark.parametrize('seed', TELLING)
def test_reverts_in_any_order_leave_nothing_to_link(registry_database, seed, without):
    """Samples added, deleted, re-pointed and changed in kind at random, versions made, and reverts of every sort in
    between: after each revert the rule holds for every sample of both datasets. The control: the same history with the
    arrival's trigger off while a revert runs goes red."""

    async def scenario(database):
        database.without = without
        chance = random.Random(seed)
        if seed % 2:  # the field is registered, so the restore's repair may rewrite its values
            await database.execute(
                "INSERT INTO dataset_fields (dataset_id, field_name, field_type) VALUES (1, 'parent_id', 'number')",
            )
        next_id, made = 1000, []
        for dataset_id in (1, 2):
            for _ in range(6):
                next_id += 1
                await put(database, next_id, dataset_id=dataset_id)

        async def some(where='TRUE'):
            rows = await database.fetch(f'SELECT id FROM samples WHERE dataset_id = 1 AND {where} ORDER BY id')
            return chance.choice(rows)['id'] if rows else None

        async def a_name():
            """What an object names: mostly an image there is, or one a version has that is gone; also another object,
            the other dataset's sample, an id to come, and now and then no id at all. Some with zeros in front."""
            gone_now = """SELECT DISTINCT v.sample_id AS id FROM version_snapshots v WHERE v.media_type <> 'object'
                           AND NOT EXISTS (SELECT 1 FROM samples s WHERE s.id = v.sample_id) ORDER BY 1"""
            ways = {
                'an image': (45, "SELECT id FROM samples WHERE dataset_id = 1 AND media_type <> 'object' ORDER BY id"),
                'gone': (25, gone_now),
                'an object': (7, "SELECT id FROM samples WHERE dataset_id = 1 AND media_type = 'object' ORDER BY id"),
                'elsewhere': (5, 'SELECT id FROM samples WHERE dataset_id = 2 ORDER BY id'),
                'to come': (10, None),
                'nothing': (8, None),
            }
            way = chance.choices(list(ways), [weight for weight, _ in ways.values()])[0]
            if way == 'nothing':
                return chance.choice([None, 'junk', -next_id, next_id + 0.5])
            query = ways[way][1]
            rows = await database.fetch(query) if query else []
            number = chance.choice(rows)['id'] if rows else next_id + chance.randint(1, 8)
            return chance.choice([number, number, number, str(number), f'00{number}'])

        for step in range(140):
            action = chance.choices(
                ['image', 'object', 'delete', 'point', 'kind', 'path', 'version', 'revert'],
                [3, 7, 5, 5, 2, 1, 2, 5],
            )[0]
            next_id += 1
            if action == 'image':
                await put(database, next_id)
            elif action == 'object':
                await put(database, next_id, 'object', {'parent_id': await a_name(), 'n': step})
            elif action == 'delete':
                await gone(database, *filter(None, [await some(), await some()]))
            elif action == 'point' and (which := await some("media_type = 'object'")):
                await names(database, which, await a_name())
            elif action == 'kind' and (which := await some()):
                await database.execute(
                    "UPDATE samples SET media_type = CASE media_type WHEN 'object' THEN 'image' ELSE 'object' END "
                    'WHERE id = $1',
                    which,
                )
            elif action == 'path':
                # A new image at the path of a sample that is gone.
                taken = await database.fetchval(
                    """SELECT v.filepath FROM version_snapshots v WHERE NOT EXISTS (
                           SELECT 1 FROM samples s WHERE s.dataset_id = 1 AND s.filepath = v.filepath)
                        ORDER BY v.sample_id LIMIT 1""",
                )
                if taken is not None:
                    await put(database, next_id, path=taken)
            elif action == 'version':
                made.append(await version(database, f'v{step}'))
            elif action == 'revert' and made:
                await nothing_left(database, f'seed {seed}, before the revert of step {step}')
                restore_deleted, exact = chance.choice([(False, False), (True, False), (True, False), (False, True)])
                which = chance.choice(made)
                answer = await revert(database, which, restore_deleted, exact)
                await nothing_left(database, f'seed {seed}, step {step}: {restore_deleted=}, {exact=}, {answer}')

    if without is None:
        registry_database(scenario)
    else:
        with pytest.raises(AssertionError, match=f'seed {seed}, '):  # the rule's own words, not another's
            registry_database(scenario)
