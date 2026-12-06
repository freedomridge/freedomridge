"""A cache file is whole, or it is not there (contract g17), test 5: a file cut short. Written from the contract, not
from the code; the world and the objects are test_cache_file_spec.py's.

Test 5 stands on rule 5: a cached copy of a source file whose size is a whole number of MiB (1,048,576 bytes), more
than none, is not trusted as it is: its source is asked for the object's length before the copy is served or handed
to a renderer; where they differ it is a miss as in rule 4 (answered whole, the file replaced by the whole one, and
the miss before the "not modified" answer); where they agree it is served. The question is asked off the event loop
with a short time limit of its own; where it fails (storage unreachable, the limit, a 5xx) the file is served as
today and nothing is written. And rule 8: a healed file is answered as a miss, one served as it is as a hit.

The bad files are planted in the raw cache (cache_file_seams.plant). "The store was asked for the length" is the
stand-in's record of rule 5's question (Store.lengths), however the build asks it; "served as it is" is the planted
bytes answered as a hit, the store not read for the object's bytes (no Read), the file not written again (its bytes,
its inode and its modification time as planted) and no temporary. "No answer in time": the stand-in never answers and
the server's limit is set to half a second (cache_file_seams.length_limit); the request is bounded at 30 seconds, so
a server that waits for the answer fails the test plainly.

Where the contract leaves a point open, these tests read it this way: "one file in about a million ... pays that one
question on each read" means a file of another size is served as it is without the question (a pin of today); and
"before the copy is served or handed to a renderer" is asked with a thumbnail of a picture whose raw file is cut at
1 MiB, which must be the right picture.
"""

import asyncio
import os
from pathlib import Path

import pytest
from starlette.responses import FileResponse

