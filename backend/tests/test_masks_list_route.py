"""The file of one mask of a list (contract g13, section 3 and 9.3): `GET /api/samples/{id}/media?field=<list>.maskPath
&element=<id>` finds the element by its `id`, never by its place, on a sample, on a version and through a mirror."""

# ruff: noqa: F811
# flake8: noqa: F811
import os
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import HTTPException

from backend import follower_sync, main
from backend.routers import followers, versions
from backend.tests.test_field_registry_postgres import USER, ingest, registry_database  # noqa: F401
from backend.tests.test_follower_sync import copied, mirror_of, setup, sync

pytestmark = pytest.mark.skipif(not os.getenv('FRIDGE_TEST_POSTGRES_DSN'), reason='Requires disposable PostgreSQL')
ODD_ID = 'we"ird)$\\\'x'
MASKS = [
    {'maskPath': '/m/text.png', 'label': 'a', 'id': 'abc'},
    {'maskPath': '/m/seven.png', 'label': 'b', 'id': 7},
    {'maskPath': '/m/eight.png', 'label': 'c', 'id': 8.0},
    {'maskPath': '/m/zero-seven.png', 'label': 'd', 'id': '07'},
    {'maskPath': '/m/odd.png', 'label': 'e', 'id': ODD_ID},
    {'maskPath': '/m/twice-1.png', 'label': 'f', 'id': 'twice'},
    {'maskPath': '/m/twice-2.png', 'label': 'g', 'id': 'twice'},
    {'label': 'h', 'id': 'nofile'},
    {'maskPath': '/m/seventy.png', 'label': 'i', 'id': 70},
    'a stray element',
    {'maskPath': 5, 'label': 'j', 'id': 'number-path'},  # a maskPath that is no text names no file (10.16)
    {'maskPath': {'path': '/m/text.png'}, 'label': 'k', 'id': 'object-path'},
]


def _serve(monkeypatch, database, tmp_path):
    """serve_media on the test's database, files under tmp_path; the answer is the file it would send."""
    monkeypatch.setattr(main, 'db', database)
    monkeypatch.setattr(main, '_resolve_local_path', lambda path: str(tmp_path / os.path.basename(path)))
    monkeypatch.setattr(main, 'get_optional_user', AsyncMock(return_value={'id': 1, 'role': 'admin'}))
    monkeypatch.setattr(main, 'check_dataset_access', AsyncMock())
    monkeypatch.setattr(main, '_readable_here', AsyncMock(return_value=True))
    monkeypatch.setattr(main, '_full_media_file_response', lambda request, path, **kwargs: os.path.basename(path))
    for name in ('text', 'seven', 'eight', 'zero-seven', 'odd', 'twice-1', 'twice-2', 'seventy', 'single'):
        (tmp_path / f'{name}.png').write_bytes(b'\x89PNG\r\n\x1a\n')

    async def serve(sample_id, element, field='masks.maskPath', **kwargs):
        return await main.serve_media(sample_id, MagicMock(), field=field, element=element, **kwargs)

    return serve


async def _status(call):
    with pytest.raises(HTTPException) as error:
        await call
    return error.value.status_code, error.value.detail


def test_an_element_is_found_by_the_text_of_its_id_and_a_whole_number_by_number(
    monkeypatch,
    registry_database,
    tmp_path,
):
    async def scenario(database):
        serve = _serve(monkeypatch, database, tmp_path)
        ids = (await ingest([{'masks': MASKS, 'single': {'maskPath': '/m/single.png'}, 'empty': None}]))['ids']
        sid = ids[0]
        assert await serve(sid, 'abc') == 'text.png'
        assert await serve(sid, '7') == 'seven.png'
        assert await serve(sid, '8') == 'eight.png'  # stored as 8.0: found by number
        assert await serve(sid, '8.0') == 'eight.png'  # and by its text
        assert await serve(sid, '07') == 'zero-seven.png'  # a text id, never read as the number 7
        assert await serve(sid, ODD_ID) == 'odd.png'  # reaches the database as a parameter
        assert await serve(sid, '70') == 'seventy.png'
        prefix = f"Sample {sid} has no value for field 'masks.maskPath'"
        for element in (
            '+7',
            '7_0',
            ' 7',
            '7.5',
            '-0',
            'missing',
            'twice',
            'nofile',
            '٧',
            'number-path',
            'object-path',
        ):
            status, detail = await _status(serve(sid, element))
            assert status == 404 and detail.startswith(prefix) and f"element '{element}'" in detail, element
        # A NUL can't reach the database: the request is refused (it was a 500).
        assert (await _status(serve(sid, 'a\x00b')))[0] == 400
        # Without element, the field is read as before: a list has no maskPath of its own.
        assert await _status(main.serve_media(sid, MagicMock(), field='masks.maskPath')) == (404, prefix)
        assert await main.serve_media(sid, MagicMock(), field='single.maskPath') == 'single.png'

        # element names an element of a list: on another path, or a field holding no list, it is refused.
        for field in ('masks', 'masks.label', 'filepath', 'masks.maskPath.x', 'single.labels'):
            assert (await _status(serve(sid, '7', field=field)))[0] == 400, field
        assert (await _status(serve(sid, '7', field='single.maskPath')))[0] == 400
        # A field whose value is null, or that the sample has not, is a field with no value.
        for field in ('empty.maskPath', 'nothing.maskPath'):
            status, detail = await _status(serve(sid, '7', field=field))
            assert status == 404 and detail.startswith(f"Sample {sid} has no value for field '{field}'")

    registry_database(scenario)


