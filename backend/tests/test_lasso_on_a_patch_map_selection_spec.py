"""What a lasso on the embeddings map selects stays what it was when the way the database is asked changes.

Written from the piece's contract (a lasso on a patch map is answered from its points) and from what the release before
it does, not from its code. On a patch map (`clip_patch_4x4`) an image has a point for each of its tiles, stored under
the tile's own field (`clip_patch_4x4_r0c0` and so on); on a whole-image map (`clip`) it has one at the most. The rules
here, by their numbers there:

5. (c) The condition a filter compiles to is the release before's, to the letter but for a comment, on a whole-image map
   and on a patch map: a lasso, its exclude form, either inside groups, and a region of a whole-image map's 3D layout.
   (d) The same selection: for lassos with a fixed seed around a few points, a quarter, a half and nearly all of a
   map, in every form a filter can hold one, the same count and the same checksum of the ids.
And a bulk job by a lasso on a patch map changes exactly the samples the count counts.

What the release before answered is in lasso_on_a_patch_map_spec.json beside this file, recorded from it by these same
functions: the texts of `conditions()`, and the counts and checksums of `selected()`."""

import hashlib
import json
import math
import os
import random
import re
from pathlib import Path
from typing import Any

import pytest

from backend.assistant.grain import image_grain
from backend.routers import datasets, embeddings
from backend.tests import test_bulk_jobs
from backend.tests import test_field_registry_postgres as registry_helpers
from backend.tests.map_answers import json_answer
from backend.tests.test_lasso_on_a_patch_map_reads_spec import far_from_the_clocks, job_to_its_end

registry_database = registry_helpers.registry_database
USER = registry_helpers.USER
needs_postgres = pytest.mark.skipif(
    not os.getenv('FRIDGE_TEST_POSTGRES_DSN'),
    reason='Requires an isolated PostgreSQL/PostGIS test database',
)
RECORDED = json.loads(Path(__file__).with_name('lasso_on_a_patch_map_spec.json').read_text())

PATCHES, WHOLE = 'clip_patch_4x4', 'clip'
IMAGES, OBJECTS = 1_200, 300

Node = dict[str, Any]


def lasso(field: str, outline: list, operator: str = 'embedding_polygon') -> Node:
    return {'field': field, 'operator': operator, 'value': outline}


def group(logic: str, *filters: Node) -> Node:
    return {'logic': logic, 'filters': list(filters)}


# --- The condition's text, to the letter but for a comment ---

TRIANGLE = [[1.5, 2], [30, 4.25], [12, 40]]
CUT = {'matrix': [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1], 'polygon': [[-0.5, -0.5], [0.5, -0.5], [0, 0.75]]}


def filters_on(field: str) -> dict[str, Node]:
    inside, outside = lasso(field, TRIANGLE), lasso(field, TRIANGLE, 'embedding_polygon_exclude')
    crop = {'field': 'crop', 'operator': '=', 'value': 'wheat'}
    return {
        'a lasso': inside,
        'an excluded lasso': outside,
        'a lasso that comes closed': lasso(field, [*TRIANGLE, TRIANGLE[0]]),
        'a lasso back at its start after two points': lasso(field, [[1, 2], [3, 4], [1, 2]]),
        'a NOT around a lasso': group('NOT', inside),
        'a NOT around a lasso and another test': group('NOT', group('AND', inside, crop)),
        'a lasso in an OR group': group('OR', inside, crop),
        'an excluded lasso in an OR group': group('OR', outside, crop),
        'a lasso with a further filter': group('AND', crop, inside),
        'two lassos': group('AND', inside, lasso('dino', TRIANGLE)),
        'a lasso in the image grid of a dataset with objects': image_grain([inside], True),
    }


