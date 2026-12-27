"""A revert writes the rows that differ from the version and no other, and the dataset is the version afterwards, to the
letter. Written from the piece's contract (its rules 2, 3 and 4, and point 3 of its section 0) and from what the release
before does, not from the change.

WHO IS WRITTEN is read from the rows themselves: each row's version (its xmin) before the revert and after it. A revert
is one transaction, so a row it wrote is another one afterwards, whatever it holds. THE LETTER is the columns read back
as texts, the metadata's text, the path and the lists among them, against what was read when the version was made; and
the comparison with the version has to say that nothing differs as well.

Each case is one dataset of eight samples, laid anew with a version of its own, then changed, then reverted, all in one
database; it is made once and asked by several tests, so that each rule fails by itself. The samples' ids lie 4,100
apart, so that each has a block of its own in the followers' log.

What a revert must write is told apart from what it may: it must write a row of the version whose own columns differ,
and one that comes back; it may write one whose derived image changes with it (an object that gains or loses its image,
which the table's triggers write)."""

import asyncio
import contextlib
import json
import os
import random
from collections.abc import AsyncIterator, Iterator
from typing import Any, NamedTuple

import pytest

from backend.database import Database
from backend.routers import versions
from backend.tests.test_field_registry_postgres import USER
from backend.tests.test_revert_reads_by_rows_spec import LIMIT, SCHEMA, app_on, new_database

pytestmark = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)

BLOCK = 4096  # the samples of a block of the followers' log
A, B, C, PLAIN, OF_A, ALSO_OF_A, OF_B, WAITING, NEW, OF_NEW = (11 + 4_100 * n for n in range(10))


class Sample(NamedTuple):
    id: int
    kind: str
    metadata: str
    tags: list[str] | None = ['train', 'corn']
    place: str | None = 'SRID=4326;POINT(10 20)'
    heading: float | None = 90.0
    pests: list[str] | None = ['mite', 'aphid']


WHOLE = '{"score": 1.0, "box": [0.50, 1], "crop": "corn", "note": null}'
# The version's samples. PLAIN has nothing but its path; WAITING is an object that names an image that comes later.
FIRST = [
    Sample(A, 'image', WHOLE),
    Sample(B, 'image', WHOLE),
    Sample(C, 'image', WHOLE),
    Sample(PLAIN, 'image', '{}', None, None, None, None),
    Sample(OF_A, 'object', f'{{"parent_id": {A}, "label": "weed", "score": 1.0}}'),
    Sample(ALSO_OF_A, 'object', f'{{"parent_id": {A}, "label": "crop", "score": 1.0}}'),
    Sample(OF_B, 'object', f'{{"parent_id": {B}, "label": "weed", "score": 1.0}}'),
    Sample(WAITING, 'object', f'{{"parent_id": {NEW}, "label": "weed", "score": 1.0}}'),
]
ADDED = [Sample(NEW, 'image', WHOLE), Sample(OF_NEW, 'object', f'{{"parent_id": {NEW}, "label": "weed"}}')]

WRITE = """
    INSERT INTO samples (id, dataset_id, filepath, media_type, metadata, tags, location, heading, pests, created_at,
                         last_modified_at)
    VALUES ($1::int, 1, 's3://laid/' || $1::int || '.jpg', $2, $3::text::jsonb, $4::text[], $5::text::geometry, $6,
            $7::text[], '2026-01-01T00:00:00Z', '2026-01-02T00:00:00Z')"""


async def write(database: Database, samples: list[Sample]) -> None:
    for sample in samples:
        await database.execute(WRITE, *sample)


# --- What is changed since the version ---


def on(sample: int, assignment: str) -> str:
    return f'UPDATE samples SET {assignment} WHERE id = {sample}'


def key(sample: int, metadata: str) -> str:
    return on(sample, f"metadata = metadata || '{metadata}'")


