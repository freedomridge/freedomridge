"""A bulk job decides once what it changes (contract g47): what matched when it decided, no less and no more.

Written from the contract and from what the release before does, not from the change. Four tests of a filter read other
rows than the sample's own: `has_matching_object` (an image's objects), `parent_matches` (an object's image),
`collapse_duplicates` (the other copies of a picture) and `unlinked_object` (the sample an object names as its image).
A job by a filter that holds one of them, at any depth, first finds every sample that matches and then changes those,
whatever its own earlier units, or the runner's upkeep beside it, have changed meanwhile. The rules here, by their
numbers there:

1. What the job changes is decided once: at any size of its units, with the images' ids before their objects' or after.
5. So does every operation that takes a filter: tags, metadata, a delete, the deleting of a field's vectors; by the
   endpoints, by the SDK's views, and by the unlinked objects' own delete.
6. A list of ids (or a Select-All token) sent together with such a filter: the job changes the listed that match, each
   with its own values where every sample has its own.
7. `succeeded` means that every sample that matched was changed, and the counts are of those.

(The phase in which a job decides, and what another writer changes meanwhile: test_bulk_finding_phase_spec.py and
test_bulk_second_writer_spec.py. Rule 8, a delete leaves every image whole or gone at every point, is pinned by
test_bulk_delete_by_rows_spec.py: `test_7_d4_...` and `test_10_a_cancel_leaves_every_image_whole_or_gone`.)

What matched is read with the filter before the job starts, and written out by hand from the planted rows too: the two
must agree. What the job changed is every row that is gone or not what it was.
"""

import asyncio
import json
import os
import uuid
from typing import Any, Awaitable, Callable, Iterable, NamedTuple

import pytest

from backend import bulk_jobs, duplicate_jobs, job_queue, unlinked_objects
from backend.routers import datasets
from backend.tests import test_access_rule_spec, test_bulk_jobs, test_duplicate_jobs, test_load_saved_view
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.test_access_rule_spec import POWER
from backend.tests.test_bulk_delete_by_rows_spec import CORN, IMAGES, OBJECTS, both, setup

registry_database = registry_helpers.registry_database
world = test_access_rule_spec.world
USER = registry_helpers.USER
pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
CEILING_SECONDS = 180  # a ceiling on a test, to fail clearly

SIZES = [1, 4, 1000, None]  # of a unit, forced; None: the handler's own, on data of several units
SIZE_NAMES = ['units of 1', 'units of 4', 'one unit', 'its own size']
ORDERS = ['images first', 'objects first']


# --- The rows ---


class Row(NamedTuple):
    """A row to plant. `image` is the id of an object's image, None for an image and for an object without one."""

    id: int
    is_object: bool
    image: int | None
    tags: tuple[str, ...]
    metadata: dict[str, Any]


def an_image(key: int, tags: Iterable[str] = (), **metadata: Any) -> Row:
    return Row(key, False, None, tuple(tags), metadata)


def an_object(key: int, image: int | None, tags: Iterable[str] = (), **metadata: Any) -> Row:
    return Row(key, True, image, tuple(tags), {**({'parent_id': image} if image else {}), **metadata})


async def plant(database, rows: Iterable[Row], *, vectors: str | None = None, without_vector: Iterable[int] = ()):
    """The rows in dataset 1, every image before any object, so that each object is linked to its image whatever their
    ids. `vectors`: an embedding field every sample has a vector of, but for those named."""
    rows = list(rows)
    async with setup(database) as connection:
        for objects in (False, True):
            some = [row for row in rows if row.is_object is objects]
            await connection.execute(
                """INSERT INTO samples (id, dataset_id, filepath, media_type, tags, metadata)
                   SELECT id, 1, 's3://g47/' || id, $1::text, string_to_array(tags, ','), metadata
                     FROM unnest($2::int[], $3::text[], $4::jsonb[]) t(id, tags, metadata)""",
                'object' if objects else 'image',
                [row.id for row in some],
                [','.join(row.tags) for row in some],
                [row.metadata for row in some],
            )
        await connection.execute(
            """INSERT INTO dataset_fields (dataset_id, field_name, field_type)
               VALUES (1, 'crop', 'string'), (1, 'label', 'string'), (1, 'parent_id', 'number')
               ON CONFLICT DO NOTHING""",
        )
        if vectors is not None:
            await connection.execute(
                """INSERT INTO embeddings (dataset_id, sample_id, field_name, vector)
                   SELECT 1, id, $1::text, '[1,0]' FROM unnest($2::int[]) t(id)""",
                vectors,
                sorted({row.id for row in rows} - set(without_vector)),
            )
        await connection.execute('ANALYZE samples')
    linked = await database.fetchval('SELECT count(parent_id) FROM samples WHERE dataset_id = 1')
    assert linked == sum(row.image is not None for row in rows), 'the objects are not linked to their images'