def conditions() -> dict[str, list]:
    """The SQL text of filters, its parameters, and the number the next one would have."""
    region = {'field': WHOLE, 'operator': 'embedding_region_3d', 'value': [CUT]}
    filters = {
        **{f'{name}, on a whole-image map': node for name, node in filters_on(WHOLE).items()},
        **{f'{name}, on a patch map': node for name, node in filters_on(PATCHES).items()},
        'a lasso on a map of objects': lasso('clip_obj', TRIANGLE),
        'a 3D region': region,
        'a 3D region of two cuts': {**region, 'value': [CUT, CUT]},
        'a NOT around a 3D region': group('NOT', region),
        'a 3D region in an OR group': group('OR', region, {'field': 'crop', 'operator': '=', 'value': 'wheat'}),
    }
    # As the grid, its count and a job ask, and as the embeddings endpoints do, whose samples are aliased.
    asked = {'': None, ', on the embeddings endpoints': datasets.SAMPLES_JOIN_FIELD_MAPPING}
    compiled = {}
    for name, node in filters.items():
        for how, mapping in asked.items():
            args: list = [1]
            text, following = datasets.parse_filter_node(node, args, 2, mapping, set(), 1, array_columns={'tags'})
            compiled[name + how] = [text, args, following]
    return compiled


def without_comments(text: str) -> str:
    """The SQL without its comments, and without the spaces a comment may have brought: what the database reads."""
    text = re.sub(r'/\*.*?\*/|--[^\n]*', ' ', text, flags=re.DOTALL)
    return re.sub(r'(?<=\() | (?=\))', '', ' '.join(text.split()))


def test_5_a_map_is_asked_for_in_the_release_before_s_words_but_for_a_comment():
    """On both kinds of map. The piece may put a mark into the text, a comment; which one is not looked at here."""
    asked = json.loads(json.dumps(conditions()))
    assert asked.keys() == RECORDED['conditions'].keys()
    for name, (text, args, following) in RECORDED['conditions'].items():
        assert [without_comments(asked[name][0]), *asked[name][1:]] == [without_comments(text), args, following], name


# --- The maps and the lassos ---

# A number from 0 to 100 made of a text: the same in every run and on every machine.
SPOT = "((('x' || substr(md5({text}), {at}, 8))::bit(32)::bigint / 4294967296.0) * 100)::float8"
X, Y = SPOT.format(text='i::text', at=1), SPOT.format(text='i::text', at=9)
TILE_X, TILE_Y = (SPOT.format(text="i || '/' || field", at=at) for at in (1, 9))


async def lay_out(database) -> None:
    """Dataset 1: 1,200 images, on a 4x4 patch map, a 2x2 one and a whole-image map, whose tiles lie around the image's
    own spot, so that a lasso takes some images and leaves others. The last hundred images are on no map, and of the
    hundred before them only some tiles are. 300 objects, on no map, each of an image. Dataset 2 has points of its own
    in the same places."""
    tiles = {
        PATCHES: [f'{PATCHES}_r{row}c{column}' for row in range(4) for column in range(4)],
        'clip_patch_2x2': [f'clip_patch_2x2_r{row}c{column}' for row in range(2) for column in range(2)],
        WHOLE: [WHOLE],
    }
    async with registry_helpers.bulk_setup(database) as connection:
        await connection.execute(
            f"""INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
                SELECT i, 1, 's3://map/' || i, 'image', jsonb_build_object('n', i % 10)
                  FROM generate_series(1, {IMAGES}) i;
                INSERT INTO samples (id, dataset_id, filepath, media_type, metadata)
                SELECT {IMAGES} + i, 1, 's3://map/object-' || i, 'object',
                       jsonb_build_object('n', i % 10, 'parent_id', 4 * i) FROM generate_series(1, {OBJECTS}) i;
                INSERT INTO samples (id, dataset_id, filepath, media_type)
                SELECT 10000 + i, 2, 's3://other/' || i, 'image' FROM generate_series(1, 200) i""",
        )
        for fields in tiles.values():
            for dataset, first, last in ((1, 1, IMAGES - 100), (2, 10_001, 10_200)):
                points = f"""SELECT {dataset}, i, field,
                                    {X} + CASE WHEN {len(fields)} > 1 THEN ({TILE_X} - 50) * 0.3 ELSE 0 END AS x,
                                    {Y} + CASE WHEN {len(fields)} > 1 THEN ({TILE_Y} - 50) * 0.3 ELSE 0 END AS y
                               FROM generate_series({first}, {last}) i,
                                    unnest($1::text[]) WITH ORDINALITY AS tile(field, place)
                              WHERE NOT (i BETWEEN {IMAGES - 199} AND {IMAGES} AND place % 4 > i % 4)"""
                await connection.execute(
                    f"""INSERT INTO embeddings (dataset_id, sample_id, field_name, vector)
                        SELECT dataset_id, sample_id, field, '[1,0]'
                          FROM ({points}) AS point(dataset_id, sample_id, field, x, y)""",
                    fields,
                )
                await connection.execute(
                    f"INSERT INTO embedding_coordinates (dataset_id, sample_id, field_name, x, y) {points}",
                    fields,
                )
        await connection.execute('ANALYZE samples')
        await connection.execute('ANALYZE embedding_coordinates')


