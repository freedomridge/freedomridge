"""Stored values fit their field's type (contract g15, pull request B): the repair at the upgrade (rule 2.1), and two
ways back of rule 2.2 that need a database from before this release (a bulk job asked for before it; a mirror of a
repaired primary). Written from the contract, not from the code.

How a database comes to this release here, as an install's does: it is made from the schema.sql of the release before
the repair (the newest without its migration; test_upgrade_paths reads the releases the same way), its datasets,
field records and samples are put in by SQL as that release's writes and older ones left them, and it is brought up
by scripts/apply_migrations.sh, the runner an upgrade runs. The repair is migration 0046, found by its number. The
outcome is asked of what the surface shows afterwards: the schema's types, the samples' values (read back through the
API, and as the database spells them), what the runner printed of the migration, and the database's own records where
the contract names them (an index, a field's display type, its statistics). The other files:
test_stored_values_fit_spec_change.py (1.12), test_stored_values_fit_spec_restore.py (2.2's restore, 2.3's new state).

Where the contract leaves a point open, these tests read it this way:
- "The upgrade names it" and "a line a field": the runner prints the migration's NOTICEs that begin `0046:` as
  indented lines under `Applying 0046_….sql...` (scripts/apply_migrations.sh, `progress`), the prefix taken off; a
  line naming a field names it and its dataset (by id or by name). For a field repaired the line is asked to name the
  field and the type after; for a field left, the field and the kinds it holds ("list", "string"). The counts are not
  asserted: their wording is not given.
- "Run again it finds nothing to do": the migration's ledger row is taken out and the runner run again (as the
  protected-keys contract's second run was made); it succeeds, and no sample, field record or index changes.
- "A full refresh asked": the dataset's `stats_need_refresh` is true and its `stats_full_refreshed_at` empty afterwards
  (what the app's REQUEST_FULL_REFRESH sets), where they were planted false and set.
- "Statistics forgotten" for a field whose type changes: its row in dataset_field_stats is gone.
- A field's values "as it was stored": the database's text of each value is the same before and after.
- A bulk job "asked for before this release": asked for through the route on the database before the upgrade with a
  value that fits, its staged value then put in by SQL as one that does not (what a request before this release did
  not judge). Only the outcome is asked: after the upgrade the job ends, succeeded or failed, and no stored value of
  the field is text.
"""

import asyncio
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional
from unittest.mock import AsyncMock
from urllib.parse import urlparse
from uuid import UUID

import asyncpg
import httpx
import pytest

from backend import database as database_module
from backend import main
from backend.database import PLANNING, Database, init_connection
from backend.routers import datasets, versions
from backend.tests import test_upgrade_paths
from backend.tests.test_access_rule_spec import ADMIN, ROLES
from backend.tests.test_follower_sync import sync
from backend.tests.test_kinds_for_speed_spec import follow, the_mirror
from backend.tests.test_regions_spec import Regions
from backend.tests.test_write_keeps_type_spec import add, field_type, read_metadata
from backend.tests.test_write_keeps_type_spec_jobs import one_unit_a_run, run_out
from scripts.db_test_safety import require_container

ROOT = test_upgrade_paths.ROOT
MIGRATIONS = ROOT / 'backend/db/migrations'
database = test_upgrade_paths.database
pytestmark = pytest.mark.skipif(
    not (os.getenv('FRIDGE_TEST_POSTGRES_DSN') and os.getenv('FRIDGE_TEST_POSTGRES_CONTAINER')),
    reason='Requires disposable PostgreSQL',
)

Check = Callable[[Regions, 'Upgrade'], Awaitable[None]]


# --- A database of the release before, its state put in by SQL ---


