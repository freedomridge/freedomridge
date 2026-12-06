"""A cache file is whole, or it is not there (contract g17), test 2: storage misbehaves. Written from the contract, not
from the code; the world and the objects are test_cache_file_spec.py's.

Test 2 stands on rule 2 (a copy is kept only when it is whole on disk: its size equal to the length storage gave, more
than none; where storage gave no length there is no copy, as today), rule 3 (an empty body is never written), rule 6
(a body that was opened is closed in every ending) and rule 8 (the request's own answer is as today). For each way
storage answers, the raw cache afterwards holds no file or the whole object, and no temporary; the body was closed
once; the answer is today's; and once storage answers whole again, the next request answers the whole object.

The ways, made by the stand-in store (cache_file_seams.store):
- `ends`: the body ends short with no error, its length the whole object's (a reader that does not check the length
  sees this); `ends` at 0 is "a length and no bytes". Today's answer: 200, a miss's headers with the whole object's
  Content-Length, and the bytes storage gave.
- `fails`: the body gives some bytes and then raises botocore's IncompleteReadError, as botocore's own body does when
  the stream ends before its length. Today's answer: the same, the bytes given (and the app ends with that error,
  which the server logs).
- `no-length`: the answer carries no length and the body is whole. Today's answer: 200, a miss's headers with no
  Content-Length, and the whole object, to its end.
"As today" is the status, the headers and the bytes a client receives (asked with test_cache_file_spec.Visit, the app
run as uvicorn runs it). Whether an answer shorter than its Content-Length ends with the app's last message or with
the app's error is not asked: a client sees the same either way (the server cannot end it as a whole answer).
"""

import pytest

from backend.tests import cache_file_seams as seams
from backend.tests import test_cache_file_spec as spec
from backend.tests.test_cache_file_spec import MIB, Visit, bucket_dataset, kept, media, raw_miss, raw_object, world
from backend.tests.test_regions_spec import Regions

database = spec.database
regions_world = spec.regions_world
pytestmark = spec.pytestmark

KEY = 'photo.jpg'
ENDS, FAILS, NO_LENGTH = 'ends', 'fails', 'no-length'

CASES = [
    pytest.param(ENDS, 40_000, 10_000, id='ends-short-small'),
    pytest.param(ENDS, 40_000, 0, id='a-length-and-no-bytes'),
    pytest.param(ENDS, MIB + 5_000, MIB, id='ends-at-1mib'),
    pytest.param(ENDS, 2 * MIB + 5_000, MIB + 100, id='ends-in-the-second-mib'),
    pytest.param(FAILS, 40_000, 10_000, id='fails-small'),
    pytest.param(FAILS, MIB + 5_000, MIB, id='fails-at-1mib'),
    pytest.param(NO_LENGTH, 40_000, None, id='no-length-small'),
    pytest.param(NO_LENGTH, MIB + 5_000, None, id='no-length-1mib-plus'),
]


@pytest.mark.parametrize(('way', 'length', 'given'), CASES)
def test_2_storage_that_misbehaves_leaves_no_file_or_the_whole_one_and_the_answer_is_as_today(
    regions_world,
    way,
    length,
    given,
):
    """Test 2 (rules 2, 3, 6, 8): storage answers the object `way`; the raw cache holds no file or the whole object and
    no temporary; the body was closed once; the request's own answer is today's; the next request, storage answering
    whole again, answers the whole object."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        data = raw_object(length)
        _, ids = await bucket_dataset(r, s, {KEY: data})
        sample = ids[KEY]
        if way == ENDS:
            s.ends_after[KEY] = given
        elif way == FAILS:
            s.fails_after[KEY] = given
        else:
            s.no_length.add(KEY)

        answer = await Visit(r, sample, {}).run()
        assert answer.status == 200, (answer.status, answer.error)
        raw_miss(answer.headers, None if way == NO_LENGTH else length)
        if way == NO_LENGTH:
            assert (bytes(answer.body) == data, answer.complete) == (True, True), len(answer.body)
        else:
            assert bytes(answer.body) == data[:given], len(answer.body)

        held = await kept(seams.RAW, sample, {})
        assert held is None or held == data, ('the raw cache holds another size', len(held or b''), length)
        assert seams.temporaries() == []
        [read] = s.reads_of(KEY)
        assert read.closed == 1, read

        s.ends_after.clear()
        s.fails_after.clear()
        s.no_length.clear()
        again = await media(r, sample)
        assert (again.status_code, again.content == data) == (200, True), (again.status_code, len(again.content))

    regions_world(scenario)
