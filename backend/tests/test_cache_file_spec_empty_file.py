"""A cache file is whole, or it is not there (contract g17), test 3: an empty file found in a cache. Written from the
contract, not from the code; the world and the objects are test_cache_file_spec.py's.

Test 3 stands on rule 4: an empty file found in a cache is a miss, in every cache the media routes read (raw S3,
crops, composites, a mirror's). It is not served and not handed to a renderer: the object is read again (the
derivative rendered again), answered, and the file replaced by the whole one. The miss comes before the "not
modified" answer: a browser holding the empty answer asks with that file's validators and gets 200 with the whole
body, not 304. And rule 8: the healed answer is a miss, with a miss's headers.

How a test gets "the whole body": it asks once with nothing planted (a miss, answered whole), then plants the empty
file over what that left (cache_file_seams.plant), as the fault left them, and asks again: the answer must be the
first answer's bytes. A thumbnail or an overlay of the same source renders to the same bytes each time.

"The empty file's own If-None-Match": for a raw object's hit, what the hit would have sent with the empty file, the
ETag and Last-Modified that Starlette's FileResponse gives that file (the hit answers with a FileResponse today), sent
as a browser revalidates (If-None-Match and If-Modified-Since together); for a thumbnail, the ETag its answers carry
(the same for the empty answer and the whole one). An overlay's and a mirror's answers carry no ETag.
"""

import os

import pytest
from starlette.responses import FileResponse

from backend.tests import cache_file_seams as seams
from backend.tests import test_cache_file_spec as spec
from backend.tests.test_cache_file_spec import (
    OVERLAY,
    THUMB,
    bucket_dataset,
    heatmap,
    kept,
    media,
    mirror_headers,
    mirrored,
    overlay_headers,
    path_of,
    photo,
    raw_miss,
    raw_object,
    the_right_picture,
    thumbnail_headers,
    world,
)
from backend.tests.test_regions_spec import Regions

database = spec.database
regions_world = spec.regions_world
pytestmark = spec.pytestmark

KEY = 'photo.jpg'


def validators(planted: os.PathLike) -> dict[str, str]:
    """The ETag and Last-Modified a hit of the planted file sends, as a browser that was given it sends them back."""
    headers = FileResponse(os.fspath(planted), stat_result=os.stat(planted)).headers
    return {'If-None-Match': headers['etag'], 'If-Modified-Since': headers['last-modified']}


def test_3_an_empty_raw_file_is_a_miss_answered_whole_and_replaced_also_for_its_own_validators(regions_world):
    """Test 3 (rule 4, rule 8): an empty file in the raw cache: the next request answers the whole object as a miss,
    and the file is whole afterwards; the same request sent with the empty file's own validators gets 200 with the
    whole object, not 304."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        data = raw_object(40_000)
        _, ids = await bucket_dataset(r, s, {KEY: data})
        sample = ids[KEY]
        first = await media(r, sample)
        assert (first.status_code, first.content == data) == (200, True)
        assert await kept(seams.RAW, sample, {}) == data

        await seams.plant(seams.RAW, sample, {}, b'')
        answer = await media(r, sample)
        assert (answer.status_code, len(answer.content)) == (200, len(data)), answer.headers
        assert answer.content == data
        raw_miss(answer.headers, len(data))
        assert await kept(seams.RAW, sample, {}) == data

        planted = await seams.plant(seams.RAW, sample, {}, b'')
        answer = await media(r, sample, headers=validators(planted))
        assert (answer.status_code, len(answer.content)) == (200, len(data)), answer.headers
        assert answer.content == data
        assert await kept(seams.RAW, sample, {}) == data
        assert len(s.reads_of(KEY)) == 3

    regions_world(scenario)


def test_3_an_empty_thumbnail_is_a_miss_rendered_again_and_replaced_also_for_its_etag(regions_world):
    """Test 3 (rule 4, rule 8): an empty file in the crop cache: the next request answers the whole thumbnail as a
    miss (the same ETag), and the file is whole afterwards; the same request sent with the thumbnail's ETag gets 200
    with the whole thumbnail."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        _, ids = await bucket_dataset(r, s, {KEY: photo()})
        sample = ids[KEY]
        first = await media(r, sample, **THUMB)
        assert first.status_code == 200, first.text
        the_right_picture(first.content)
        assert await kept(seams.CROP, sample, THUMB) == first.content

        await seams.plant(seams.CROP, sample, THUMB, b'')
        answer = await media(r, sample, **THUMB)
        assert (answer.status_code, answer.content == first.content) == (200, True), len(answer.content)
        thumbnail_headers(answer.headers, 'MISS')
        assert answer.headers['etag'] == first.headers['etag']
        assert await kept(seams.CROP, sample, THUMB) == first.content

        await seams.plant(seams.CROP, sample, THUMB, b'')
        answer = await media(r, sample, headers={'If-None-Match': first.headers['etag']}, **THUMB)
        assert (answer.status_code, answer.content == first.content) == (200, True), len(answer.content)
        assert await kept(seams.CROP, sample, THUMB) == first.content

    regions_world(scenario)


