"""The guard for the next writer of the kept rows (piece g60, part g60b): the list of the product's own statements, and
the check itself on a made-up source tree (kept_row_statements_spec_helpers says what it looks for and how it names a
statement)."""

from dataclasses import replace
from pathlib import Path

import pytest

from backend.tests.kept_row_statements_spec_helpers import KINDS, LookedAt, check, statements

ROOT = Path(__file__).resolve().parents[2]
TREE = {
    'backend/writer.py': '''"""UPDATE dataset_field_stats, says a docstring, and writes nothing."""

FORGET = 'DELETE FROM dataset_field_stats WHERE dataset_id = $1'


async def add(connection, dataset_id):
    # INSERT INTO dataset_field_stats, says a comment
    await connection.fetch('SELECT 1 FROM dataset_field_stats WHERE dataset_id = $1 FOR UPDATE', dataset_id)
    await connection.execute(
        """
        INSERT INTO dataset_field_stats (dataset_id, field_name) VALUES ($1, 'tags')
        ON CONFLICT (dataset_id, field_name) DO UPDATE SET values_complete = FALSE
        """,
        dataset_id,
    )


class Lists:
    async def mark(self, connection):
        await connection.execute(
            'UPDATE '
            'dataset_field_stats SET values_complete = FALSE',
        )
        await connection.execute('UPDATE dataset_fields SET field_type = NULL')
''',
    'backend/sweeper.py': '''TABLES = (('dataset_tags', 'tag'), ('dataset_field_stats', 'field_name'))


async def sweep(connection, table, key):
    await connection.execute(f'DELETE FROM {table} WHERE {key} = $1')
''',
    'backend/other.py': '''async def clear(connection, table):
    await connection.execute(f'DELETE FROM {table}')
''',
    'backend/db/schema.sql': '''-- DELETE FROM dataset_field_stats, says a comment
CREATE OR REPLACE FUNCTION forget_field(name TEXT) RETURNS VOID AS $$
BEGIN
    DELETE FROM dataset_field_stats WHERE field_name = name;
END;
$$ LANGUAGE plpgsql;
''',
    'backend/tests/test_writer.py': "PLANT = 'INSERT INTO dataset_field_stats VALUES (1)'\n",
    'scripts/mend.py': '''async def mend(connection):
    await connection.execute('UPDATE dataset_field_stats SET id = 1')
''',
}
TREE['backend/db/functions.sql'] = '\n\n' + TREE['backend/db/schema.sql']
LIST = [
    LookedAt('backend/writer.py::FORGET', 'DELETE', 'a delete of the dataset', field_stays=False),
    LookedAt('backend/writer.py::add', 'INSERT', 'an upload', leaves='values_complete false, marked as not counted'),
    LookedAt('backend/writer.py::Lists.mark', 'UPDATE', 'an edit'),
    LookedAt('backend/sweeper.py::sweep', 'DELETE', 'the sweep of a deleted dataset', field_stays=False),
    LookedAt('sql::forget_field', 'DELETE', 'a repair', field_stays=True, why='the next row is a first row'),
    LookedAt('scripts/mend.py::mend', 'UPDATE', 'a script run by hand'),
]
# Every statement of the product that writes the table, as somebody looked at it: a new one is looked at, then listed.
# The mark is the sign of a row that a writer made and nobody has counted behind the gate; while the gate is held alone
# no writer is open. (The rows of a deleted dataset go by the foreign key too, which is no statement.)
LOOKED_AT = [
    # INSERT
    LookedAt(
        'backend/field_registry.py::make_first_rows',
        'INSERT',
        'the creation of a dataset through its route: tags, media_type, the overlay records',
        leaves='complete, not marked: an empty list is right, no writer can be open before the dataset is committed',
    ),
    LookedAt(
        'backend/field_registry.py::invalidate_values',
        'INSERT',
        'edits, bulk sets and units, deletes, quality, image metrics, an update-mode upload',
        leaves='not complete, marked',
    ),
    LookedAt(
        'backend/field_registry.py::merge_annotation_values',
        'INSERT',
        "an upload's label lists",
        leaves='complete, not marked, only where this write brought the parent field; over a row: at most what it was',
    ),
    LookedAt(
        'backend/routers/datasets.py::add_samples',
        'INSERT',
        "an upload's metadata fields",
        leaves='complete, not marked, only for a field this write created; over a row: at most what it was',
    ),
    LookedAt(
        'backend/field_registry.py::cached_distinct_values',
        'INSERT',
        "an opened page's placeholder",
        leaves='not complete, not marked: made with the gate held alone',
    ),
    LookedAt(
        'backend/label_fields.py::_keep_record',
        'INSERT',
        'an opened page: an overlay record',
        leaves='not complete (a record is believed by its list), not marked: made with the gate held alone',
    ),
    LookedAt(
        'backend/routers/datasets.py::clone_field',
        'INSERT',
        'a clone onto a name with no values, the gate held alone',
        leaves="the source's of both",
    ),
    LookedAt(
        'backend/statistics.py::_publish_field',
        'INSERT',
        'a statistics run; an overlay record only with the gate',
        leaves='with the gate as counted, not marked; without it a missing or marked row: not complete, marked',
    ),
    # UPDATE
    LookedAt(
        'backend/follower_sync.py::join_kept_lists',
        'UPDATE',
        "a mirror's sync: joins the values its blocks bring",
    ),
    LookedAt(
        'backend/field_registry.py::empty_value_rows',
        'UPDATE',
        'empties a list: update-mode uploads, edits of tags, bulk untag, the label lists of what is carried onto',
    ),
    LookedAt('backend/field_registry.py::invalidate_values', 'UPDATE', 'as its INSERT'),
    LookedAt(
        'backend/field_registry.py::cached_distinct_values',
        'UPDATE',
        "an opened page's count, behind the gate or over a row that is not marked",
    ),
    LookedAt('backend/label_fields.py::append_discovery', 'UPDATE', 'uploads, edits, bulk sets: the overlay records'),
    LookedAt('backend/label_fields.py::copy_discovery', 'UPDATE', 'a rename or clone: the overlay records'),
    LookedAt('backend/sample_ingest.py::insert_samples', 'UPDATE', 'an upload: joins tags, media_type and list fields'),
    LookedAt('backend/field_types.py::change_record', 'UPDATE', 'a type change: empties list, range and date'),
    LookedAt('backend/routers/datasets.py::tag_samples', 'UPDATE', 'a bulk tag in the request: joins its tags'),
    LookedAt('backend/routers/datasets.py::rename_field', 'UPDATE', "a rename: the row's field name"),
    LookedAt(
        'backend/routers/versions.py::_invalidate_restored_statistics',
        'UPDATE',
        'a revert: empties, media_type too',
    ),
    LookedAt('scripts/revert_enum_fields.py::revert_enums', 'UPDATE', 'a script run by hand'),
    # DELETE
    LookedAt(
        'backend/routers/datasets.py::_invalidate_field_derivations',
        'DELETE',
        "a clear, and a rename's source: their label lists",
        field_stays=False,
    ),
    LookedAt(
        'backend/routers/datasets.py::rename_field',
        'DELETE',
        "a rename's target",
        field_stays=True,
        why="the gate is held alone; it takes the source's row next, or its next row is a first one",
    ),
    LookedAt(
        'backend/routers/datasets.py::rename_field',
        'DELETE',
        "a rename's source, where the target held values",
        field_stays=False,
        nth=2,
    ),
    LookedAt(
        'backend/routers/datasets.py::clone_field',
        'DELETE',
        "a clone's target",
        field_stays=True,
        why="the gate is held alone; it gets a copy of the source's row, or its next row is a first one",
    ),
    LookedAt('backend/routers/datasets.py::clear_field', 'DELETE', 'a clear', field_stays=False),
    LookedAt(
        'backend/list_fields.py::register',
        'DELETE',
        'a list field is made',
        field_stays=True,
        why="the gate is held alone; the row was another field's, the next one is a first one",
    ),
    LookedAt(
        'backend/routers/quality.py::duplicates_finalize',
        'DELETE',
        'quality scores, over a field of another type',
        field_stays=True,
        why='the gate is held alone; it comes back as a number, with a marked row, in the same transaction',
    ),
    LookedAt('backend/local_writes.py::unregister', 'DELETE', "a mirror's own field is removed", field_stays=False),
    LookedAt(
        'backend/field_registry.py::prune_fields',
        'DELETE',
        'deletes and edits: a field nobody holds',
        field_stays=False,
    ),
    LookedAt(
        'backend/bulk_jobs.py::handler.measure.prune',
        'DELETE',
        'the end of a rename or clear job',
        field_stays=False,
    ),
    LookedAt(
        'backend/routers/versions.py::_invalidate_restored_statistics',
        'DELETE',
        'a revert: rows whose field is gone, media_type not among them',
        field_stays=False,
    ),
    LookedAt(
        'backend/statistics.py::_publish_field',
        'DELETE',
        'a run: a field no longer defined; no label list whose overlay record is still to be made',
        field_stays=False,
    ),
    LookedAt('backend/dataset_deletion.py::_delete_step.publish', 'DELETE', 'a dataset is deleted', field_stays=False),
    LookedAt(
        'sql::repair_stored_values',
        'DELETE',
        'a revert, or an upgrade: a field takes another type',
        field_stays=True,
        why='the gate is held alone, or the app is stopped; its next row is a first one',
    ),
]