def around(seed: int, x: float, y: float, reach: float, corners: int = 9) -> list[list[float]]:
    """An outline drawn by hand around a place: its corners in order, some nearer and some farther."""
    chance = random.Random(seed)
    turns = sorted(chance.random() for _ in range(corners))
    return [
        [round(x + far * math.cos(2 * math.pi * turn), 4), round(y + far * math.sin(2 * math.pi * turn), 4)]
        for turn, far in ((turn, reach * (0.8 + 0.4 * chance.random())) for turn in turns)
    ]


LASSOS: dict[str, list[list[float]]] = {
    'a few points, 1': around(1, 41, 37, 4),
    'a few points, 2': around(2, 72, 18, 5),
    'a quarter, 1': around(3, 40, 45, 33),
    'a quarter, 2': around(4, 70, 60, 36),
    'a half, 1': around(5, 50, 50, 54),
    'a half, 2': around(6, 45, 55, 49),
    'nearly all, 1': around(7, 50, 50, 66, corners=24),
    'nearly all, 2': around(8, 52, 48, 66, corners=30),
    # Five corners in one stroke that crosses itself and goes around its middle twice.
    'a star': [[50, 92], [25.3, 16], [90, 63], [10, 63], [74.7, 16]],
}


def forms(field: str, outline: list) -> dict[str, Node]:
    """Every way a filter holds a lasso."""
    inside, outside = lasso(field, outline), lasso(field, outline, 'embedding_polygon_exclude')
    third = {'field': 'n', 'operator': '=', 'value': 3}
    other = lasso(WHOLE if field == PATCHES else PATCHES, LASSOS['a half, 2'])
    return {
        'alone': inside,
        'excluded': outside,
        'in a NOT': group('NOT', inside),
        'in an OR group': group('OR', inside, third),
        'excluded in an OR group': group('OR', outside, third),
        'with a further filter': group('AND', inside, {'field': 'n', 'operator': '<', 'value': 5}),
        'with a lasso on the other map': group('AND', inside, other),
        'in the image grid of a dataset with objects': image_grain([inside], True),
    }


async def found(node: Node) -> list[int]:
    """The ids the grid's request gives for the filter, all in one page, and as many as its count says."""
    request = datasets.SamplesRequest(filters=node, limit=100_000, slim=True, fields='id')
    answer = await datasets.list_samples_post(1, request)
    ids = [item['id'] for item in answer['items']]
    assert ids == sorted(set(ids)) and len(ids) == answer['total']
    return ids


async def selected(database, field: str) -> dict[str, list]:
    """For every lasso and form: how many samples, and the checksum of their ids."""
    answers = {}
    for name, outline in LASSOS.items():
        for form, node in forms(field, outline).items():
            ids = await found(node)
            answers[f'{name}, {form}'] = [len(ids), hashlib.md5(','.join(map(str, ids)).encode()).hexdigest()]
    return answers