# One change to one sample: each column a revert sets, alone, and each way in which its text can differ.
EDITS = {
    'a number': [key(A, '{"score": 2}')],
    'the text of a number, 1 for 1.0': [key(A, '{"score": 1}')],
    'the text of a number in a list, 0.5 for 0.50': [key(A, '{"box": [0.5, 1]}')],
    'a key added': [key(A, '{"new": "x"}')],
    'a key added that says nothing': [key(A, '{"new": null}')],
    'a key gone': [on(A, "metadata = metadata - 'crop'")],
    'a key that said nothing gone': [on(A, "metadata = metadata - 'note'")],
    'the first key': [key(PLAIN, '{"score": 2}')],
    'every key gone': [on(A, "metadata = '{}'")],
    'a tag added': [on(A, "tags = '{train,corn,checked}'")],
    'a tag twice': [on(A, "tags = '{train,corn,corn}'")],
    'the order of the tags': [on(A, "tags = '{corn,train}'")],
    'no tags': [on(A, "tags = '{}'")],
    'tags never set': [on(A, 'tags = NULL')],
    'the first tag': [on(PLAIN, "tags = '{checked}'")],
    'an empty list of tags for none': [on(PLAIN, "tags = '{}'")],
    'the path': [on(A, "filepath = 's3://moved/a.jpg'")],
    'the kind of media': [on(A, "media_type = 'video'")],
    'the place': [on(A, "location = 'SRID=4326;POINT(10 21)'")],
    'the place gone': [on(A, 'location = NULL')],
    'the first place': [on(PLAIN, "location = 'SRID=4326;POINT(1 2)'")],
    'the heading': [on(A, 'heading = 91')],
    'the heading gone': [on(A, 'heading = NULL')],
    'the first heading': [on(PLAIN, 'heading = 0')],
    'a list': [on(A, "pests = '{aphid}'")],
    'the order of a list': [on(A, "pests = '{aphid,mite}'")],
    'an empty list': [on(A, "pests = '{}'")],
    'a list never set': [on(A, 'pests = NULL')],
    'an empty list for one never set': [on(PLAIN, "pests = '{}'")],
    'a list field of a later time': [on(A, "later = '{x}'")],
    'the image of an object': [key(OF_A, f'{{"parent_id": {B}}}')],
    'the text of a number of an object': [key(OF_A, '{"score": 1}')],
    'an image made an object': [on(B, f"""media_type = 'object', metadata = '{{"parent_id": {A}}}'""")],
    'an object made an image': [on(OF_A, "media_type = 'image'")],
}
GONE = 'DELETE FROM samples WHERE id = {}'
COME = 'the samples added since come'  # ADDED: not a statement
# Samples gone and come, and several changes at once.
MIXED = {
    'one object deleted': [GONE.format(OF_A)],
    'one image deleted, with its two objects': [GONE.format(A)],
    'an image and its object added, whose image another waited for': [COME],
    'every column of one sample': [
        *EDITS['the text of a number, 1 for 1.0'],
        *EDITS['the order of the tags'],
        *EDITS['the path'],
        *EDITS['the kind of media'],
        *EDITS['the place'],
        *EDITS['the heading gone'],
        *EDITS['a list never set'],
        *EDITS['a list field of a later time'],
    ],
    'the text of one sample and the value of another': [key(A, '{"score": 1}'), key(B, '{"score": 7}')],
    'an image deleted, two samples changed and an image added': [
        GONE.format(B),
        COME,
        *EDITS['the order of the tags'],
        *EDITS['the text of a number of an object'],
    ],
}


def by_lot(seed: int) -> list[str]:
    """A history dealt at random, the same for the same seed on every machine."""
    dealt = random.Random(seed)
    steps = [step for name in dealt.sample(sorted(EDITS), dealt.randint(3, 8)) for step in EDITS[name]]
    steps += [GONE.format(sample) for sample in dealt.sample([A, B, C, OF_A, OF_B], dealt.randint(0, 2))]
    steps += [COME] * dealt.randint(0, 1)
    dealt.shuffle(steps)
    return steps


MIXED |= {f'dealt at random, {seed}': by_lot(seed) for seed in range(1, 9)}