def plant(root: Path, tree: dict[str, str]) -> Path:
    for name, source in tree.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    return root


def test_g60b_a_list_that_names_every_statement_and_no_other_passes(tmp_path):
    """Neither a comment, a docstring, a test, a lock (FOR UPDATE), an upsert's DO UPDATE, another table nor a table
    named at run time in a file that does not know this one is taken for a statement."""
    assert check(plant(tmp_path, TREE), LIST) == []


@pytest.mark.parametrize(
    'entry, places',
    [
        (LIST[1], ['backend/writer.py:11']),
        (LIST[2], ['backend/writer.py:21']),
        (LIST[0], ['backend/writer.py:3']),
        (LIST[3], ['backend/sweeper.py:5']),
        (LIST[4], ['backend/db/schema.sql:4', 'backend/db/functions.sql:6']),
    ],
    ids=['INSERT', 'UPDATE', 'DELETE', "the table's name put in at run time", 'a SQL function, in two files'],
)
def test_g60b_a_statement_that_is_not_on_the_list_fails_with_its_file_and_line(tmp_path, entry, places):
    problems = check(plant(tmp_path, TREE), [one for one in LIST if one is not entry])
    assert len(problems) == 1 and entry.kind in problems[0] and entry.where in problems[0], problems
    assert all(place in problems[0] for place in places) and 'not on the looked-at list' in problems[0], problems


