"""A cache file is whole, or it is not there (contract g17), 4.8: the whole read keeps rule 2 too. Written from the
contract, not from the code; the world and the objects are test_cache_file_spec.py's.

4.8 (a spec writer's gap made a rule): a renderer's source (a thumbnail, a crop, an overlay) is read whole and handed
to the cache's writer. Where storage gave a length and the bytes read are not that many, nothing is written to the raw
cache; what the request answers is as today (the decoder refuses a cut picture). Where storage gave no length, as
today. So, for a thumbnail and for an overlay whose source's body ends short of the length the store gave (inside the
first MiB, and at exactly 1 MiB of a longer object): afterwards the raw cache holds no file for that object; the answer
is today's; and the next request, the store whole again, reads the object again, answers the right picture and leaves
the whole raw file. Beside it, a pin: the store gives no length and the body is whole: as today, the right picture,
and the whole raw file kept.

The cut bodies, made by the stand-in store (`Store.ends_after`: the body ends with no error, the answer's length the
whole object's): inside the first MiB, `photo()` (a few KB) cut 100 bytes before its end, inside its picture data; at
1 MiB, `photo(MIB + 300)` (padded by comment segments) cut at exactly 1,048,576 bytes. Today's answers: a thumbnail
400 ("Crop/resize failed: image file is truncated"), an overlay 500 ("Composite failed"): the decoder refuses the cut
picture in both. "The right overlay" is the overlay of a second dataset holding the same objects whole from the start
(its own raw cache files and its own overlay file), byte for byte; "the right thumbnail" is 256 x 128 of `photo`'s
colour.
"""

import pytest

from backend.tests import cache_file_seams as seams
from backend.tests import test_cache_file_spec as spec
from backend.tests.test_cache_file_spec import (
    MIB,
    OVERLAY,
    THUMB,
    bucket_dataset,
    heatmap,
    kept,
    media,
    path_of,
    photo,
    the_right_picture,
    world,
)
from backend.tests.test_regions_spec import Regions

database = spec.database
regions_world = spec.regions_world
pytestmark = spec.pytestmark

KEY = 'photo.jpg'
HEAT = {'heat': {'type': 'heatmap', 'map_path': path_of('heat.png'), 'range': [0, 255]}}


def cut_inside_the_first_mib() -> tuple[bytes, int]:
    data = photo()
    return data, len(data) - 100


def cut_at_1_mib() -> tuple[bytes, int]:
    return photo(MIB + 300), MIB


CUTS = [
    pytest.param(cut_inside_the_first_mib, id='short-inside-the-first-mib'),
    pytest.param(cut_at_1_mib, id='at-1mib-of-a-longer-object'),
]


@pytest.mark.parametrize('cut', CUTS)
def test_4_8_a_thumbnail_of_a_body_short_of_its_length_writes_no_raw_file_and_the_next_one_is_right(regions_world, cut):
    """4.8 (rule 2 on the whole read, rule 8): a thumbnail asked of an object whose body ends short of the length the
    store gave: answered as today (400, the decoder refusing the cut picture), and the raw cache holds no file for the
    object; the next request, the store whole again, reads the object again, answers the right thumbnail and leaves the
    whole raw file."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        data, given = cut()
        _, ids = await bucket_dataset(r, s, {KEY: data})
        sample = ids[KEY]
        s.ends_after[KEY] = given

        answer = await media(r, sample, **THUMB)
        assert answer.status_code == 400, (answer.status_code, answer.text)
        assert await kept(seams.RAW, sample, THUMB) is None, 'a short body was written to the raw cache'
        assert seams.temporaries() == []
        assert len(s.reads_of(KEY)) == 1

        s.ends_after.clear()
        again = await media(r, sample, **THUMB)
        assert again.status_code == 200, (again.status_code, again.text)
        the_right_picture(again.content)
        assert len(s.reads_of(KEY)) == 2, 'the next request reads the object again'
        assert await kept(seams.RAW, sample, THUMB) == data

    regions_world(scenario)


@pytest.mark.parametrize('cut', CUTS)
def test_4_8_an_overlay_of_a_base_short_of_its_length_writes_no_raw_file_and_the_next_one_is_right(regions_world, cut):
    """4.8 (rule 2 on the whole read, rule 8): an overlay asked of a sample whose base image's body ends short of the
    length the store gave: answered as today (500, the decoder refusing the cut picture), and the raw cache holds no
    file for the base; the next request, the store whole again, reads the base again, answers the right overlay and
    leaves the whole raw file."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        data, given = cut()
        objects = {KEY: data, 'heat.png': heatmap()}
        _, reference = await bucket_dataset(r, s, objects, name='reference', metadata={KEY: HEAT})
        _, ids = await bucket_dataset(r, s, objects, metadata={KEY: HEAT})
        sample = ids[KEY]
        right = await media(r, reference[KEY], **OVERLAY)
        assert right.status_code == 200, (right.status_code, right.text)
        reads = len(s.reads_of(KEY))
        s.ends_after[KEY] = given

        answer = await media(r, sample, **OVERLAY)
        assert answer.status_code == 500, (answer.status_code, answer.text)
        assert await kept(seams.RAW, sample, OVERLAY) is None, 'a short body was written to the raw cache'
        assert seams.temporaries() == []
        assert len(s.reads_of(KEY)) == reads + 1

        s.ends_after.clear()
        again = await media(r, sample, **OVERLAY)
        assert (again.status_code, again.content == right.content) == (200, True), (again.status_code, again.text)
        assert len(s.reads_of(KEY)) == reads + 2, 'the next request reads the base again'
        assert await kept(seams.RAW, sample, OVERLAY) == data

    regions_world(scenario)


def test_4_8_a_thumbnail_of_a_whole_body_without_a_length_is_as_today(regions_world):
    """4.8 (a pin of today): a thumbnail asked of an object the store answers without a length, its body whole: as
    today, the right thumbnail, and the whole object kept in the raw cache."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        data = photo(MIB + 300)
        _, ids = await bucket_dataset(r, s, {KEY: data})
        sample = ids[KEY]
        s.no_length.add(KEY)

        answer = await media(r, sample, **THUMB)
        assert answer.status_code == 200, (answer.status_code, answer.text)
        the_right_picture(answer.content)
        assert await kept(seams.RAW, sample, THUMB) == data
        assert seams.temporaries() == []

    regions_world(scenario)