EXACT, KEEPING, BRINGING = 'exact', 'keeping what is newer', 'keeping what is newer and bringing back'
CHOICES: dict[str, dict[str, bool]] = {
    EXACT: {'exact_membership': True},
    KEEPING: {},
    BRINGING: {'restore_deleted': True},
}
SINGLE = [(name, kind) for name in EDITS for kind in (EXACT, KEEPING)]
SEVERAL = [(name, kind) for name in MIXED for kind in (EXACT, BRINGING)]
CASES = SINGLE + SEVERAL
cases = pytest.mark.parametrize(('name', 'kind'), CASES)


# --- The rows ---

COLUMNS = """
    SELECT id, xmin::text AS version, filepath, media_type, tags, metadata::text AS metadata,
           location::text AS location, heading::text AS heading, pests, later, created_at,
           parent_id, lon, lat, last_modified_at, modified_by_user_id
      FROM samples WHERE dataset_id = 1"""
OWN = ('filepath', 'media_type', 'tags', 'metadata', 'location', 'heading', 'pests', 'later', 'created_at')
Rows = dict[int, dict[str, Any]]


async def rows_of(database: Database) -> Rows:
    return {row['id']: dict(row) for row in await database.fetch(COLUMNS)}


def own(row: dict[str, Any]) -> dict[str, Any]:
    """The columns a version records, as texts and lists: to the letter."""
    return {column: row[column] for column in OWN}


def valued(row: dict[str, Any]) -> dict[str, Any]:
    """The same with the metadata by value: 1.0 is 1."""
    return {**own(row), 'metadata': json.loads(row['metadata'] or 'null')}


def by_its_place(row: dict[str, Any]) -> tuple[Any, Any]:
    return row['lon'], row['lat']


def by_the_rule(rows: Rows) -> dict[int, int | None]:
    """Each sample's image: the one an object names, when it is there and is no object."""
    images = {number for number, row in rows.items() if row['media_type'] != 'object'}
    links = {}
    for number, row in rows.items():
        named = (json.loads(row['metadata'] or 'null') or {}).get('parent_id')
        links[number] = named if number not in images and named in images else None
    return links


class Outcome(NamedTuple):
    first: Rows  # as the version was made
    changed: Rows  # as the revert found them
    after: Rows
    answer: dict[str, Any]
    differences: tuple[int, int, int, int]  # added, removed, modified and unchanged, says the comparison
    told: set[int]  # the blocks the followers' log names

    @property
    def written(self) -> set[int]:
        before = {number: row['version'] for number, row in self.changed.items()}
        return {number for number, row in self.after.items() if row['version'] != before.get(number)}

    @property
    def there(self) -> set[int]:
        """The version's samples that the revert found."""
        return self.first.keys() & self.changed.keys()

    @property
    def back(self) -> set[int]:
        return self.first.keys() & self.after.keys() - self.changed.keys()

    @property
    def gone(self) -> set[int]:
        return self.changed.keys() - self.after.keys()

    @property
    def relinked(self) -> set[int]:
        both = self.changed.keys() & self.after.keys()
        return {number for number in both if self.changed[number]['parent_id'] != self.after[number]['parent_id']}

    @property
    def valued_otherwise(self) -> set[int]:
        return {number for number in self.there if valued(self.first[number]) != valued(self.changed[number])}


# --- Each case, made once ---