@pytest.mark.parametrize('kind', KINDS)
def test_g60b_a_listed_statement_that_is_gone_fails(tmp_path, kind):
    gone = LookedAt('backend/writer.py::was_here', kind, 'an old writer', leaves='nothing', field_stays=False)
    problems = check(plant(tmp_path, TREE), [*LIST, gone])
    assert len(problems) == 1 and kind in problems[0] and 'backend/writer.py::was_here' in problems[0], problems
    assert 'gone' in problems[0], problems


def test_g60b_a_line_that_moves_does_not_break_the_list(tmp_path):
    header = '"""Longer than before."""\n\nimport os\n\n\ndef added():\n    return os.name\n\n\n'
    moved = {name: (header if name.endswith('.py') else '\n' * 9) + source for name, source in TREE.items()}
    assert check(plant(tmp_path, moved), LIST) == []


def test_g60b_a_second_statement_of_a_kind_in_the_same_place_fails(tmp_path):
    """And both are named by their order once the list has them."""
    twice = TREE['backend/sweeper.py'] + "    await connection.execute('DELETE FROM dataset_field_stats')\n"
    root = plant(tmp_path, {**TREE, 'backend/sweeper.py': twice})
    problems = check(root, LIST)
    assert len(problems) == 1 and 'backend/sweeper.py:6' in problems[0] and '#2' in problems[0], problems
    assert check(root, [*LIST, replace(LIST[3], nth=2)]) == []