def release_before_schema() -> str:
    """The schema.sql of the release before the one that brought the repair: the newest release in this checkout that
    does not hold the repair's migration file. It is looked for before the first release that holds the file, so a
    later release that folds the migration into a new baseline (and so no longer holds the file) is never taken."""
    releases = test_upgrade_paths.release_tags()
    assert releases, 'No release tags in this checkout: run `git fetch --tags`'
    name = migration_0046().name
    before: Optional[str] = None
    for tag in releases:
        held = subprocess.run(
            ['git', '-C', str(ROOT), 'cat-file', '-e', f'{tag}:backend/db/migrations/{name}'],
            capture_output=True,
        )
        if held.returncode == 0:
            break
        before = tag
    if before is None:
        pytest.fail(
            f'the oldest release in this checkout ({releases[0]}) already holds {name}: the release before the one '
            'that brought the repair is not here (run `git fetch --tags`)',
        )
    return subprocess.run(
        ['git', '-C', str(ROOT), 'show', f'{before}:backend/db/schema.sql'],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def migration_0046() -> Path:
    """The repair's migration, found by its number."""
    found = sorted(MIGRATIONS.glob('0046_*.sql'))
    if len(found) != 1:
        pytest.fail(f'this checkout has {len(found)} migration(s) numbered 0046: {[path.name for path in found]}')
    return found[0]


class Planting:
    """A connection to the database of the release before, to put its state in by SQL."""

    def __init__(self, connection: asyncpg.Connection):
        self.connection = connection

    async def dataset(self, name: str, fields: dict[str, str], rows: dict[str, str]) -> tuple[int, dict[str, int]]:
        """A dataset with these field records ({name: type}, metadata fields) and samples ({filepath: metadata as JSON
        text, written exactly so}); its statistics planted as fresh, so that a refresh asked afterwards shows."""
        dataset_id = await self.connection.fetchval('INSERT INTO datasets (name) VALUES ($1) RETURNING id', name)
        for field, kind in fields.items():
            origin = 'local' if field.startswith('@local.') else 'metadata'
            await self.connection.execute(
                'INSERT INTO dataset_fields (dataset_id, field_name, field_type, origin) VALUES ($1, $2, $3, $4)',
                dataset_id,
                field,
                kind,
                origin,
            )
        ids = {}
        for filepath, metadata in rows.items():
            ids[filepath] = await self.connection.fetchval(
                "INSERT INTO samples (dataset_id, filepath, media_type, metadata) VALUES ($1, $2, 'image', $3::jsonb) "
                'RETURNING id',
                dataset_id,
                filepath,
                metadata,
            )
        await self.connection.execute(
            'UPDATE datasets SET stats_need_refresh = FALSE, stats_full_refreshed_at = now() WHERE id = $1',
            dataset_id,
        )
        return dataset_id, ids

    async def execute(self, sql: str, *args: Any) -> str:
        return await self.connection.execute(sql, *args)


Plant = Callable[[Planting], Awaitable[Any]]


# --- The app on a database, as the region tests' world puts it on one ---


def on_database(url: str, monkeypatch: Any, folder: Path, scenario: Callable[[Regions], Awaitable[None]]) -> None:
    """`scenario` with the whole app on the database at `url`, a user of each role signed in with an API token."""
    monkeypatch.setattr(database_module, 'DATABASE_URL', url)
    monkeypatch.setenv('DATABASE_URL', url)
    monkeypatch.setattr(datasets, '_array_columns_cache', None)
    monkeypatch.setattr(datasets, 'require_free_space', AsyncMock())
    monkeypatch.setattr(datasets, 'validate_embedding_dims', AsyncMock())
    monkeypatch.setattr(versions, 'require_free_space', AsyncMock())
    monkeypatch.setattr(versions, 'estimate_snapshot_bytes', AsyncMock(return_value=0))

    async def body() -> None:
        pool = await asyncpg.create_pool(
            url,
            min_size=1,
            max_size=8,
            init=init_connection,
            server_settings={'statement_timeout': '30000', **PLANNING},
        )
        monkeypatch.setattr(database_module.db, 'pool', pool)
        database_ = Database()
        database_.pool = pool
        try:
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
                r = Regions(database_, client, url, folder, monkeypatch)
                for user_id, role in ROLES.items():
                    await r.user(user_id, role)
                await scenario(r)
        finally:
            await pool.close()

    asyncio.run(body())


# --- The upgrade ---


@dataclass
class Upgrade:
    """A database brought to this release: its name, and what the runner printed."""

    name: str
    output: str
    rerun: Callable[[], str]

    def said(self) -> list[str]:
        """What the runner printed of migration 0046: the indented lines under `Applying 0046_….sql...`, and any line
        that carries the prefix `0046: ` (its rest)."""
        lines = self.output.splitlines()
        said: list[str] = []
        applied = False
        for index, line in enumerate(lines):
            if re.fullmatch(r'Applying 0046_\S+\.sql\.\.\.', line.strip()):
                applied = True
                for following in lines[index + 1 :]:
                    if not following.startswith('  '):
                        break
                    said.append(following.strip())
            elif '0046: ' in line:
                said.append(line.split('0046: ', 1)[1].strip())
        if not applied:
            pytest.fail(f'the upgrade applied no migration numbered 0046:\n{self.output}')
        return said

    def names(self, dataset: tuple[int, str], field: str, *words: str) -> None:
        """A line of the migration's output names the field, its dataset (by id or name) and these words."""
        dataset_id, dataset_name = dataset
        said = self.said()
        found = [
            line
            for line in said
            if field in line
            and (re.search(rf'\b{dataset_id}\b', line) or dataset_name in line)
            and all(word in line for word in words)
        ]
        assert found, (f'no line of the upgrade names {field!r} of dataset {dataset} with {words}', said)


@pytest.fixture
def upgrade(database: Any, monkeypatch: Any, tmp_path: Path) -> Callable[..., None]:
    """upgrade(plant, check, before=None, from_backup=False): a database of the release before, `plant` putting its
    state in by SQL (and `before` run with the app on it), brought to this release by the runner (after a dump and
    restore of it when `from_backup`), then `check` run with the app on it."""
    make, psql, _, migrate = database

    def url_of(name: str) -> str:
        return urlparse(os.environ['FRIDGE_TEST_POSTGRES_DSN'])._replace(path=f'/{name}').geturl()

    def run(
        plant: Plant,
        check: Check,
        *,
        before: Optional[Callable[[Regions], Awaitable[None]]] = None,
        from_backup: bool = False,
    ) -> None:
        name = make(release_before_schema())

        async def planting() -> None:
            connection = await asyncpg.connect(url_of(name))
            try:
                await plant(Planting(connection))
            finally:
                await connection.close()

        asyncio.run(planting())
        if before is not None:
            on_database(url_of(name), monkeypatch, tmp_path, before)
        if from_backup:
            name = make(dump(name))
        result = migrate(name)
        assert result.returncode == 0, f'the upgrade failed\n{result.stdout}\n{result.stderr}'

        def rerun() -> str:
            migration = migration_0046()
            psql(name, f"DELETE FROM schema_migrations WHERE filename = '{migration.name}'")
            again = migrate(name)
            assert again.returncode == 0, f'the second run failed\n{again.stdout}\n{again.stderr}'
            return again.stdout

        found = Upgrade(name, result.stdout + result.stderr, rerun)
        on_database(url_of(name), monkeypatch, tmp_path, lambda r: check(r, found))

    return run


def dump(name: str) -> str:
    """A backup of the database: pg_dump's plain SQL of it."""
    container = require_container(os.environ['FRIDGE_TEST_POSTGRES_CONTAINER'])
    user = urlparse(os.environ['FRIDGE_TEST_POSTGRES_DSN']).username or 'freedomridge'
    return subprocess.run(
        ['docker', 'exec', container, 'pg_dump', '-U', user, '-d', name],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


# --- Reading the outcome ---


async def stored(r: Regions, dataset_id: int) -> dict[str, Any]:
    """Everything of the dataset a repair could change: each sample's metadata and own fields as the database spells
    them, its field records, its indexes on samples, its statistics' fields."""
    samples = await r.database.fetch(
        'SELECT filepath, metadata::text, local_metadata::text, last_modified_at FROM samples WHERE dataset_id = $1 '
        'ORDER BY filepath',
        dataset_id,
    )
    fields = await r.database.fetch(
        'SELECT field_name, field_type, display_type, overlay_config::text, is_promoted FROM dataset_fields '
        'WHERE dataset_id = $1 ORDER BY field_name',
        dataset_id,
    )
    indexes = await r.database.fetch(
        "SELECT indexname FROM pg_indexes WHERE tablename = 'samples' AND indexname LIKE $1 ORDER BY indexname",
        f'idx_samples_meta_{dataset_id}_%',
    )
    return {
        'samples': [tuple(row.values()) for row in samples],
        'fields': [tuple(row.values()) for row in fields],
        'indexes': [row['indexname'] for row in indexes],
    }


async def texts(r: Regions, dataset_id: int, field: str) -> dict[str, Optional[str]]:
    """The field's value in each sample, as the database spells it."""
    rows = await r.database.fetch(
        'SELECT filepath, (metadata -> $2)::text AS value FROM samples WHERE dataset_id = $1',
        dataset_id,
        field,
    )
    return {row['filepath']: row['value'] for row in rows}


async def record(r: Regions, dataset_id: int, field: str) -> Any:
    return await r.database.fetchrow(
        'SELECT field_type, display_type, overlay_config::text AS overlay, is_promoted FROM dataset_fields '
        'WHERE dataset_id = $1 AND field_name = $2',
        dataset_id,
        field,
    )


async def refresh_asked(r: Regions, dataset_id: int) -> bool:
    row = await r.database.fetchrow(
        'SELECT stats_need_refresh, stats_full_refreshed_at FROM datasets WHERE id = $1',
        dataset_id,
    )
    return bool(row['stats_need_refresh']) and row['stats_full_refreshed_at'] is None


async def runs_again_changing_nothing(r: Regions, upgrade_: Upgrade, *dataset_ids: int) -> None:
    before = [await stored(r, dataset_id) for dataset_id in dataset_ids]
    await asyncio.to_thread(upgrade_.rerun)
    assert [await stored(r, dataset_id) for dataset_id in dataset_ids] == before, 'the second run changed something'


def as_number(text: str) -> str:
    """How a value planted as JSON text is stored once it fits a number field: a number as it is, a text that rule 1.2
    converts as the same number sent as JSON is stored (`"4.50"` as `4.5`)."""
    value = json.loads(text)
    return json.dumps(json.loads(value) if isinstance(value, str) else value)


def rows_of(**values: Any) -> dict[str, str]:
    """{filepath: metadata JSON text} from {sample name: metadata as JSON text}."""
    return {f'{name}.jpg': text for name, text in values.items()}


# --- 2.1 a, the first case: every value fits or converts ---


def test_2_1_case_1_texts_that_all_convert_among_numbers_are_converted_and_the_type_stays(upgrade):
    """The number field `n` holds numbers and texts rule 1.2 converts ("4", "4.0", "4.50", "-3.5"); the yes/no field
    `ok` holds true and the texts "true" and "false". Each type stays, each text is stored as rule 1.2's form says (as
    the same number or yes/no sent as JSON is stored), a full refresh is asked, the upgrade names the fields, and a
    second run changes nothing."""
    planted: dict[str, Any] = {}
    numbers = {'s1': '1', 's2': '"4"', 's3': '"4.0"', 's4': '"4.50"', 's5': '"-3.5"'}
    flags = {'s1': 'true', 's2': '"true"', 's3': '"false"'}

    async def plant(p: Planting) -> None:
        rows = {
            f'{name}.jpg': json.dumps(
                {'n': json.loads(text), **({'ok': json.loads(flags[name])} if name in flags else {})},
            )
            for name, text in numbers.items()
        }
        planted['ids'] = await p.dataset('repair-one', {'n': 'number', 'ok': 'boolean'}, rows)

    async def check(r: Regions, upgrade_: Upgrade) -> None:
        dataset_id, _ = planted['ids']
        assert (await field_type(r, dataset_id, 'n'), await field_type(r, dataset_id, 'ok')) == ('number', 'boolean')
        # Each text as the same number sent as JSON is stored (rule 1.2): "4.50" as 4.5, "4.0" as 4.0.
        expected = {f'{name}.jpg': as_number(text) for name, text in numbers.items()}
        assert await texts(r, dataset_id, 'n') == expected
        flags_after = await texts(r, dataset_id, 'ok')
        assert {name: flags_after[f'{name}.jpg'] for name in flags} == {'s1': 'true', 's2': 'true', 's3': 'false'}
        _, ids = planted['ids']
        assert (await read_metadata(r, dataset_id, ids['s4.jpg']))['n'] == 4.5
        assert await refresh_asked(r, dataset_id)
        upgrade_.names((dataset_id, 'repair-one'), 'n', 'number')
        await runs_again_changing_nothing(r, upgrade_, dataset_id)

    upgrade(plant, check)


# --- 2.1 a, the second case: one type takes every value as stored ---


def test_2_1_case_2_texts_that_do_not_convert_among_numbers_make_a_text_field_with_every_value_as_stored(upgrade):
    """The number field `n` holds numbers, three texts that do not convert and a "4": it becomes a text field, every
    value as it was stored (the "4" NOT converted); its display type, overlay and statistics are forgotten as a type
    change by hand forgets them, a full refresh is asked, the upgrade names it, and a second run changes nothing."""
    planted: dict[str, Any] = {}
    values = {'s1': '1', 's2': '2.50', 's3': '"CC BY 2.0"', 's4': '"n/a"', 's5': '"07"', 's6': '"4"'}

    async def plant(p: Planting) -> None:
        rows = {f'{name}.jpg': f'{{"n": {text}}}' for name, text in values.items()}
        dataset_id, ids = await p.dataset('repair-two', {'n': 'number'}, rows)
        await p.execute(
            "UPDATE dataset_fields SET display_type = 'enum', overlay_config = '{\"colormap\": \"viridis\"}' "
            "WHERE dataset_id = $1 AND field_name = 'n'",
            dataset_id,
        )
        await p.execute(
            "INSERT INTO dataset_field_stats (dataset_id, field_name, field_type, sample_count, min_value, max_value) "
            "VALUES ($1, 'n', 'number', 6, 1, 2.5)",
            dataset_id,
        )
        planted['ids'] = (dataset_id, ids)

    async def check(r: Regions, upgrade_: Upgrade) -> None:
        dataset_id, _ = planted['ids']
        assert await field_type(r, dataset_id, 'n') == 'string'
        assert await texts(r, dataset_id, 'n') == {f'{name}.jpg': text for name, text in values.items()}
        found = await record(r, dataset_id, 'n')
        assert found is not None and (found['display_type'], found['overlay']) == (None, None), found
        assert not await r.database.fetchval(
            "SELECT EXISTS (SELECT 1 FROM dataset_field_stats WHERE dataset_id = $1 AND field_name = 'n')",
            dataset_id,
        )
        assert await refresh_asked(r, dataset_id)
        upgrade_.names((dataset_id, 'repair-two'), 'n', 'string')
        await runs_again_changing_nothing(r, upgrade_, dataset_id)

    upgrade(plant, check)


SECOND_CASE = {
    'a-list-field-holding-only-text': ('list', ['"a cat"', '"a dog"'], 'string'),
    'an-empty-text-among-dates': ('datetime', ['"2024-05-01T10:00:00Z"', '""', '"2025-01-02T03:04:05Z"'], 'string'),
    'a-text-field-holding-only-lists': ('string', ['["a"]', '["b", "c"]'], 'list'),
    'a-text-field-holding-only-objects': ('string', ['{"a": 1}', '{"b": [2]}'], 'object'),
    'a-number-field-holding-only-texts': ('number', ['"x"', '"y"'], 'string'),
}


@pytest.mark.parametrize('case', list(SECOND_CASE))
def test_2_1_case_2_a_field_whose_values_one_other_type_takes_takes_that_type_with_no_value_touched(upgrade, case):
    """A list field holding only text becomes text (the live site's `captions`); `""` among dates makes a text field;
    a text field holding only lists becomes a list field (only objects, an object field); every value as stored."""
    planted: dict[str, Any] = {}
    before, values, after = SECOND_CASE[case]

    async def plant(p: Planting) -> None:
        rows = {f's{k}.jpg': f'{{"f": {text}}}' for k, text in enumerate(values)}
        planted['ids'] = await p.dataset('repair-sort', {'f': before}, rows)

    async def check(r: Regions, upgrade_: Upgrade) -> None:
        dataset_id, _ = planted['ids']
        assert await field_type(r, dataset_id, 'f') == after
        assert await texts(r, dataset_id, 'f') == {f's{k}.jpg': text for k, text in enumerate(values)}
        upgrade_.names((dataset_id, 'repair-sort'), 'f', after)

    upgrade(plant, check)


def test_2_1_case_2_a_promoted_number_field_with_a_stray_text_becomes_text_and_its_index_is_gone(upgrade):
    """The indexed number field `score` holds a text its index admits ("07", read as 7) that rule 1.2 does not
    convert: the field becomes a text field, the index is removed first, the schema no longer says it is indexed, and
    a second run changes nothing."""
    planted: dict[str, Any] = {}

    async def plant(p: Planting) -> None:
        rows = rows_of(s1='{"score": 1}', s2='{"score": 2}', s3='{"score": "07"}')
        dataset_id, ids = await p.dataset('repair-indexed', {'score': 'number'}, rows)
        await p.execute(
            f'CREATE INDEX "idx_samples_meta_{dataset_id}_score" ON samples '
            f"(( (metadata->>'score')::float )) WHERE dataset_id = {dataset_id}",
        )
        await p.execute(
            "UPDATE dataset_fields SET is_promoted = TRUE WHERE dataset_id = $1 AND field_name = 'score'",
            dataset_id,
        )
        planted['ids'] = (dataset_id, ids)

    async def check(r: Regions, upgrade_: Upgrade) -> None:
        dataset_id, _ = planted['ids']
        assert await field_type(r, dataset_id, 'score') == 'string'
        assert await texts(r, dataset_id, 'score') == {'s1.jpg': '1', 's2.jpg': '2', 's3.jpg': '"07"'}
        assert (await stored(r, dataset_id))['indexes'] == [], 'the index is still there'
        schema = (await r.call(ADMIN, 'GET', f'/api/datasets/{dataset_id}/schema')).json()
        assert [entry.get('is_promoted') for entry in schema if entry['name'] == 'score'] == [False], schema
        upgrade_.names((dataset_id, 'repair-indexed'), 'score', 'string')
        await runs_again_changing_nothing(r, upgrade_, dataset_id)

    upgrade(plant, check)


# --- 2.1 a, the third case: no type takes them all ---


def test_2_1_case_3_a_list_among_texts_and_a_text_among_lists_are_left_and_named(upgrade):
    """The text field `note` holds one list among texts, the list field `labels` one text among lists: no type takes
    either's values, so each is left exactly as it was, its record and every value, and the upgrade names it with the
    kinds it holds. A second run changes nothing."""
    planted: dict[str, Any] = {}
    notes = {'s1': '"a"', 's2': '"b"', 's3': '["x"]'}
    labels = {'s1': '["a"]', 's2': '["b", "c"]', 's3': '"x"'}

    async def plant(p: Planting) -> None:
        rows = {f'{name}.jpg': f'{{"note": {notes[name]}, "labels": {labels[name]}}}' for name in notes}
        planted['ids'] = await p.dataset('repair-left', {'note': 'string', 'labels': 'list'}, rows)

    async def check(r: Regions, upgrade_: Upgrade) -> None:
        dataset_id, _ = planted['ids']
        assert (await field_type(r, dataset_id, 'note'), await field_type(r, dataset_id, 'labels')) == (
            'string',
            'list',
        )
        assert await texts(r, dataset_id, 'note') == {f'{name}.jpg': text for name, text in notes.items()}
        assert await texts(r, dataset_id, 'labels') == {f'{name}.jpg': text for name, text in labels.items()}
        for field in ('note', 'labels'):
            upgrade_.names((dataset_id, 'repair-left'), field, 'list', 'string')
        await runs_again_changing_nothing(r, upgrade_, dataset_id)

    upgrade(plant, check)


# --- What the repair leaves alone ---


def test_2_1_a_field_whose_values_all_fit_is_not_touched(upgrade):
    """A number field holding numbers as they were written (`4.50`, `1e2`), a text field holding text, numbers and
    true, and a list field holding lists: no value's text changes, no record changes, and the dataset's statistics
    are not asked to refresh. The upgrade ran 0046."""
    planted: dict[str, Any] = {}

    async def plant(p: Planting) -> None:
        rows = rows_of(
            s1='{"n": 4.50, "t": "a", "l": ["x"]}',
            s2='{"n": 1e2, "t": 4, "l": []}',
            s3='{"n": -3, "t": true, "l": ["y", 1]}',
        )
        planted['ids'] = await p.dataset('repair-none', {'n': 'number', 't': 'string', 'l': 'list'}, rows)

    async def check(r: Regions, upgrade_: Upgrade) -> None:
        dataset_id, _ = planted['ids']
        expected_n = {
            filepath: await r.database.fetchval('SELECT $1::text::jsonb::text', text)
            for filepath, text in {'s1.jpg': '4.50', 's2.jpg': '1e2', 's3.jpg': '-3'}.items()
        }
        assert await texts(r, dataset_id, 'n') == expected_n
        assert await texts(r, dataset_id, 't') == {'s1.jpg': '"a"', 's2.jpg': '4', 's3.jpg': 'true'}
        assert await texts(r, dataset_id, 'l') == {'s1.jpg': '["x"]', 's2.jpg': '[]', 's3.jpg': '["y", 1]'}
        assert [await field_type(r, dataset_id, name) for name in ('n', 't', 'l')] == ['number', 'string', 'list']
        assert not await refresh_asked(r, dataset_id)
        upgrade_.said()

    upgrade(plant, check)


def test_2_1_a_reserved_key_in_a_samples_metadata_is_left_alone(upgrade):
    """A sample's metadata holds `created_at` and `id` (the only copy of an original date, from before such keys were
    refused): no field, never touched, while the dataset's number field is repaired beside them."""
    planted: dict[str, Any] = {}

    async def plant(p: Planting) -> None:
        rows = rows_of(s1='{"n": 1, "created_at": "an old value", "id": "4"}', s2='{"n": "4"}')
        planted['ids'] = await p.dataset('repair-reserved', {'n': 'number'}, rows)

    async def check(r: Regions, upgrade_: Upgrade) -> None:
        dataset_id, _ = planted['ids']
        assert await texts(r, dataset_id, 'n') == {'s1.jpg': '1', 's2.jpg': '4'}
        assert (await texts(r, dataset_id, 'created_at'))['s1.jpg'] == '"an old value"'
        assert (await texts(r, dataset_id, 'id'))['s1.jpg'] == '"4"'
        upgrade_.said()

    upgrade(plant, check)


UNKNOWN = {
    'numbers': (['1', '2'], 'number'),
    'numbers-and-text': (['1', '"x"'], 'string'),
    'lists': (['["a"]', '[]'], 'list'),
}


@pytest.mark.parametrize('case', list(UNKNOWN))
def test_2_1_a_record_that_says_unknown_over_stored_values_is_typed_by_the_second_case(upgrade, case):
    """Review 7: a type set to `unknown` by hand over stored values is a field with no type; the repair gives it the
    type its values call for (the second case), with no value touched."""
    planted: dict[str, Any] = {}
    values, after = UNKNOWN[case]

    async def plant(p: Planting) -> None:
        rows = {f's{k}.jpg': f'{{"f": {text}}}' for k, text in enumerate(values)}
        planted['ids'] = await p.dataset('repair-unknown', {'f': 'unknown'}, rows)

    async def check(r: Regions, upgrade_: Upgrade) -> None:
        dataset_id, _ = planted['ids']
        assert await field_type(r, dataset_id, 'f') == after
        assert await texts(r, dataset_id, 'f') == {f's{k}.jpg': text for k, text in enumerate(values)}
        upgrade_.names((dataset_id, 'repair-unknown'), 'f', after)

    upgrade(plant, check)


def test_2_1_a_record_that_says_unknown_over_a_list_and_text_is_left_and_its_next_write_types_it(upgrade):
    """Review 9, E3: an `unknown` record over a list beside text is left by the third case: the record still says
    `unknown`, every value as it was, and the next write alone types the field (here a number)."""
    planted: dict[str, Any] = {}

    async def plant(p: Planting) -> None:
        planted['ids'] = await p.dataset(
            'repair-unknown',
            {'f': 'unknown'},
            rows_of(s1='{"f": ["x"]}', s2='{"f": "a"}'),
        )

    async def check(r: Regions, upgrade_: Upgrade) -> None:
        dataset_id, _ = planted['ids']
        assert await field_type(r, dataset_id, 'f') == 'unknown'
        assert await texts(r, dataset_id, 'f') == {'s1.jpg': '["x"]', 's2.jpg': '"a"'}
        upgrade_.names((dataset_id, 'repair-unknown'), 'f', 'list', 'string')
        response = await add(r, dataset_id, {'s3.jpg': {'f': 5}})
        assert response.status_code == 200, response.text
        assert await field_type(r, dataset_id, 'f') == 'number'

    upgrade(plant, check)


# --- The two gaps of 2.1's last paragraph, each pinned to the write's answer ---


@pytest.mark.parametrize(
    'text',
    ['0001-01-01T05:00:00+10:00', '9999-12-31T20:00:00-10:00'],
    ids=['year-1', 'year-9999'],
)
def test_2_1_a_date_the_write_reads_as_no_instant_makes_a_datetime_field_text(upgrade, text):
    """A date within 16 hours of year 1 or 9999 with an offset that crosses it: the database's instant function
    answers for it, the write's (`parse_instant`) does not, and the repair follows the write. Among dates it is a text
    that is no date, so the field becomes a text field, every value as stored."""
    planted: dict[str, Any] = {}

    async def plant(p: Planting) -> None:
        rows = rows_of(s1='{"when": "2024-05-01T10:00:00Z"}', s2=json.dumps({'when': text}))
        planted['ids'] = await p.dataset('repair-gap', {'when': 'datetime'}, rows)

    async def check(r: Regions, upgrade_: Upgrade) -> None:
        dataset_id, _ = planted['ids']
        assert await field_type(r, dataset_id, 'when') == 'string'
        assert await texts(r, dataset_id, 'when') == {'s1.jpg': '"2024-05-01T10:00:00Z"', 's2.jpg': json.dumps(text)}
        upgrade_.names((dataset_id, 'repair-gap'), 'when', 'string')

    upgrade(plant, check)


def test_2_1_a_number_past_what_a_float_holds_is_never_rewritten(upgrade):
    """`1e400` is a number to the database and a write refuses it: it does not fit the number field, and nothing
    converts it. Its stored text stays, as every other value's, and the upgrade names the field. (Which case it falls
    under, a text field or a field left, the contract does not settle: not asserted.)"""
    planted: dict[str, Any] = {}

    async def plant(p: Planting) -> None:
        rows = rows_of(s1='{"n": 1}', s2='{"n": 1e400}')
        planted['ids'] = await p.dataset('repair-huge', {'n': 'number'}, rows)

    async def check(r: Regions, upgrade_: Upgrade) -> None:
        dataset_id, _ = planted['ids']
        huge = await r.database.fetchval("SELECT '1e400'::jsonb::text")
        assert await texts(r, dataset_id, 'n') == {'s1.jpg': '1', 's2.jpg': huge}
        upgrade_.names((dataset_id, 'repair-huge'), 'n')

    upgrade(plant, check)


# --- Mirrors ---


def test_2_1_a_mirrors_dataset_is_not_repaired_on_the_mirror_but_its_own_field_is(upgrade):
    """A mirror's values and types are its primary's: its number field `n` keeps its text "4". Its own field
    `@local.score` is this server's, and is repaired: its "4" becomes the number 4."""
    planted: dict[str, Any] = {}

    async def plant(p: Planting) -> None:
        dataset_id, ids = await p.dataset(
            'repair-mirror',
            {'n': 'number', '@local.score': 'number'},
            rows_of(s1='{"n": 1}', s2='{"n": "4"}'),
        )
        await p.execute("UPDATE samples SET local_metadata = '{\"score\": 1}' WHERE id = $1", ids['s1.jpg'])
        await p.execute("UPDATE samples SET local_metadata = '{\"score\": \"4\"}' WHERE id = $1", ids['s2.jpg'])
        await p.execute(
            'INSERT INTO mirrors (dataset_id, origin_dataset_id, feed_cursor) VALUES ($1, 7, 0)',
            dataset_id,
        )
        await p.execute(
            "UPDATE dataset_fields SET owner = 'primary' WHERE dataset_id = $1 AND origin = 'metadata'",
            dataset_id,
        )
        planted['ids'] = (dataset_id, ids)

    async def check(r: Regions, upgrade_: Upgrade) -> None:
        dataset_id, ids = planted['ids']
        assert await field_type(r, dataset_id, 'n') == 'number'
        assert await texts(r, dataset_id, 'n') == {'s1.jpg': '1', 's2.jpg': '"4"'}, 'the mirror was repaired'
        score = await r.database.fetchval(
            "SELECT (local_metadata -> 'score')::text FROM samples WHERE id = $1",
            ids['s2.jpg'],
        )
        assert score == '4', score
        assert await field_type(r, dataset_id, '@local.score') == 'number'
        upgrade_.said()

    upgrade(plant, check)


# --- A backup of the release before ---


def test_2_1_a_backup_of_the_release_before_restored_onto_this_release_is_repaired(upgrade):
    """The database of the release before is dumped (pg_dump), restored into a new database (as a backup is) and
    upgraded: its ledger lacks 0046, so it is repaired like any other."""
    planted: dict[str, Any] = {}

    async def plant(p: Planting) -> None:
        planted['ids'] = await p.dataset(
            'repair-backup',
            {'n': 'number', 'code': 'number'},
            rows_of(s1='{"n": 1, "code": 1}', s2='{"n": "4", "code": "x"}'),
        )

    async def check(r: Regions, upgrade_: Upgrade) -> None:
        dataset_id = await r.database.fetchval("SELECT id FROM datasets WHERE name = 'repair-backup'")
        assert await texts(r, dataset_id, 'n') == {'s1.jpg': '1', 's2.jpg': '4'}
        assert await field_type(r, dataset_id, 'code') == 'string'
        assert await texts(r, dataset_id, 'code') == {'s1.jpg': '1', 's2.jpg': '"x"'}
        upgrade_.names((dataset_id, 'repair-backup'), 'code', 'string')

    upgrade(plant, check, from_backup=True)


# --- 2.2: a bulk job asked for before this release; a mirror of a repaired primary ---


def test_2_2_a_bulk_job_asked_for_before_this_release_stores_no_value_that_does_not_fit(upgrade):
    """A set job asked for on the database of the release before and unfinished at the upgrade, its staged value
    "cheap" for the number field `n` (put in by SQL: such a request was not judged). After the upgrade the job runs to
    its end, succeeded or failed, and no value of `n` is text."""
    planted: dict[str, Any] = {}

    async def plant(p: Planting) -> None:
        planted['ids'] = await p.dataset('repair-job', {'n': 'number'}, rows_of(s1='{"n": 1}', s2='{"n": 2}'))

    async def before(r: Regions) -> None:
        dataset_id, ids = planted['ids']
        body = {'sample_ids': [ids['s1.jpg'], ids['s2.jpg']], 'metadata': {'n': 5}, 'background': True}
        response = await r.call(ADMIN, 'POST', f'/api/datasets/{dataset_id}/samples/bulk-set', json=body)
        assert response.status_code == 202, response.text
        planted['job'] = response.json()['job_id']
        await r.database.execute(
            """UPDATE jobs SET args = jsonb_set(args, '{metadata}', '{"n": "cheap"}'::jsonb) WHERE id = $1""",
            UUID(planted['job']),
        )

    async def check(r: Regions, upgrade_: Upgrade) -> None:
        dataset_id, _ = planted['ids']
        state = await run_out(r, one_unit_a_run(r), planted['job'])
        assert state in ('succeeded', 'failed'), state
        kinds = await r.database.fetch(
            "SELECT DISTINCT jsonb_typeof(metadata -> 'n') AS kind FROM samples WHERE dataset_id = $1",
            dataset_id,
        )
        assert {row['kind'] for row in kinds} == {'number'}, [row['kind'] for row in kinds]

    upgrade(plant, check, before=before)


def test_2_2_a_mirror_of_a_repaired_primary_ends_with_its_converted_values_and_new_types(upgrade):
    """The primary's `n` (texts that convert among numbers) and `code` (a text among numbers) are repaired at the
    upgrade; a mirror then made of it on this server (as test_kinds_for_speed_spec makes one) holds the converted
    numbers and the new types."""
    planted: dict[str, Any] = {}

    async def plant(p: Planting) -> None:
        planted['ids'] = await p.dataset(
            'repair-primary',
            {'n': 'number', 'code': 'number'},
            rows_of(s1='{"n": 1, "code": 1}', s2='{"n": "4.50", "code": "x"}'),
        )

    async def check(r: Regions, upgrade_: Upgrade) -> None:
        dataset_id, _ = planted['ids']
        link = await follow(r, dataset_id)
        await sync(r.database, link)
        mirror_id = await the_mirror(r, dataset_id)
        assert await texts(r, mirror_id, 'n') == {'s1.jpg': '1', 's2.jpg': '4.5'}
        assert (await field_type(r, mirror_id, 'n'), await field_type(r, mirror_id, 'code')) == ('number', 'string')
        assert await texts(r, mirror_id, 'code') == {'s1.jpg': '1', 's2.jpg': '"x"'}

    upgrade(plant, check)