@contextlib.asynccontextmanager
async def world(patched: pytest.MonkeyPatch) -> AsyncIterator[Database]:
    """A database with one empty dataset, followed, whose fields have types, and two list columns: `pests` is the
    dataset's list field, `later` one it gets after each version is made."""
    async with new_database() as name, app_on(name, patched) as database:
        await database.execute(SCHEMA.read_text())
        await database.execute(
            """INSERT INTO datasets (id, name, is_global, everyone_level, followed)
               VALUES (1, 'reverted', TRUE, 3, TRUE)""",
        )
        for column in ('pests', 'later'):
            await database.execute(f'ALTER TABLE samples ADD COLUMN {column} TEXT[]')
            await database.execute('INSERT INTO sample_array_columns (column_name) VALUES ($1)', column)
        await database.execute(
            """INSERT INTO dataset_fields (dataset_id, field_name, field_type, origin)
               SELECT 1, name, type, CASE type WHEN 'list' THEN 'native_array' ELSE 'metadata' END
                 FROM unnest('{score,crop,note,parent_id,label,pests}'::text[],
                             '{number,string,string,number,string,list}'::text[]) AS f(name, type)""",
        )
        yield database


async def lay_anew(database: Database, name: str) -> int:
    """The version's samples as they were, and a version of them."""
    await database.execute('DELETE FROM samples WHERE dataset_id = 1')
    await database.execute("DELETE FROM dataset_fields WHERE field_name = 'later'")
    await write(database, FIRST)
    ours = (await versions.create_version(1, versions.CreateVersionRequest(name=name)))['id']
    await database.execute(
        "INSERT INTO dataset_fields (dataset_id, field_name, field_type, origin) "
        "VALUES (1, 'later', 'list', 'native_array')",
    )
    return ours


async def change(database: Database, steps: list[str]) -> None:
    for step in steps:
        if step == COME:
            await write(database, ADDED)
        else:
            await database.execute(step)


async def reverted(database: Database, ours: int, first: Rows, kind: str) -> Outcome:
    changed = await rows_of(database)
    await database.execute('DELETE FROM sample_block_changes')
    answer = await versions.revert_to_version(1, ours, user=USER, **CHOICES[kind])
    told = {row['block_id'] for row in await database.fetch('SELECT block_id FROM sample_block_changes')}
    after = await rows_of(database)
    compared = await versions.diff_current(1, ours)
    differences = (compared['added'], compared['removed'], compared['modified'], compared['unchanged'])
    return Outcome(first, changed, after, answer, differences, told)


@pytest.fixture(scope='module')
def outcomes() -> dict[tuple[str, str], Outcome | Exception]:
    """What came of every case, or the error it ended with."""

    async def every_case() -> dict[tuple[str, str], Outcome | Exception]:
        found: dict[tuple[str, str], Outcome | Exception] = {}
        with pytest.MonkeyPatch.context() as patched:
            async with asyncio.timeout(LIMIT), world(patched) as database:
                for name, kind in CASES:
                    ours = await lay_anew(database, f'{name}, {kind}')
                    first = await rows_of(database)
                    await change(database, {**EDITS, **MIXED}[name])
                    try:
                        found[name, kind] = await reverted(database, ours, first, kind)
                    except Exception as error:
                        found[name, kind] = error
        return found

    return asyncio.run(every_case())


@pytest.fixture
def outcome(outcomes, name, kind) -> Iterator[Outcome]:
    found = outcomes[name, kind]
    if isinstance(found, Exception):
        raise AssertionError(f'the revert ended with {type(found).__name__}: {found}') from found
    yield found


# --- Rule 2: only the rows that differ are written ---


@cases
def test_2_a_revert_writes_the_rows_that_differ_and_no_other(outcome):
    differ = {number for number in outcome.there if own(outcome.first[number]) != own(outcome.changed[number])}
    must = differ | outcome.back
    may = must | outcome.relinked
    assert must <= outcome.written <= may, (
        f'{len(outcome.written)} rows written: {sorted(outcome.written)}; '
        f'{len(must)} differ from the version or come back: {sorted(must)}'
    )


@cases
def test_2_the_stamp_is_given_by_the_value_as_before(outcome):
    """When a sample was last changed, and by whom. A row that differs in its text alone is written and not stamped, and
    so is an object whose image is one again, or none. An object that loses the image an exact revert removes is: the
    revert takes the image out of its metadata before the image goes, and then puts the version's back."""
    stamped = {
        number: outcome.after[number]['modified_by_user_id']
        for number in outcome.there
        if outcome.after[number]['last_modified_at'] != outcome.changed[number]['last_modified_at']
        or outcome.after[number]['modified_by_user_id'] != outcome.changed[number]['modified_by_user_id']
    }
    lost = {number for number in outcome.there if outcome.changed[number]['parent_id'] in outcome.gone}
    assert stamped == dict.fromkeys(outcome.valued_otherwise | lost, USER['id'])


