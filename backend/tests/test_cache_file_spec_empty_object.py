"""A cache file is whole, or it is not there (contract g17), test 4: a really empty object. Written from the contract,
not from the code; the world and the objects are test_cache_file_spec.py's.

Test 4 stands on rule 3: an empty body is never written to a cache (not by the streaming copy, not by the cache's
writer, not as a mirror's copy of its primary's answer, not as a derivative); an object that really is empty is
answered empty from storage each time. So a really empty object is answered empty twice, each time read from
storage, as a miss (rule 8: a miss's headers), and no file is written; the same through a mirror, whose primary
answers it empty each time; and its thumbnail, which no renderer can make, leaves no file either: not the
thumbnail, and not the empty object it was asked to render (the cache's writer refuses an empty body). The answers
to a thumbnail are today's: 415 (not an image the server can read), and from a mirror 502 (its primary answered
415).
"""

import pytest

from backend.tests import cache_file_seams as seams
from backend.tests import test_cache_file_spec as spec
from backend.tests.test_cache_file_spec import THUMB, bucket_dataset, kept, media, mirror_headers, mirrored, world
from backend.tests.test_regions_spec import Regions

database = spec.database
regions_world = spec.regions_world
pytestmark = spec.pytestmark

KEY = 'nothing.jpg'


def test_4_a_really_empty_object_is_answered_empty_twice_from_storage_and_no_file_is_written(regions_world):
    """Test 4 (rule 3, rule 8): a really empty object: answered empty, twice, each time as a miss read from storage;
    no file is written in the raw cache, and no temporary is left."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        _, ids = await bucket_dataset(r, s, {KEY: b''})
        sample = ids[KEY]
        for time in (1, 2):
            answer = await media(r, sample)
            assert (answer.status_code, answer.content) == (200, b''), (time, answer.status_code, answer.text)
            assert answer.headers.get('x-cache') == 'MISS', (time, dict(answer.headers))
            assert len(s.reads_of(KEY)) == time, 'answered from storage each time'
            assert await kept(seams.RAW, sample, {}) is None
            assert seams.temporaries() == []

    regions_world(scenario)


@pytest.mark.parametrize('params', [{}, THUMB], ids=['full', 'thumbnail'])
def test_4_a_really_empty_object_through_a_mirror_is_answered_as_its_primary_answers_and_nothing_is_kept(
    regions_world,
    params,
):
    """Test 4 (rule 3): a really empty object asked of a mirror, twice: answered as today each time (empty, as a
    mirror's miss; its thumbnail 502, the primary having refused it), the primary reading it from storage each time;
    the mirror keeps no file, the primary none, and no temporary is left."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        ids, copies = await mirrored(r, s, {KEY: b''})
        sample = copies[KEY]
        for time in (1, 2):
            answer = await media(r, sample, **params)
            if params:
                assert answer.status_code == 502, (time, answer.status_code, answer.text)
            else:
                assert (answer.status_code, answer.content) == (200, b''), (time, answer.status_code, answer.text)
                mirror_headers(answer.headers, hit=False, thumbnail=False)
            assert len(s.reads_of(KEY)) == time, 'asked of the primary, and by it of storage, each time'
            assert await kept(seams.MIRROR, sample, params) is None
            assert await kept(seams.RAW, ids[KEY], params) is None
            assert seams.temporaries() == []

    regions_world(scenario)


def test_4_a_thumbnail_of_a_really_empty_object_leaves_no_file(regions_world):
    """Test 4 (rule 3): a thumbnail of a really empty object, twice: refused as today (415) each time, the object read
    from storage each time; neither a thumbnail nor the empty object is written to a cache."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        _, ids = await bucket_dataset(r, s, {KEY: b''})
        sample = ids[KEY]
        for time in (1, 2):
            answer = await media(r, sample, **THUMB)
            assert answer.status_code == 415, (time, answer.status_code, answer.text)
            assert len(s.reads_of(KEY)) == time, 'read from storage each time'
            assert await kept(seams.CROP, sample, THUMB) is None
            assert await kept(seams.RAW, sample, THUMB) is None
            assert seams.temporaries() == []

    regions_world(scenario)