async def points_inside(database, field: str) -> dict[str, float]:
    """Which part of the map's points each lasso holds, by PostGIS alone."""
    answers = {}
    for name, outline in LASSOS.items():
        ring = ', '.join(f'{x} {y}' for x, y in [*outline, outline[0]])
        answers[name] = await database.fetchval(
            f"""SELECT count(*) FILTER (WHERE ST_Contains(ST_GeomFromText('POLYGON(({ring}))'), ST_MakePoint(x, y)))
                       / count(*)::float8
                  FROM embedding_coordinates
                 WHERE dataset_id = 1 AND field_name ~ ('^' || $1 || '(_r[0-9]+c[0-9]+)?$')""",
            field,
        )
    return answers


def run(registry_database, scenario):
    registry_database(lambda database: far_from_the_clocks(database, scenario))


# --- The same selection ---


@needs_postgres
@pytest.mark.parametrize('field', [PATCHES, WHOLE])
def test_5_every_lasso_selects_the_samples_it_did(registry_database, field):
    recorded = RECORDED['selected'][field]

    async def scenario(database):
        await lay_out(database)
        held = await points_inside(database, field)
        assert all(0 < held[f'a few points, {n}'] < 0.01 for n in (1, 2)), held
        assert all(0.2 < held[f'a quarter, {n}'] < 0.35 for n in (1, 2)), held
        assert all(0.4 < held[f'a half, {n}'] < 0.65 for n in (1, 2)), held
        assert all(0.9 < held[f'nearly all, {n}'] < 1 for n in (1, 2)), held
        now = await selected(database, field)
        assert now.keys() == recorded.keys()
        assert {name: answer for name, answer in now.items() if answer != recorded[name]} == {}

    run(registry_database, scenario)


@needs_postgres
def test_5_the_map_shows_the_points_of_the_samples_a_lasso_on_a_patch_map_selects(registry_database):
    """The map's own request with the filter: every point of the selected samples, and no other sample's."""

    async def scenario(database):
        await lay_out(database)
        stored = await database.fetch(
            "SELECT sample_id, field_name FROM embedding_coordinates WHERE dataset_id = 1 AND field_name ~ '_4x4_'",
        )
        for form, node in forms(PATCHES, LASSOS['a quarter, 1']).items():
            ids = set(await found(node))
            request = embeddings.EmbeddingsRequest(field=PATCHES, filters=node, sample_pct=100)
            answer = json_answer(await embeddings.get_embeddings_post(1, request))
            shown = {(point['sample_id'], point['field_name']) for point in answer['points']}
            assert shown == {(row['sample_id'], row['field_name']) for row in stored if row['sample_id'] in ids}, form
            assert answer['total'] == len(shown) > 0, form

    run(registry_database, scenario)


# --- A bulk job changes what the count counts ---


@needs_postgres
@pytest.mark.parametrize('name', ['a few points, 1', 'a quarter, 1', 'nearly all, 1'])
@pytest.mark.parametrize('form', ['alone', 'excluded', 'in an OR group'])
def test_a_tag_by_a_lasso_on_a_patch_map_reaches_the_samples_the_count_counts(registry_database, name, form):
    """A job of several units, run to its end: the samples it tagged are the page's, as many as the count and the
    job's own result say, and no other sample changed."""
    node = forms(PATCHES, LASSOS[name])[form]
    recorded = RECORDED['selected'][PATCHES][f'{name}, {form}']

    async def scenario(database):
        await lay_out(database)
        ids = await found(node)
        count = (await datasets.list_samples_post(1, datasets.SamplesRequest(filters=node, limit=0)))['total']
        assert count == len(ids) == recorded[0]
        request = datasets.BulkTagRequest(filters=node, add_tags=['in the lasso'])
        test_bulk_jobs.submitted(await datasets.bulk_tag_samples(1, request, USER))
        job, _ = await job_to_its_end(database)
        tagged = await database.fetch("SELECT id FROM samples WHERE tags = ARRAY['in the lasso'] ORDER BY id")
        assert [row['id'] for row in tagged] == ids
        assert job['result']['updated_count'] == count
        changed = await database.fetchval("SELECT count(*) FROM samples WHERE COALESCE(tags, '{}') <> '{}'")
        assert changed == count

    run(registry_database, scenario)