# --- Rule 3: the dataset is the version ---


@cases
def test_3_after_a_revert_the_versions_samples_are_the_versions_to_the_letter(outcome, kind):
    """By the columns themselves, the path among them, and what is derived from them: a sample's place on the map, and
    an object's image."""
    first, after = outcome.first, outcome.after
    kept = set() if kind == EXACT else outcome.changed.keys() - first.keys()
    assert after.keys() == first.keys() | kept
    assert {number: own(after[number]) for number in first} == {number: own(row) for number, row in first.items()}
    assert {n: by_its_place(after[n]) for n in first} == {n: by_its_place(row) for n, row in first.items()}
    assert {number: row['parent_id'] for number, row in after.items()} == by_the_rule(after)
    for number in kept:
        assert own(after[number]) == own(outcome.changed[number])


@cases
def test_3_the_comparison_says_that_nothing_differs(outcome, kind):
    kept = 0 if kind == EXACT else len(outcome.changed.keys() - outcome.first.keys())
    assert outcome.differences == (kept, 0, 0, len(FIRST))


# --- Rule 4: what a caller and a follower are told ---


@cases
def test_4_the_answer_counts_as_before(outcome):
    """Reverted: the version's samples that were still there, written or not. Restored: those that came back. Removed:
    those added since, an image's objects among them."""
    counts = {what: outcome.answer[f'samples_{what}'] for what in ('reverted', 'restored', 'removed')}
    assert counts == {
        'reverted': len(outcome.there),
        'restored': len(outcome.back),
        'removed': len(outcome.gone),
    }