from backend.tests import cache_file_seams as seams
from backend.tests import test_cache_file_spec as spec
from backend.tests.test_cache_file_spec import (
    MIB,
    THUMB,
    bucket_dataset,
    kept,
    media,
    photo,
    raw_hit,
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


def as_planted(path: Path) -> tuple[int, int, int]:
    """What says a file was not written again: its size, inode and modification time."""
    stat = os.stat(path)
    return stat.st_size, stat.st_ino, stat.st_mtime_ns


@pytest.mark.parametrize('cut', [MIB, 2 * MIB], ids=['1mib', '2mib'])
def test_5_a_raw_file_cut_at_a_whole_mib_is_a_miss_answered_whole_and_replaced(regions_world, cut):
    """Test 5 (rule 5, rule 4, rule 8): a raw cache file planted cut short at exactly `cut` bytes, of an object a
    little longer: the next request asks the store for the length, answers the whole object as a miss, and the file
    is whole afterwards; the same sent with the cut file's own validators gets 200 with the whole object, not 304."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        data = raw_object(cut + 300)
        _, ids = await bucket_dataset(r, s, {KEY: data})
        sample = ids[KEY]

        await seams.plant(seams.RAW, sample, {}, data[:cut])
        answer = await media(r, sample)
        assert (answer.status_code, len(answer.content)) == (200, len(data)), answer.headers
        assert answer.content == data
        raw_miss(answer.headers, len(data))
        assert s.lengths.count(KEY) >= 1, 'the store was asked for the length'
        assert await kept(seams.RAW, sample, {}) == data
        assert seams.temporaries() == []

        planted = await seams.plant(seams.RAW, sample, {}, data[:cut])
        sent = FileResponse(os.fspath(planted), stat_result=os.stat(planted)).headers
        revalidated = {'If-None-Match': sent['etag'], 'If-Modified-Since': sent['last-modified']}
        answer = await media(r, sample, headers=revalidated)
        assert (answer.status_code, len(answer.content)) == (200, len(data)), answer.headers
        assert answer.content == data
        assert await kept(seams.RAW, sample, {}) == data

    regions_world(scenario)


def test_5_a_raw_file_of_exactly_1_mib_of_an_object_of_exactly_1_mib_is_served_as_it_is(regions_world):
    """Test 5 (rule 5, rule 8): a raw cache file planted at exactly 1 MiB, of an object exactly 1 MiB long: the store
    is asked for the length, and the file is served as it is, as a hit; nothing is read or written."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        data = raw_object(MIB)
        _, ids = await bucket_dataset(r, s, {KEY: data})
        sample = ids[KEY]
        planted = await seams.plant(seams.RAW, sample, {}, data)
        before = as_planted(planted)

        answer = await media(r, sample)
        assert (answer.status_code, answer.content == data) == (200, True), (answer.status_code, len(answer.content))
        raw_hit(answer.headers, MIB)
        assert s.lengths.count(KEY) >= 1, 'the store was asked for the length'
        assert s.reads_of(KEY) == []
        await seams.settled()
        assert as_planted(planted) == before and planted.read_bytes() == data
        assert seams.temporaries() == []

    regions_world(scenario)


@pytest.mark.parametrize('length', [MIB, MIB + 300], ids=['object-1mib', 'object-1mib-plus'])
@pytest.mark.parametrize('fault', [seams.LENGTH_SLOW, seams.LENGTH_5XX, seams.LENGTH_UNREACHABLE])
def test_5_a_1_mib_raw_file_whose_length_cannot_be_asked_is_served_as_it_is_and_nothing_is_written(
    regions_world,
    fault,
    length,
):
    """Test 5 (rule 5 (review 3), rule 8): a raw cache file planted at exactly 1 MiB, the store failing the length
    question (`fault`: no answer in time, a 5xx, unreachable), of an object of `length`: the file is served as it is,
    as a hit, and nothing is written (nor read for the object's bytes)."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        data = raw_object(length)
        _, ids = await bucket_dataset(r, s, {KEY: data})
        sample = ids[KEY]
        planted = await seams.plant(seams.RAW, sample, {}, data[:MIB])
        before = as_planted(planted)
        s.length_fault[KEY] = fault
        if fault == seams.LENGTH_SLOW:
            seams.length_limit(r.monkeypatch, 0.5)

        answer = await asyncio.wait_for(media(r, sample), 30)
        assert (answer.status_code, answer.content == data[:MIB]) == (200, True), answer.status_code
        raw_hit(answer.headers, MIB)
        assert s.lengths.count(KEY) >= 1, 'the store was asked for the length'
        assert s.reads_of(KEY) == []
        await seams.settled()
        assert as_planted(planted) == before and planted.read_bytes() == data[:MIB]
        assert seams.temporaries() == []

    regions_world(scenario)


def test_5_a_thumbnail_of_a_picture_whose_raw_file_is_cut_at_1_mib_is_the_right_picture(regions_world):
    """Test 5 (rule 5: "before the copy is ... handed to a renderer"): a thumbnail of a picture a little longer than
    1 MiB whose raw cache file is cut at exactly 1 MiB: the store is asked for the length, the thumbnail is the right
    picture, and the raw file is whole afterwards."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        data = photo(MIB + 300)
        _, ids = await bucket_dataset(r, s, {KEY: data})
        sample = ids[KEY]
        await seams.plant(seams.RAW, sample, THUMB, data[:MIB])

        answer = await media(r, sample, **THUMB)
        assert answer.status_code == 200, (answer.status_code, answer.text)
        thumbnail_headers(answer.headers, 'MISS')
        the_right_picture(answer.content)
        assert s.lengths.count(KEY) >= 1, 'the store was asked for the length'
        assert await kept(seams.RAW, sample, THUMB) == data

    regions_world(scenario)


def test_5_a_raw_file_of_another_size_is_served_as_it_is_without_the_question(regions_world):
    """Test 5 (rule 5's cost, a pin of today): a raw cache file of one byte less than 1 MiB, of a longer object, is
    served as it is, as a hit, without asking the store anything."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        data = raw_object(MIB + 300)
        _, ids = await bucket_dataset(r, s, {KEY: data})
        sample = ids[KEY]
        planted = await seams.plant(seams.RAW, sample, {}, data[: MIB - 1])

        answer = await media(r, sample)
        assert (answer.status_code, answer.content == data[: MIB - 1]) == (200, True), answer.status_code
        raw_hit(answer.headers, MIB - 1)
        assert (s.lengths, s.reads_of(KEY)) == ([], [])
        await seams.settled()
        assert planted.read_bytes() == data[: MIB - 1]

    regions_world(scenario)