@pytest.mark.parametrize(
    'source',
    [
        "NAME = 'dataset_field_stats'\n\n\ndef write(run):\n    run(f'UPDATE {NAME} SET id = 1')\n",
        "def write(run, table='dataset_field_stats'):\n    run('UPDATE {} SET id = 1'.format(table))\n",
        "def write(run, table='dataset_field_stats'):\n    run('UPDATE %s SET id = 1' % table)\n",
        "def write(run, table='dataset_field_stats'):\n    run('UPDATE ' + table + ' SET id = 1')\n",
        "def write(run, schema):\n    run(f'UPDATE {schema}.dataset_field_stats SET id = 1')\n",
        "def write(run, what):\n    run(f'UPDATE dataset_{what}_stats SET id = 1')\n",
        "from .sweeper import TABLES\n\n\ndef write(run):\n    run(f'UPDATE {TABLES[1][0]} SET id = 1')\n",
        "from . import sweeper\n\n\ndef write(run):\n    run(f'UPDATE {sweeper.TABLES[1][0]} SET id = 1')\n",
        'def write(run):\n    run(\'update only "dataset_field_stats" set id = 1\')\n',
    ],
    ids=['a constant', 'format', 'percent', 'plus', 'the schema', 'a part', 'imported', 'by its module', 'quoted'],
)
def test_g60b_a_statement_whose_table_is_named_in_another_way_is_found(tmp_path, source):
    root = plant(tmp_path, {**TREE, 'python/fridge/new.py': source})
    problems = check(root, LIST)
    line = len(source.splitlines())
    found = f'python/fridge/new.py:{line}: UPDATE in python/fridge/new.py::write '
    assert len(problems) == 1 and problems[0].startswith(found), problems


def test_g60b_an_entry_says_what_was_looked_at(tmp_path):
    """What an INSERT leaves, whether the field of a DELETE stays, and if it stays why a delete is right."""
    root = plant(tmp_path, TREE)
    short = [
        replace(LIST[1], leaves=''),
        replace(LIST[0], field_stays=None),
        replace(LIST[4], why=''),
    ]
    problems = check(root, [*(one for one in LIST if one not in (LIST[0], LIST[1], LIST[4])), *short])
    assert len(problems) == 3, problems
    assert 'what it leaves in values_complete' in problems[0]
    assert 'whether the field stays' in problems[1]
    assert 'why a delete is right' in problems[2]


def test_g60b_every_statement_that_writes_a_kept_row_has_been_looked_at():
    """A statement that fails here is new, or stands elsewhere now. Before it is listed: what does an INSERT leave, does
    the field of a DELETE stay, and can the list then say it is complete while a writer it has not met is open?"""
    problems = check(ROOT, LOOKED_AT)
    assert not problems, '\n' + '\n'.join(problems)


def test_g60b_the_check_reads_the_product():
    """The product's own source: each kind is found, and the sweep of a deleted dataset, whose table is named at run
    time."""
    found = statements(ROOT)
    for one in found:
        print(f"{one} | {', '.join(one.places)}")
    assert {one.kind for one in found} == set(KINDS)
    assert any(one.where.startswith('backend/dataset_deletion.py::') and one.kind == 'DELETE' for one in found)