def test_3_an_empty_overlay_is_a_miss_rendered_again_and_replaced(regions_world):
    """Test 3 (rule 4, rule 8): an empty file in the composite cache: the next request answers the whole overlay as a
    miss, and the file is whole afterwards."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        heat = {'heat': {'type': 'heatmap', 'map_path': path_of('heat.png'), 'range': [0, 255]}}
        _, ids = await bucket_dataset(r, s, {KEY: photo(), 'heat.png': heatmap()}, metadata={KEY: heat})
        sample = ids[KEY]
        first = await media(r, sample, **OVERLAY)
        assert first.status_code == 200, first.text
        assert await kept(seams.COMPOSITE, sample, OVERLAY) == first.content

        await seams.plant(seams.COMPOSITE, sample, OVERLAY, b'')
        answer = await media(r, sample, **OVERLAY)
        assert (answer.status_code, answer.content == first.content) == (200, True), len(answer.content)
        overlay_headers(answer.headers, 'MISS')
        assert await kept(seams.COMPOSITE, sample, OVERLAY) == first.content

    regions_world(scenario)


@pytest.mark.parametrize('params', [{}, THUMB], ids=['full', 'thumbnail'])
def test_3_an_empty_copy_in_a_mirrors_cache_is_a_miss_asked_of_the_primary_and_replaced(regions_world, params):
    """Test 3 (rule 4, rule 8): an empty file in a mirror's cache: the next request asks the primary again and answers
    the whole answer as a miss, and the mirror's file is whole afterwards."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        _, copies = await mirrored(r, s, {KEY: photo()})
        sample = copies[KEY]
        first = await media(r, sample, **params)
        assert first.status_code == 200, first.text
        assert await kept(seams.MIRROR, sample, params) == first.content

        await seams.plant(seams.MIRROR, sample, params, b'')
        answer = await media(r, sample, **params)
        assert (answer.status_code, answer.content == first.content) == (200, True), len(answer.content)
        mirror_headers(answer.headers, hit=False, thumbnail=bool(params))
        assert await kept(seams.MIRROR, sample, params) == first.content

    regions_world(scenario)


def test_3_a_thumbnail_of_an_object_whose_raw_file_is_empty_is_the_right_picture(regions_world):
    """Test 3 (rule 4, round 1): a thumbnail asked for of an object whose raw cache file is empty: the right picture
    (the empty file is not handed to the renderer), and the raw file is whole afterwards."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        data = photo()
        _, ids = await bucket_dataset(r, s, {KEY: data})
        sample = ids[KEY]
        await seams.plant(seams.RAW, sample, THUMB, b'')

        answer = await media(r, sample, **THUMB)
        assert answer.status_code == 200, (answer.status_code, answer.text)
        thumbnail_headers(answer.headers, 'MISS')
        the_right_picture(answer.content)
        assert await kept(seams.RAW, sample, THUMB) == data

    regions_world(scenario)