def dealt(order: str, images: list, *objects: list) -> dict[Any, int]:
    """Ids 1, 2, 3 ... for these names: the images' first, or the objects', each kind in the order given."""
    groups = [images, *objects] if order == 'images first' else [*objects, images]
    return {name: key for key, name in enumerate((name for group in groups for name in group), start=1)}


class Sample(NamedTuple):
    is_object: bool
    image: int | None
    tags: list[str]
    metadata: dict[str, Any]
    vectors: int


async def contents(database) -> dict[int, Sample]:
    """Every sample of dataset 1, with how many vectors it has."""
    rows = await database.fetch(
        """SELECT s.id, s.media_type = 'object' AS is_object, s.parent_id, s.tags, s.metadata,
                  COALESCE(e.vectors, 0) AS vectors
             FROM samples s LEFT JOIN (SELECT sample_id, count(*) AS vectors FROM embeddings WHERE dataset_id = 1
                                        GROUP BY sample_id) e ON e.sample_id = s.id
            WHERE s.dataset_id = 1""",
    )
    return {
        row['id']: Sample(
            row['is_object'],
            row['parent_id'],
            sorted(row['tags'] or []),
            row['metadata'] or {},
            row['vectors'],
        )
        for row in rows
    }


async def matching(database, node: dict[str, Any]) -> set[int]:
    """The samples of dataset 1 the filter finds now, read as the grid reads it."""
    args: list = []
    arrays = await datasets.get_dataset_array_columns(1)
    predicate, _ = datasets.parse_filter_node(node, args, 1, None, None, 1, array_columns=arrays)
    rows = await database.fetch(f'SELECT id FROM samples WHERE dataset_id = 1 AND ({predicate})', *args)
    return {row['id'] for row in rows}


# --- What a job must change, and what it did ---


class Due(NamedTuple):
    """What is there before a job, and which of it matches: read before the job's first unit."""

    operation: str  # 'tag', 'set', 'delete', 'vectors'
    before: dict[int, Sample]
    matched: set[int]

    @property
    def rows(self) -> set[int]:
        """The rows that must change: those that match and, for a delete, the objects of the images among them."""
        if self.operation != 'delete':
            return self.matched
        return self.matched | {key for key, sample in self.before.items() if sample.image in self.matched}

    @property
    def counts(self) -> dict[str, int]:
        """The job's own counts, each row once: an object that matches counts as a sample the job deleted, one that
        only went with its image under `objects_deleted`."""
        matched = len(self.matched)
        if self.operation == 'delete':
            return {'deleted_count': matched, 'objects_deleted': len(self.rows) - matched}
        return {'deleted' if self.operation == 'vectors' else 'updated_count': matched}

    def said(self, ids: set[int]) -> str:
        """'1,200 images and 0 objects', with the ids when they are few."""
        objects = sum(self.before[key].is_object for key in ids)
        named = f' ({", ".join(map(str, sorted(ids)))})' if 0 < len(ids) <= 20 else ''
        return f'{len(ids) - objects:,} images and {objects:,} objects{named}'


async def due(
    database,
    operation: str,
    node: dict[str, Any],
    by_hand: set[int] | None = None,
    among: set[int] | None = None,
) -> Due:
    """What the filter finds now, `among` these ids when the request names some. `by_hand`: the same from the planted
    rows, which the two must agree on."""
    matched = await matching(database, node)
    if among is not None:
        matched &= among
    assert by_hand is None or matched == by_hand, 'the filter does not find what the case means'
    assert matched, 'the filter finds nothing'
    return Due(operation, await contents(database), matched)


def differing(before: dict[int, Sample], after: dict[int, Sample]) -> set[int]:
    """The samples that are gone or not what they were."""
    return {key for key, sample in before.items() if after.get(key) != sample}


