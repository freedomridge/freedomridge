"""The map query's JSON answer is built off the event loop, a slice of points at a time, and sent as it was built.

Built on the loop in one go (a dict a point, FastAPI's pass over all of them, one json.dumps), an answer of 3.7 million
points held its worker for 17 seconds, and for 35 with 3D places: the worker served nobody else meanwhile, and under
`uvicorn --workers` it was replaced for not answering its ping. These tests pin what replaced that: the same bytes,
never more than a slice in one encoding call, an encoding that stops when its request is gone, and a body sent in
its pieces with its length known."""

import asyncio
import datetime
import decimal
import json
import os
import threading
import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from backend.routers import embeddings
from backend.tests import test_field_registry_postgres
from backend.tests.map_answers import json_answer
from backend.tests.test_layout_coordinates import seed, upload

TAIL = {
    'total': 12,
    'sampled': False,
    'rank_stale': False,
    'map_state': {'managed': True, 'model_id': uuid.UUID(int=7)},
    'layout_id': 'a-b',
    'layout3_id': None,
}


def as_before(rows, request, is_patch, tail):
    """The answer's bytes as the handler made them until now: its own loop, then FastAPI's encoding of the dict."""
    points = []
    for row in rows:
        point = {'sample_id': row['sample_id'], 'x': row['x'], 'y': row['y']}
        if request.include_3d:
            point.update(x3=row['x3'], y3=row['y3'], z3=row['z3'])
        if is_patch and 'field_name' in row:
            point['field_name'] = row['field_name']
            match = embeddings._PATCH_RC_RE.search(row['field_name'])
            if match:
                point['patch_position'] = f'r{match.group(1)}c{match.group(2)}'
        for name in request.include_fields or []:
            alias = name.replace('.', '_') if '.' in name else name
            if alias in row:
                point[alias] = row[alias]
            elif name in row:
                point[name] = row[name]
        points.append(point)
    return JSONResponse(jsonable_encoder({'points': points, **tail})).body


def rows_of(count, **more):
    return [
        {'sample_id': i, 'x': i / 3, 'y': -i * 1.5, **{key: value(i) for key, value in more.items()}}
        for i in range(count)
    ]


SHAPES = {
    'plain': (rows_of(10), embeddings.EmbeddingsRequest(), False),
    'no points': ([], embeddings.EmbeddingsRequest(), False),
    'one point': (rows_of(1), embeddings.EmbeddingsRequest(), False),
    'exactly a slice': (rows_of(3), embeddings.EmbeddingsRequest(), False),
    '3D places, some without': (
        rows_of(
            10,
            x3=lambda i: i * 0.1 if i % 4 else None,
            y3=lambda i: 2.0 if i % 4 else None,
            z3=lambda i: -1e-7 * i if i % 4 else None,
        ),
        embeddings.EmbeddingsRequest(include_3d=True),
        False,
    ),
    'a patch map': (
        rows_of(7, field_name=lambda i: f'clip_patch_4x4_r{i % 4}c{i // 4}'),
        embeddings.EmbeddingsRequest(field='clip_patch_4x4'),
        True,
    ),
    'include fields: text, a date, a decimal, an id, a list, a dotted name': (
        rows_of(
            8,
            label=lambda i: 'été' if i % 2 else None,
            taken=lambda i: datetime.datetime(2026, 12, 1 + i, 8, 30, tzinfo=datetime.timezone.utc),
            price=lambda i: decimal.Decimal(i) / 4,
            key=lambda i: uuid.UUID(int=i),
            tags=lambda i: ['a', i],
            detections_label=lambda i: f'kind {i}',
        ),
        embeddings.EmbeddingsRequest(
            include_fields=['label', 'taken', 'price', 'key', 'tags', 'detections.label', 'absent'],
        ),
        False,
    ),
}


@pytest.mark.parametrize('shape', SHAPES)
def test_the_answer_is_the_bytes_it_always_was(shape, monkeypatch):
    rows, request, is_patch = SHAPES[shape]
    monkeypatch.setattr(embeddings, 'POINTS_PER_ENCODE', 3)
    pieces = embeddings.points_json(list(rows), request, is_patch, TAIL, threading.Event())
    assert b''.join(pieces) == as_before(rows, request, is_patch, TAIL)


def test_the_rows_are_let_go_a_slice_at_a_time_as_the_answer_grows(monkeypatch):
    # Released in one go when the handler returned, 3.7 million rows held the event loop for a quarter of a second.
    monkeypatch.setattr(embeddings, 'POINTS_PER_ENCODE', 4)
    rows = rows_of(10)
    held = []
    dumps = json.dumps

    def counting(value, **options):
        if isinstance(value, list):
            held.append(sum(row is not None for row in rows))  # the rows still held when a slice is encoded
        return dumps(value, **options)

    monkeypatch.setattr(json, 'dumps', counting)
    pieces = embeddings.points_json(rows, embeddings.EmbeddingsRequest(), False, TAIL, threading.Event())
    assert held == [10, 6, 2]
    assert rows == [None] * 10  # the list keeps its length: the handler counted it before
    assert len(json.loads(b''.join(pieces))['points']) == 10
    # The binary answer's thread does the same once its columns are built.
    rows = rows_of(10)
    response = embeddings._binary_answer(rows, 10, False, None, None, None, False, None, False)
    assert rows == [None] * 10 and response.media_type == 'application/octet-stream'