def test_the_same_number_stored_twice_is_two_elements(monkeypatch, registry_database, tmp_path):
    async def scenario(database):
        serve = _serve(monkeypatch, database, tmp_path)
        listed = [
            {'maskPath': '/m/seven.png', 'label': 'a', 'id': 7},
            {'maskPath': '/m/eight.png', 'label': 'b', 'id': 7.0},
        ]
        sid = (await ingest([{'masks': listed}]))['ids'][0]
        assert (await _status(serve(sid, '7')))[0] == 404
        text_and_number = [
            {'maskPath': '/m/seven.png', 'label': 'a', 'id': 7},
            {'maskPath': '/m/text.png', 'label': 'b', 'id': '7'},
        ]
        other = (await ingest([{'masks': text_and_number}], prefix='other'))['ids'][0]
        assert (await _status(serve(other, '7')))[0] == 404  # the page names both "7": neither can be drawn

    registry_database(scenario)


def test_element_asks_who_may_open_the_dataset_first(monkeypatch, registry_database, tmp_path):
    async def scenario(database):
        serve = _serve(monkeypatch, database, tmp_path)
        sid = (await ingest([{'masks': MASKS, 'single': {'maskPath': '/m/single.png'}}]))['ids'][0]
        monkeypatch.setattr(
            main,
            'check_dataset_access',
            AsyncMock(side_effect=HTTPException(status_code=403, detail='no')),
        )
        for field in ('masks.maskPath', 'single.maskPath', 'nothing.maskPath'):
            assert await _status(serve(sid, '7', field=field)) == (404, 'Sample not found'), field
        monkeypatch.setattr(main, 'get_optional_user', AsyncMock(return_value=None))
        assert (await _status(serve(sid, '7')))[0] == 401

    registry_database(scenario)


def test_a_version_answers_from_its_own_list(monkeypatch, registry_database, tmp_path):
    async def scenario(database):
        serve = _serve(monkeypatch, database, tmp_path)
        sid = (await ingest([{'masks': [{'maskPath': '/m/seven.png', 'label': 'a', 'id': 'm'}]}]))['ids'][0]
        version = (await versions.create_version(1, versions.CreateVersionRequest(name='before')))['id']
        await database.execute(
            """UPDATE samples SET metadata = '{"masks": [{"maskPath": "/m/eight.png", "label": "a", "id": "m"}]}'
               WHERE id = $1""",
            sid,
        )
        assert await serve(sid, 'm') == 'eight.png'
        assert await serve(sid, 'm', version_id=version) == 'seven.png'
        status, detail = await _status(serve(sid, 'gone', version_id=version))
        assert status == 404 and detail.startswith(f"Sample {sid} has no value for field 'masks.maskPath'")

    registry_database(scenario)


def test_a_mirror_asks_its_primary_for_the_element_and_an_older_primary_answers_404(
    monkeypatch,
    registry_database,
    tmp_path,
):
    async def scenario(database):
        _, link_id = await setup(monkeypatch, database)
        monkeypatch.setattr(main, 'db', database)
        monkeypatch.setattr(main, '_resolve_local_path', lambda path: str(tmp_path / os.path.basename(path)))
        monkeypatch.setattr(main, 'S3_LOCAL_PATH', str(tmp_path / 'cache'))
        monkeypatch.setattr(main, 'get_optional_user', AsyncMock(return_value={'id': 1, 'role': 'admin'}))
        monkeypatch.setattr(main, 'check_dataset_access', AsyncMock())
        monkeypatch.setattr(main, '_readable_here', AsyncMock(return_value=False))  # the mirror reads no file itself
        monkeypatch.setattr(main, '_queue_media_cache', main._write_media_cache)
        main._primary_clients.clear()
        (tmp_path / 'first.png').write_bytes(b'\x89PNG\r\n\x1a\nfirst')
        (tmp_path / 'second.png').write_bytes(b'\x89PNG\r\n\x1a\nsecond')
        listed = [
            {'maskPath': '/m/first.png', 'label': 'a', 'id': 'one'},
            {'maskPath': '/m/second.png', 'label': 'b', 'id': 2},
        ]
        await ingest([{'masks': listed}], dataset_id=1, prefix='/fr-images/a')
        follower = await database.fetchval('SELECT id FROM followers')
        await followers.follow_dataset(follower, 1, followers.FollowOptions(images=True), user=USER)
        await sync(database, link_id)
        [sample] = (await copied(database, await mirror_of(database))).values()

        asked = []
        connect = follower_sync.connect

        def watched(link, instance=None, *, drop_element=False):
            client = connect(link, instance)
            transport = client._transport

            class Watch(httpx.AsyncBaseTransport):
                async def handle_async_request(self, request):
                    asked.append(dict(request.url.params))
                    if drop_element:  # a primary from before this release knows no `element`
                        request.url = request.url.copy_remove_param('element')
                    return await transport.handle_async_request(request)

            client._transport = Watch()
            return client

        monkeypatch.setattr(follower_sync, 'connect', watched)
        first = await main.serve_sample_media(sample['id'], MagicMock(), field='masks.maskPath', element='one')
        second = await main.serve_sample_media(sample['id'], MagicMock(), field='masks.maskPath', element='2')
        assert first.body.endswith(b'first') and second.body.endswith(b'second')
        assert [params.get('element') for params in asked] == ['one', '2']
        assert all(params['field'] == 'masks.maskPath' for params in asked)

        main._primary_clients.clear()
        monkeypatch.setattr(main, 'S3_LOCAL_PATH', str(tmp_path / 'cache-older'))
        monkeypatch.setattr(
            follower_sync,
            'connect',
            lambda link, instance=None: watched(link, instance, drop_element=True),
        )
        with pytest.raises(HTTPException) as older:
            await main.serve_sample_media(sample['id'], MagicMock(), field='masks.maskPath', element='one')
        assert older.value.status_code == 404 and 'has no value for field' in older.value.detail

    registry_database(scenario)