async def require_exact(database, expected: Due, job: dict[str, Any]) -> None:
    """The job changed every row that was due and no other, and says so."""
    after = await contents(database)
    changed = differing(expected.before, after)
    few, many = expected.rows - changed, changed - expected.rows
    assert not few and not many, (
        f'{expected.said(expected.rows)} were due and {expected.said(changed)} changed: {expected.said(few)} too few, '
        f'{expected.said(many)} too many; the job says {job["state"]}, {job["result"]}'
    )
    assert set(after) <= set(expected.before), 'the job made samples'
    assert job['state'] == 'succeeded', job['error']
    assert expected.counts.items() <= job['result'].items(), (expected.counts, job['result'])
    assert not await database.fetchval('SELECT EXISTS (SELECT 1 FROM bulk_job_targets)'), 'the ids it wrote stayed'


# --- Asking for a job, and running it ---


async def tag(*, add: Iterable[str] = (), remove: Iterable[str] = (), **target: Any) -> uuid.UUID:
    request = datasets.BulkTagRequest(add_tags=list(add), remove_tags=list(remove), background=True, **target)
    return test_bulk_jobs.submitted(await datasets.bulk_tag_samples(1, request, USER))


async def assign(metadata: dict[str, Any] | None = None, **target: Any) -> uuid.UUID:
    """A bulk set: one value for all, or `updates`, each sample's own."""
    request = datasets.BulkSetRequest(metadata=metadata or {}, background=True, **target)
    return test_bulk_jobs.submitted(await datasets.bulk_set_metadata(1, request, USER))


async def delete(**target: Any) -> uuid.UUID:
    return test_bulk_jobs.submitted(await datasets.bulk_delete_samples(1, datasets.BulkTargetRequest(**target), USER))


async def delete_vectors(field: str, **target: Any) -> uuid.UUID:
    request = datasets.BulkTargetRequest(**target)
    return test_bulk_jobs.submitted(await datasets.bulk_delete_embeddings(1, field, request, USER))