def test_no_encoding_call_is_given_more_than_a_slice_of_points(monkeypatch):
    lengths = []
    dumps = json.dumps

    def recording(value, **options):
        if isinstance(value, list):
            lengths.append(len(value))
        return dumps(value, **options)

    monkeypatch.setattr(json, 'dumps', recording)
    monkeypatch.setattr(embeddings, 'POINTS_PER_ENCODE', 4)
    embeddings.points_json(rows_of(10), embeddings.EmbeddingsRequest(), False, TAIL, threading.Event())
    assert lengths == [4, 4, 2]


def test_a_number_json_cannot_hold_is_an_error_and_never_part_of_an_answer():
    rows = rows_of(5)
    rows[3]['x'] = float('nan')
    with pytest.raises(ValueError, match='not JSON compliant'):
        embeddings.points_json(rows, embeddings.EmbeddingsRequest(), False, TAIL, threading.Event())


def test_the_encoding_stops_within_a_slice_once_its_request_is_gone(monkeypatch):
    monkeypatch.setattr(embeddings, 'POINTS_PER_ENCODE', 2)
    gone = threading.Event()
    slices = []
    dumps = json.dumps

    def leaving(value, **options):
        if isinstance(value, list):
            slices.append(len(value))
            if len(slices) == 2:
                gone.set()  # the client leaves while the second slice is encoded
        return dumps(value, **options)

    monkeypatch.setattr(json, 'dumps', leaving)
    with pytest.raises(embeddings.RequestGone):
        embeddings.points_json(rows_of(20), embeddings.EmbeddingsRequest(), False, TAIL, gone)
    assert slices == [2, 2]  # of ten slices


def test_the_answer_is_sent_in_its_pieces_with_its_length():
    pieces = embeddings.points_json(rows_of(7), embeddings.EmbeddingsRequest(), False, TAIL, threading.Event())
    assert len(pieces) > 2
    response = embeddings.PointsJSON(pieces)
    sent = []

    async def send(message):
        sent.append(message)

    asyncio.run(response({'type': 'http'}, None, send))
    start, *bodies = sent
    headers = dict(start['headers'])
    assert start['status'] == 200 and headers[b'content-type'] == b'application/json'
    assert int(headers[b'content-length']) == sum(len(piece) for piece in pieces)
    assert [body['body'] for body in bodies] == pieces  # as built, not joined
    assert [body['more_body'] for body in bodies] == [True] * (len(pieces) - 1) + [False]
    # What a test reads of it (backend/tests/map_answers.py).
    assert json_answer(response)["total"] == 12 and len(json_answer(response)["points"]) == 7


# --- The handler itself, with a database ---

registry_database = test_field_registry_postgres.registry_database
needs_postgres = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Disposable PostgreSQL required')


@needs_postgres
def test_the_answer_is_built_in_a_thread_with_no_database_connection_held(registry_database, monkeypatch):
    monkeypatch.setattr(embeddings, 'require_free_space', AsyncMock())

    async def scenario(database):
        await seed(database)
        await upload(range(1, 9))
        seen = {}
        to_thread = asyncio.to_thread

        async def recording(function, *args):
            # Other requests run while the thread works: one that held a connection here would keep it from them
            # for as long as the encoding takes.
            seen['function'] = function
            seen['connections out'] = database.pool.get_size() - database.pool.get_idle_size()
            return await to_thread(function, *args)

        monkeypatch.setattr(asyncio, 'to_thread', recording)
        answer = json_answer(await embeddings.get_embeddings_post(1, embeddings.EmbeddingsRequest(sample_pct=100)))
        assert seen == {'function': embeddings.points_json, 'connections out': 0}
        assert [point['sample_id'] for point in answer['points']] == list(range(1, 9)) and answer['total'] == 8

    registry_database(scenario)


@needs_postgres
def test_a_request_that_is_cancelled_ends_its_encoding(registry_database, monkeypatch):
    monkeypatch.setattr(embeddings, 'require_free_space', AsyncMock())

    async def scenario(database):
        await seed(database)
        await upload(range(1, 9))
        started, release, seen = threading.Event(), threading.Event(), {}
        encode = embeddings.points_json

        def slow(rows, request, is_patch, tail, gone):
            seen['gone'] = gone
            started.set()
            release.wait(10)  # the encoding is under way when the client leaves
            return encode(rows, request, is_patch, tail, gone)

        monkeypatch.setattr(embeddings, 'points_json', slow)
        asked = asyncio.ensure_future(embeddings.get_embeddings_post(1, embeddings.EmbeddingsRequest(sample_pct=100)))
        assert await asyncio.to_thread(started.wait, 10)
        asked.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asked
        try:
            # A thread cannot be cancelled: it is told, and ends before its next slice (the test above).
            assert seen['gone'].is_set()
        finally:
            release.set()

    registry_database(scenario)
