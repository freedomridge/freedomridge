"""A cache file is whole, or it is not there (contract g17), test 6: temporaries. Written from the contract, not from
the code; the world and the objects are test_cache_file_spec.py's.

Test 6 stands on rule 7: a temporary left behind is never served (no cache path ends as one does), and the cache's
hourly pruning removes one older than an hour, as today. A temporary is planted as the cache's own writer leaves one
(cache_file_seams.plant_temporary), holding the first bytes of the object, as a copy cut off leaves it:
- beside the whole raw file of an object: the object is answered whole, from its file (a hit);
- named as a sample's key: a sample whose key is the temporary's path within its bucket's folder (so its raw cache
  path would be the temporary's, when temporaries sit beside the files they replace) is answered as storage answers
  that key (the store does not hold it: 404), never with the temporary's bytes;
- for a mirror's copy that is not there, and beside one that is: the whole answer, asked of the primary in the first
  case, the copy in the second, never the temporary's bytes (a mirror finds its copy by the file's name with any
  extension);
- pruned: kept by a pruning when written less than an hour before (3599 seconds), removed by one when written more
  than an hour before (3601 seconds); the whole file beside it is kept. The pruning runs with a clock the test
  controls (cache_file_seams.prune), the temporary's age set by its modification time.
"""

import os
import time

from backend.tests import cache_file_seams as seams
from backend.tests import test_cache_file_spec as spec
from backend.tests.test_cache_file_spec import (
    add_sample,
    bucket_dataset,
    kept,
    media,
    mirror_headers,
    mirrored,
    photo,
    raw_hit,
    raw_object,
    world,
)
from backend.tests.test_regions_spec import Regions

database = spec.database
regions_world = spec.regions_world
pytestmark = spec.pytestmark

KEY = 'photo.jpg'


def test_6_a_temporary_beside_a_raw_file_is_never_served_and_is_pruned_once_older_than_an_hour(regions_world):
    """Test 6 (rule 7): a temporary planted beside a raw cache file is not served (the object is answered whole from
    its file), nor served for a sample whose key names it; a pruning keeps it while it is younger than an hour and
    removes it once it is older, keeping the file beside it."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        data = raw_object(40_000)
        dataset_id, ids = await bucket_dataset(r, s, {KEY: data})
        sample = ids[KEY]
        first = await media(r, sample)
        assert (first.status_code, first.content == data) == (200, True)
        assert await kept(seams.RAW, sample, {}) == data
        cached = await seams.cache_file(seams.RAW, sample, {})
        temporary = seams.plant_temporary(cached, data[:1000])

        answer = await media(r, sample)
        assert (answer.status_code, answer.content == data) == (200, True), len(answer.content)
        raw_hit(answer.headers, len(data))

        within = os.path.relpath(temporary, cached.parent)
        named = within if not within.startswith('..') else temporary.name
        other = await add_sample(r, dataset_id, named.replace(os.sep, '/'))
        answer = await media(r, other)
        assert answer.content != data[:1000], 'a temporary was served as a cached file'
        assert answer.status_code == 404, (answer.status_code, answer.text)

        written = time.time() - 10
        os.utime(temporary, (written, written))
        seams.prune(written + 3599)
        assert temporary.exists(), 'a temporary younger than an hour is kept'
        seams.prune(written + 3601)
        assert not temporary.exists(), 'a temporary older than an hour is removed'
        assert cached.read_bytes() == data

    regions_world(scenario)


def test_6_a_temporary_in_a_mirrors_cache_with_no_copy_is_never_served(regions_world):
    """Test 6 (rule 7): a temporary planted for a mirror's copy that is not there is not served: the mirror asks its
    primary and answers the whole answer, as a miss, and keeps it whole."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        data = photo()
        _, copies = await mirrored(r, s, {KEY: data})
        sample = copies[KEY]
        cached = await seams.cache_file(seams.MIRROR, sample, {})
        assert not cached.exists()
        seams.plant_temporary(cached, data[:500])

        answer = await media(r, sample)
        assert (answer.status_code, answer.content == data) == (200, True), len(answer.content)
        mirror_headers(answer.headers, hit=False, thumbnail=False)
        assert len(s.reads_of(KEY)) == 1, 'asked of the primary'
        assert await kept(seams.MIRROR, sample, {}) == data

    regions_world(scenario)


def test_6_a_temporary_beside_a_mirrors_copy_is_never_served(regions_world):
    """Test 6 (rule 7): a temporary planted beside a mirror's whole copy is not served: the copy is (a hit)."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        data = photo()
        _, copies = await mirrored(r, s, {KEY: data})
        sample = copies[KEY]
        first = await media(r, sample)
        assert (first.status_code, first.content == data) == (200, True)
        assert await kept(seams.MIRROR, sample, {}) == data
        seams.plant_temporary(await seams.cache_file(seams.MIRROR, sample, {}), data[:500])

        answer = await media(r, sample)
        assert (answer.status_code, answer.content == data) == (200, True), len(answer.content)
        mirror_headers(answer.headers, hit=True, thumbnail=False)

    regions_world(scenario)