async def one_unit(database, job: dict[str, Any]) -> dict[str, Any]:
    """One unit of a claimed job, published with all that the runner publishes; the job after it. A unit put back
    because something held a lock for a moment is made again, as the runner makes it."""
    for _ in range(50):
        unit = await bulk_jobs.handler(database.pool)(job)
        try:
            return await job_queue.publish_step(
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
        except job_queue.QueueContended:
            await asyncio.sleep(0.05)
    pytest.fail('The unit stayed contended through 50 attempts')


async def to_the_end(
    database,
    job: dict[str, Any] | None = None,
    after_each: Callable[[], Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    """The bulk job (the queued one, or one claimed already) run until it succeeds. `after_each`: what else runs after
    each of its units."""
    job = job or await test_bulk_jobs.claim(database)
    assert job is not None, 'no bulk job to run'
    for _ in range(20_000):
        job = await one_unit(database, job)
        if job['state'] == 'succeeded':
            return job
        assert job['state'] == 'running', job
        if after_each is not None:
            await after_each()
    pytest.fail('The job did not end in 20,000 units')


@pytest.fixture
def spec(registry_database, monkeypatch):
    """spec(scenario, size) runs `scenario(database)` with units of that size, under a ceiling."""

    def run(scenario, size: int | None = None):
        if size is not None:
            monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', size)
        registry_database(lambda database: asyncio.wait_for(scenario(database), CEILING_SECONDS))

    return run


# --- Rule 1: images that have it, or objects whose image has it ---


def parent_matches(*conditions: dict[str, Any]) -> dict[str, Any]:
    return {'field': '_crossgrain', 'operator': 'parent_matches', 'value': both(*conditions)}


def has_object(*conditions: dict[str, Any]) -> dict[str, Any]:
    return {'field': '_crossgrain', 'operator': 'has_matching_object', 'value': both(*conditions)}


def images_or_objects_of(condition: dict[str, Any]) -> dict[str, Any]:
    """The images that meet the condition, or the objects whose image meets it."""
    return both(both(IMAGES, condition), parent_matches(condition), logic='OR')


HAS_X = {'field': 'tags', 'operator': 'in', 'value': ['x']}
# A sample with no tag at all has no value for `tags`, so "lacks y" is "not in (y), or null".
LACKS_Y = both(
    {'field': 'tags', 'operator': 'not in', 'value': ['y']},
    {'field': 'tags', 'operator': 'is_null'},
    logic='OR',
)


class Edit(NamedTuple):
    condition: dict[str, Any]
    matching: tuple[list[str], str]  # the tags and the crop of an image that meets the condition
    other: tuple[list[str], str]  # of one that doesn't
    of_object: tuple[list[str], str]  # of every object: the edit changes it, whatever its image is
    operation: str
    ask: Callable[..., Awaitable[uuid.UUID]]
    values: dict[str, Any]


EDITS = {
    'remove a tag': Edit(
        HAS_X,
        (['other', 'x'], 'corn'),
        (['other'], 'corn'),
        (['x'], 'corn'),
        'tag',
        tag,
        {'remove': ['x']},
    ),
    'add a tag': Edit(LACKS_Y, ([], 'corn'), (['y'], 'corn'), ([], 'corn'), 'tag', tag, {'add': ['y']}),
    'set a field': Edit(
        CORN,
        ([], 'corn'),
        ([], 'wheat'),
        ([], 'corn'),
        'set',
        assign,
        {'metadata': {'crop': 'soy'}},
    ),
}


def edited(edit: str, order: str, images: int, objects: int) -> tuple[list[Row], dict[str, Any], set[int]]:
    """The rows for an edit, every fifth image one that does not match; its filter; and what that must find."""
    chosen = EDITS[edit]
    numbers = range(1, images + 1)
    ids = dealt(order, [(n,) for n in numbers], [(n, k) for n in numbers for k in range(objects)])
    rows, by_hand = [], set()
    for name, key in ids.items():
        fits = name[0] % 5 != 0
        if len(name) == 1:
            tags, crop = chosen.matching if fits else chosen.other
            rows.append(an_image(key, tags, crop=crop))
        else:
            tags, crop = chosen.of_object
            rows.append(an_object(key, ids[name[:1]], tags, crop=crop))
        if fits:
            by_hand.add(key)
    return rows, images_or_objects_of(chosen.condition), by_hand


@pytest.mark.parametrize('size', SIZES, ids=SIZE_NAMES)
@pytest.mark.parametrize('order', ORDERS)
@pytest.mark.parametrize('edit', list(EDITS))
def test_1_an_edit_takes_every_object_whose_image_it_edited_too(spec, edit, order, size):
    """Remove tag x from the images that have it and from the objects whose image has it, and the like. The edit itself
    makes the image stop matching, in an earlier unit than its objects': they are due all the same. Every fifth image
    does not match. (6 images with 2 objects each; 1,500 with one, 1,500 ids after it, for the job's own size.)"""
    chosen = EDITS[edit]
    rows, node, by_hand = edited(edit, order, *((6, 2) if size else (1500, 1)))

    async def scenario(database):
        await plant(database, rows)
        expected = await due(database, chosen.operation, node, by_hand)
        await chosen.ask(filters=node, **chosen.values)
        await require_exact(database, expected, await to_the_end(database))

    spec(scenario, size)


# --- Rule 1: objects judged by their image's other objects ---


class Marked(NamedTuple):
    """An operation that takes an object's mark away, and its filter for the marked."""

    has_mark: dict[str, Any]
    ask: Callable[..., Awaitable[uuid.UUID]]
    values: dict[str, Any]


# Every sample the first two change gets something new, so a change shows on one without the mark too.
OPERATIONS = {
    'tag': Marked(HAS_X, tag, {'add': ['done'], 'remove': ['x']}),
    'set': Marked(CORN, assign, {'metadata': {'crop': 'soy', 'done': True}}),
    'delete': Marked(CORN, delete, {}),
}


def families(order: str, images: int, marked: int) -> tuple[dict[tuple, int], list[Row], dict[str, set[int]]]:
    """Images with `marked` objects that have the mark (tag x, and crop corn) and one other object each; every fifth
    image's objects have none. The ids: the images, then the marked, then the others, or the images last. Returns the
    ids by name, the rows, and the ids of: the images `with` a mark and `without`, the `marked` objects, the others
    beside a marked one (`beside`), and all the objects of the images without (`apart`)."""
    numbers = range(1, images + 1)
    ids = dealt(
        order,
        [('image', n) for n in numbers],
        [('marked', n, k) for n in numbers for k in range(marked)],
        [('other', n) for n in numbers],
    )
    rows = []
    of: dict[str, set[int]] = {name: set() for name in ('with', 'without', 'marked', 'beside', 'apart')}
    for name, key in ids.items():
        fits = name[1] % 5 != 0
        if name[0] == 'image':
            rows.append(an_image(key, ['seen']))
            of['with' if fits else 'without'].add(key)
        else:
            has_mark = fits and name[0] == 'marked'
            tags, crop = (['x'], 'corn') if has_mark else (['seen'], 'wheat')
            rows.append(an_object(key, ids['image', name[1]], tags, crop=crop))
            of['marked' if has_mark else 'beside' if fits else 'apart'].add(key)
    return ids, rows, of


@pytest.mark.parametrize('size', SIZES, ids=SIZE_NAMES)
@pytest.mark.parametrize('order', ORDERS)
@pytest.mark.parametrize(
    'chosen',
    ['objects whose image has a marked one', 'objects whose image has none, or the marked'],
)
@pytest.mark.parametrize('operation', list(OPERATIONS))
def test_1_and_6_objects_are_judged_by_their_image_s_objects_as_they_were(spec, operation, chosen, order, size):
    """A filter on objects that looks through their image at its other objects. The marked objects lose their mark, or
    go, in an earlier unit than the others of their image: the others are due by what was there when the job decided.
    (6 images with two marked and one other each; 1,500 with one of each for the job's own size.)"""
    has_mark, ask, values = OPERATIONS[operation]
    _, rows, of = families(order, *((6, 2) if size else (1500, 1)))
    if chosen == 'objects whose image has a marked one':
        node = both(OBJECTS, parent_matches(has_object(has_mark)))
        by_hand = of['marked'] | of['beside']
    else:
        node = both(
            both(OBJECTS, parent_matches(both(has_object(has_mark), logic='NOT'))),
            both(OBJECTS, has_mark),
            logic='OR',
        )
        by_hand = of['marked'] | of['apart']

    async def scenario(database):
        await plant(database, rows)
        expected = await due(database, operation, node, by_hand)
        await ask(filters=node, **values)
        await require_exact(database, expected, await to_the_end(database))

    spec(scenario, size)


# --- Rule 1: one image of each group of duplicates ---

HASH = 'dhash_8'
COLLAPSE = {'field': '_dup', 'operator': 'collapse_duplicates', 'value': HASH}
COPIES = 3


async def copies(database, pictures: int) -> set[int]:
    """Different pictures, each there three times, as many ids apart as there are pictures; the runner's own job has
    found the duplicates. Returns the images shown with the duplicates collapsed: the first copy of each."""
    await plant(database, [an_image(key) for key in range(1, COPIES * pictures + 1)])
    async with setup(database) as connection:
        await connection.execute(
            """INSERT INTO sample_hashes (sample_id, field_name, hash_hex)
               SELECT id, $1::text, to_hex((id - 1) % $2::int) FROM samples""",
            HASH,
            pictures,
        )
    await test_duplicate_jobs.bootstrap(database, (HASH,))
    await upkeep(database)
    return set(range(1, pictures + 1))


async def upkeep(database) -> None:
    """The runner's upkeep of the duplicates: what its schedule queues, every few seconds in a server, run to its
    end."""
    for queued in await duplicate_jobs.schedule_duplicates(database.pool):
        await test_duplicate_jobs.finish(database, queued)


@pytest.mark.parametrize('size', SIZES, ids=SIZE_NAMES)
def test_1_a_delete_of_a_view_without_duplicates_leaves_the_other_copies(spec, size):
    """The view shows one image of each group and hides its copies. Deleting the shown one makes the next copy the
    shown one as soon as the runner's upkeep has run, here after every unit: it is not due. (6 pictures; 1,000 for the
    job's own size.)"""

    async def scenario(database):
        shown = await copies(database, 6 if size else 1000)
        expected = await due(database, 'delete', both(COLLAPSE), shown)
        await delete(filters=both(COLLAPSE))
        job = await to_the_end(database, after_each=lambda: upkeep(database))
        await require_exact(database, expected, job)

    spec(scenario, size)


def test_7_it_is_the_upkeep_and_not_the_job_that_shows_the_next_copies(spec):
    """The same delete with no upkeep while it runs: the shown ones go. The job itself makes no other copy match: the
    filter finds nothing when it has ended, and the next copies once the upkeep has run."""

    async def scenario(database):
        shown = await copies(database, 6)
        expected = await due(database, 'delete', both(COLLAPSE), shown)
        await delete(filters=both(COLLAPSE))
        await require_exact(database, expected, await to_the_end(database))
        assert await matching(database, both(COLLAPSE)) == set()
        await upkeep(database)
        assert await matching(database, both(COLLAPSE)) == {key + 6 for key in shown}

    spec(scenario, 1)


# --- Rule 1: objects that name an object with no image ---

NOBODY = 999_999  # an id no sample has
KINDS = {'image gone': ['image_gone'], 'object': ['object'], 'both': ['image_gone', 'object']}


def chains(order: str, length: int) -> tuple[list[Row], list[set[int]]]:
    """Objects with no image, in three groups: each of the first names a sample that does not exist, each of the
    second one of the first, each of the third one of the second. `images first`: the named one has the lower id."""
    numbers = range(length)
    groups = [[(group, n) for n in numbers] for group in range(3)]
    if order == 'objects first':  # the naming one has the lower id
        groups.reverse()
    ids = {name: key for key, name in enumerate((name for group in groups for name in group), start=1)}
    rows = [
        an_object(key, None, parent_id=ids[name[0] - 1, name[1]] if name[0] else NOBODY) for name, key in ids.items()
    ]
    return rows, [{ids[group, n] for n in numbers} for group in range(3)]


async def delete_unlinked(kinds: list[str]) -> tuple[uuid.UUID, int]:
    """The unlinked objects' own delete: its job, and how many it told the user it would delete."""
    response = await datasets.delete_unlinked_objects(1, datasets.UnlinkedObjectsDelete(kinds=kinds), USER)
    return test_bulk_jobs.submitted(response), json.loads(response.body)['expected']


@pytest.mark.parametrize('size', SIZES, ids=SIZE_NAMES)
@pytest.mark.parametrize('order', ORDERS)
@pytest.mark.parametrize('kinds', list(KINDS))
def test_1_the_unlinked_objects_own_delete_takes_what_it_said(spec, kinds, order, size):
    """The page asks "Delete the 1,500 objects whose image is gone?" and says that the 3,000 naming another object stay.
    Deleting an object makes the image of the one that names it gone: that one is of the kind it was when the job
    decided. (6 objects a group; 1,500 for the job's own size.) The order is of the named object and the one that names
    it."""
    rows, (gone, naming, naming_those) = chains(order, 6 if size else 1500)
    by_hand = {'image gone': gone, 'object': naming | naming_those, 'both': gone | naming | naming_those}[kinds]

    async def scenario(database):
        await plant(database, rows)
        node = both(unlinked_objects.filter_leaf(KINDS[kinds]))
        expected = await due(database, 'delete', node, by_hand)
        _, told = await delete_unlinked(KINDS[kinds])
        assert told == len(by_hand)
        await require_exact(database, expected, await to_the_end(database))

    spec(scenario, size)


def test_7_it_is_the_job_itself_that_makes_the_next_unlinked_objects_match(spec):
    """The same delete with nothing beside it, no upkeep and no other writer: when the first group is gone, the second
    is of the kind that was asked for, by the job's own work. It is not taken for that."""
    rows, (gone, naming, _) = chains('images first', 6)

    async def scenario(database):
        await plant(database, rows)
        node = both(unlinked_objects.filter_leaf(['image_gone']))
        expected = await due(database, 'delete', node, gone)
        await delete_unlinked(['image_gone'])
        await require_exact(database, expected, await to_the_end(database))
        assert await matching(database, node) == naming

    spec(scenario, 1)


# --- Rule 5: every operation that takes a filter, however it is asked for ---

VECTORS = 'clip'
HAS_A_VECTOR = {'field': f'embeddings.{VECTORS}', 'operator': 'exists'}


@pytest.mark.parametrize('size', SIZES, ids=SIZE_NAMES)
@pytest.mark.parametrize('order', ORDERS)
def test_5_deleting_vectors_takes_those_of_every_object_whose_image_had_one(spec, order, size):
    """The vectors of the images that have one, and of the objects whose image has one: deleting an image's makes its
    objects stop matching. Every fifth image has none, and every object has one."""
    images, objects = (6, 2) if size else (1500, 1)
    numbers = range(1, images + 1)
    ids = dealt(order, [(n,) for n in numbers], [(n, k) for n in numbers for k in range(objects)])

    async def scenario(database):
        rows = [an_object(key, ids[name[:1]]) if len(name) == 2 else an_image(key) for name, key in ids.items()]
        bare = {key for name, key in ids.items() if len(name) == 1 and name[0] % 5 == 0}
        await plant(database, rows, vectors=VECTORS, without_vector=bare)
        node = images_or_objects_of(HAS_A_VECTOR)
        expected = await due(database, 'vectors', node, {key for name, key in ids.items() if name[0] % 5})
        await delete_vectors(VECTORS, filters=node)
        await require_exact(database, expected, await to_the_end(database))

    spec(scenario, size)


class Answer:
    ok, status_code = True, 200

    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


class Session:
    """The SDK's HTTP session: it serves one saved view, keeps what is sent, and answers a request as the server does
    when it has queued a job."""

    def __init__(self, stages):
        self.stages, self.sent = stages, []

    def get(self, url, **_):
        return Answer([{'id': 1, 'name': 'the view', 'content': {'viewStages': self.stages}}])

    def post(self, url, json=None, **_):
        self.sent.append((url, json))
        return Answer({'job_id': str(uuid.uuid4()), 'state': 'queued'})


# What is called on the view, the operation, the filter of its one stage.
CALLS: dict[str, tuple[Callable[[Any], Any], str, dict[str, Any]]] = {
    'untag_samples': (lambda view: view.untag_samples(['x'], wait=False), 'tag', images_or_objects_of(HAS_X)),
    'tag_samples': (lambda view: view.tag_samples(['y'], wait=False), 'tag', images_or_objects_of(LACKS_Y)),
    'set_values': (lambda view: view.set_values('crop', 'soy', wait=False), 'set', images_or_objects_of(CORN)),
    'delete_samples': (
        lambda view: view.delete_samples(wait=False),
        'delete',
        both(OBJECTS, parent_matches(has_object(CORN))),
    ),
    'delete_embeddings': (
        lambda view: view.delete_embeddings(VECTORS, wait=False),
        'vectors',
        images_or_objects_of(HAS_A_VECTOR),
    ),
    'delete_samples, duplicates collapsed': (lambda view: view.delete_samples(wait=False), 'delete', COLLAPSE),
}


@pytest.mark.parametrize('call', list(CALLS))
def test_5_a_view_loaded_in_the_sdk_changes_what_it_showed(world, monkeypatch, call):
    """A saved view that holds such a filter, loaded with `load_view`, and each call of a view that asks for a bulk
    job: what the SDK sends goes to the server's own API, signed in. Units of one sample, images first; the
    duplicates' upkeep after each unit where the view collapses them."""
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 1)
    act, operation, node = CALLS[call]

    async def scenario(w):
        database = w.database
        await w.share(1, POWER, 'edit')
        if node is COLLAPSE:
            await copies(database, 4)
        else:
            rows = [an_image(key, ['x'], crop='corn') for key in (1, 2, 3)]
            rows += [an_image(4, ['y'], crop='wheat')]
            # Each image has an object of corn, then each another one of wheat.
            rows += [an_object(4 + key, key, ['x'], crop='corn') for key in (1, 2, 3)]
            rows += [an_object(8 + key, key, ['x'], crop='wheat') for key in (1, 2, 3, 4)]
            await plant(database, rows, vectors=VECTORS, without_vector=[4])
        dataset = test_load_saved_view.dataset_with_views()
        dataset._id, dataset.client.session = 1, Session([test_load_saved_view.stage('the stage', node)])
        act(dataset.load_view('the view'))
        ((url, body),) = dataset.client.session.sent
        expected = await due(database, operation, both(node))
        answer = await w.call(POWER, 'POST', url.removeprefix('http://test.invalid'), json=body)
        assert answer.status_code == 202, answer.text
        job = await to_the_end(database, after_each=(lambda: upkeep(database)) if node is COLLAPSE else None)
        await require_exact(database, expected, job)

    world(lambda w: asyncio.wait_for(scenario(w), CEILING_SECONDS))


# --- Rule 6: ids sent together with such a filter ---

# The order of the ids, the size of a unit, and the images: 100 a unit is several units of images whose objects are all
# in earlier ones.
LISTED = [('objects first', 1, 6), ('objects first', 4, 6), ('objects first', 1000, 6), ('objects first', 100, 150)]


def with_or_without(chosen: str, has_mark: dict[str, Any], of: dict[str, set[int]]) -> tuple[dict[str, Any], set[int]]:
    """The images with a marked object, or those without one, and the marked objects: the filter, and what it finds."""
    looks = has_object(has_mark)
    if chosen == 'images without a marked object, or the marked':
        looks = both(looks, logic='NOT')
    own = of['without'] if chosen == 'images without a marked object, or the marked' else of['with']
    return both(both(IMAGES, looks), both(OBJECTS, has_mark), logic='OR'), own | of['marked']


@pytest.mark.parametrize(('order', 'size', 'images'), [*LISTED, ('images first', 4, 6)])
@pytest.mark.parametrize(
    'chosen',
    ['images with a marked object, or the marked', 'images without a marked object, or the marked'],
)
@pytest.mark.parametrize('operation', list(OPERATIONS))
def test_6_a_list_of_ids_with_such_a_filter(spec, operation, chosen, order, size, images):
    """The marked objects lose their mark, or go, before their image is judged. The list names every sample but each
    seventh, and an id nobody has: only what it names is changed (a delete takes the objects of its images too)."""
    has_mark, ask, values = OPERATIONS[operation]
    ids, rows, of = families(order, images, 1)
    node, by_hand = with_or_without(chosen, has_mark, of)
    listed = {key for key in ids.values() if key % 7}

    async def scenario(database):
        await plant(database, rows)
        expected = await due(database, operation, node, by_hand & listed, among=listed)
        await ask(filters=node, sample_ids=[*sorted(listed, reverse=True), 77_777], **values)
        await require_exact(database, expected, await to_the_end(database))

    spec(scenario, size)


@pytest.mark.parametrize('size', [1, 4])
def test_6_each_sample_keeps_its_own_values_beside_its_id(spec, size):
    """Every sample's own values, sent with such a filter: the listed that match each get theirs, no other's, and the
    listed that don't get nothing."""
    ids, rows, of = families('objects first', 6, 1)
    node, by_hand = with_or_without('images without a marked object, or the marked', CORN, of)
    listed = {key for key in ids.values() if key % 7}

    async def scenario(database):
        await plant(database, rows)
        expected = await due(database, 'set', node, by_hand & listed, among=listed)
        own = [{'sample_id': key, 'metadata': {'crop': 'soy', 'own': f'of {key}'}} for key in sorted(listed)]
        await assign(updates=own, filters=node)
        job = await to_the_end(database)
        await require_exact(database, expected, job)
        now = await contents(database)
        given = {key: sample.metadata['own'] for key, sample in now.items() if 'own' in sample.metadata}
        assert given == {key: f'of {key}' for key in by_hand & listed}

    spec(scenario, size)


@pytest.mark.parametrize('operation', list(OPERATIONS))
def test_6_a_selection_with_such_a_filter_and_some_left_out(spec, operation):
    """The same with a Select-All token in place of the list, and two of its samples left out by name."""
    has_mark, ask, values = OPERATIONS[operation]
    ids, rows, of = families('objects first', 11, 1)
    node, by_hand = with_or_without('images without a marked object, or the marked', has_mark, of)
    # The three match, and are not in what was asked for. Images 5 and 10 are the two without a marked object.
    not_selected, left_out = {ids['marked', 3, 0]}, {ids['marked', 2, 0], ids['image', 5]}
    among = set(ids.values()) - not_selected - left_out

    async def scenario(database):
        await plant(database, rows)
        selection = datasets.SelectionTokenRequest(
            filters={'field': 'id', 'operator': 'not in', 'value': sorted(not_selected)},
        )
        made = await datasets.create_selection_token(1, selection, user=USER)
        assert made['count'] == len(ids) - 1
        expected = await due(database, operation, node, by_hand & among, among=among)
        await ask(filters=node, selection_token=made['token'], excluded_ids=sorted(left_out), **values)
        await require_exact(database, expected, await to_the_end(database))

    spec(scenario, 1)