@cases
def test_4_the_followers_log_names_the_samples_that_changed(outcome):
    """By their blocks: a sample whose text alone was put back holds the same values, and no follower is told."""
    changed = outcome.valued_otherwise | outcome.back | outcome.gone | outcome.relinked
    assert outcome.told == {number // BLOCK for number in changed}


# --- Rule 2: when nothing differs, nothing is written ---

# What was done to the version itself (its id for {}), as an older release left it, and to the dataset since.
ALIKE = {
    'nothing changed': [],
    'the same keys sent in another order': [
        on(A, """metadata = '{"note": null, "crop": "corn", "box": [0.50, 1], "score": 1.0}'"""),
    ],
    'a sample added since': [COME],
    'a version that recorded no place, no heading and no kind': [
        'UPDATE dataset_versions SET snapshot_format = 1 WHERE id = {}',
        'UPDATE version_snapshots SET location = NULL, heading = NULL, media_type = NULL, created_at = NULL '
        'WHERE version_id = {}',
    ],
    'a version that recorded no place, and a sample moved since': [
        'UPDATE dataset_versions SET snapshot_format = 1 WHERE id = {}',
        'UPDATE version_snapshots SET location = NULL, heading = NULL WHERE version_id = {}',
        *EDITS['the place'],
        *EDITS['the heading'],
    ],
    "a version that holds a key named as a sample's own field": [
        """UPDATE version_snapshots SET metadata = metadata || '{{"tags": ["old"], "media_type": "old"}}'
            WHERE version_id = {}""",
    ],
}


@pytest.mark.parametrize('name', ALIKE)
def test_2_where_nothing_differs_nothing_is_written(name):
    """Every sample is the same row afterwards, its version, its stamp and what is derived included. A version of an
    older release says nothing of a sample's place or kind where it recorded none, and its keys that name a sample's
    own fields are left out of a restore: neither is a difference."""

    async def scenario() -> None:
        with pytest.MonkeyPatch.context() as patched:
            async with asyncio.timeout(LIMIT), world(patched) as database:
                ours = await lay_anew(database, 'ours')
                first = await rows_of(database)
                steps = [step if step == COME or '{}' not in step else step.format(ours) for step in ALIKE[name]]
                await change(database, steps)
                done = await reverted(database, ours, first, KEEPING)
                assert {
                    'rows written': sorted(done.written),
                    'what the followers are told': done.told,
                    'reverted, says the answer': done.answer['samples_reverted'],
                } == {
                    'rows written': [],
                    'what the followers are told': set(),
                    'reverted, says the answer': len(FIRST),
                }
                assert done.after == done.changed

    asyncio.run(scenario())


# --- Section 0, point 3: lon and lat are no longer filled in passing ---


def test_0_a_place_without_its_lon_and_lat_does_not_get_them_from_a_revert_that_does_not_change_it():
    """A row written with the triggers off, as no upload writes one. scripts/backfill_sample_lonlat.py mends such rows;
    a revert did so by accident, as it wrote every row again."""

    async def scenario() -> None:
        with pytest.MonkeyPatch.context() as patched:
            async with asyncio.timeout(LIMIT), world(patched) as database:
                ours = await lay_anew(database, 'ours')
                async with database.pool.acquire() as connection, connection.transaction():
                    await connection.execute('SET LOCAL session_replication_role = replica')
                    await connection.execute(on(C, 'lon = NULL, lat = NULL'))
                first = await rows_of(database)
                await change(database, EDITS['a number'])
                done = await reverted(database, ours, first, EXACT)
                assert own(done.after[A]) == own(first[A])  # the revert did its work
                assert done.after[C]['location'] is not None
                assert by_its_place(done.after[C]) == (None, None)

    asyncio.run(scenario())


# --- Rule 8: what stays, where no other test says it ---


@pytest.mark.parametrize('kind', CHOICES)
def test_8_a_sample_of_the_version_that_is_in_another_dataset_now_stays_there_as_it_is(kind):
    """A script moved it. A revert brings back the samples that are gone, and this one is not: its id is taken, though
    by no row of the dataset. (A search for it among the dataset's samples alone would insert it again, against the
    key.)"""

    async def scenario() -> None:
        with pytest.MonkeyPatch.context() as patched:
            async with asyncio.timeout(LIMIT), world(patched) as database:
                await database.execute("INSERT INTO datasets (id, name) VALUES (2, 'the other')")
                ours = await lay_anew(database, 'ours')
                await change(database, [on(C, 'dataset_id = 2'), *EDITS['a number']])
                moved = 'SELECT xmin::text, dataset_id, metadata::text FROM samples WHERE id = $1'
                before = tuple(await database.fetchrow(moved, C))
                answer = await versions.revert_to_version(1, ours, user=USER, **CHOICES[kind])
                assert (answer['samples_reverted'], answer['samples_restored']) == (len(FIRST) - 1, 0)
                assert tuple(await database.fetchrow(moved, C)) == before
                assert (await versions.diff_current(1, ours))['removed'] == 1

    asyncio.run(scenario())


def test_8_a_deleted_sample_whose_path_a_newer_one_has_does_not_come_back_beside_it():
    """A revert that keeps newer samples leaves it out, brings back the other, and counts what came."""

    async def scenario() -> None:
        with pytest.MonkeyPatch.context() as patched:
            async with asyncio.timeout(LIMIT), world(patched) as database:
                ours = await lay_anew(database, 'ours')
                taken = f"filepath = 's3://laid/{C}.jpg'"
                await change(database, [GONE.format(C), GONE.format(OF_B), COME, on(NEW, taken)])
                answer = await versions.revert_to_version(1, ours, user=USER, **CHOICES[BRINGING])
                counts = (answer['samples_reverted'], answer['samples_restored'], answer['samples_removed'])
                assert counts == (len(FIRST) - 2, 1, 0)
                there = await rows_of(database)
                assert C not in there and OF_B in there and there[NEW]['filepath'] == f's3://laid/{C}.jpg'

    asyncio.run(scenario())
