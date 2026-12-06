"""A cache file is whole, or it is not there (contract g17), test 1: the client leaves. Written from the contract, not
from the code; the world, the objects and the client that leaves (`Visit`) are test_cache_file_spec.py's.

Test 1 stands on rules 1, 2 and 6 (and on 7: "with rule 1 no running process leaves" a temporary): when the client
leaves at any moment, afterwards the raw cache holds the whole object or no file, never another size, and no
temporary; every body storage gave is closed once; and the next request answers the whole object.

The moments a client leaves, each made from outside as uvicorn tells the app of a lost connection:
- STORAGE: before the first byte, while storage is still being asked for the object (the stand-in holds that read
  until the client has left). On the development path nothing cancels the request then: the route goes on, and its
  answer meets a client already gone (rule 1 (review 3) (b): the response is cancelled before it takes its first
  chunk). On the production path (FRIDGE_ENV=production) a guest's request is cancelled at once by the request limits
  (rule 1 (review 3) (a), "the production path's usual ending of an abandoned request"): the test lets storage answer
  only after the app has ended.
- HEADERS: before the first byte of the body, the status and headers received.
- FIRST_CHUNK: between two chunks, the first one received.
- STOPPED: between two chunks, the client having stopped reading after the first one (the server's write waits),
  and leaving once storage has given more of the object than the client took, so the answer's next chunk is on its
  way. The leave wakes the waiting receive first, then the waiting write, in uvicorn's order.
- LAST_CHUNK: after the last byte, before the answer's end.
Where exactly the app is when a leave reaches it is the server's scheduling, not the test's: every moment must leave
the whole file or none. After each, the garbage collector is run at once (it may run at any moment after a client
left; the fault was its order of freeing), and the test waits for cache_file_seams.settled before it reads the cache.

Sizes: SMALL (40,000 bytes: under the write buffer, committed empty by the fault), ONE_MIB_PLUS (1 MiB and 5,000:
committed cut at 1 MiB by it), TWO_MIB_PLUS (2 MiB and 5,000). Between two chunks needs an object of more than one.

What a test client cannot make, and is the builder's (tests 7 and 8): a leave that lands exactly while the answer
waits at its yield, with the answer left to the garbage collector inside a reference cycle (the fault itself: from
outside the app's own references free it in order, and the leave most often lands while the next chunk is read), and
the response cancelled exactly before it takes its first chunk (STORAGE on the development path comes near it: the
answer starts after the client left). So against today's code this test passes in nearly every run on the
development path; it guards every ending a client can make.
"""

import asyncio
import gc

import pytest

from backend.tests import cache_file_seams as seams
from backend.tests import test_cache_file_spec as spec
from backend.tests.test_access_rule_spec import ADMIN, GUEST
from backend.tests.test_cache_file_spec import MIB, Visit, bucket_dataset, kept, media, raw_object, world
from backend.tests.test_regions_spec import Regions

database = spec.database
regions_world = spec.regions_world
pytestmark = spec.pytestmark

KEY = 'photo.jpg'
SMALL, ONE_MIB_PLUS, TWO_MIB_PLUS = 40_000, MIB + 5_000, 2 * MIB + 5_000
STORAGE, HEADERS, FIRST_CHUNK, STOPPED, LAST_CHUNK = 'storage', 'headers', 'first-chunk', 'stopped', 'last-chunk'
DEVELOPMENT, PRODUCTION = 'development', 'production'

CASES = [
    (STORAGE, SMALL, DEVELOPMENT, ADMIN),
    (STORAGE, ONE_MIB_PLUS, DEVELOPMENT, ADMIN),
    (HEADERS, SMALL, DEVELOPMENT, ADMIN),
    (HEADERS, ONE_MIB_PLUS, DEVELOPMENT, ADMIN),
    (FIRST_CHUNK, ONE_MIB_PLUS, DEVELOPMENT, ADMIN),
    (FIRST_CHUNK, TWO_MIB_PLUS, DEVELOPMENT, ADMIN),
    (STOPPED, ONE_MIB_PLUS, DEVELOPMENT, ADMIN),
    (STOPPED, TWO_MIB_PLUS, DEVELOPMENT, ADMIN),
    (LAST_CHUNK, SMALL, DEVELOPMENT, ADMIN),
    (LAST_CHUNK, ONE_MIB_PLUS, DEVELOPMENT, ADMIN),
    (LAST_CHUNK, TWO_MIB_PLUS, DEVELOPMENT, ADMIN),
    (STORAGE, SMALL, PRODUCTION, GUEST),
    (STORAGE, ONE_MIB_PLUS, PRODUCTION, GUEST),
    (HEADERS, SMALL, PRODUCTION, GUEST),
    (HEADERS, ONE_MIB_PLUS, PRODUCTION, ADMIN),
    (FIRST_CHUNK, ONE_MIB_PLUS, PRODUCTION, GUEST),
    (LAST_CHUNK, SMALL, PRODUCTION, GUEST),
]


def case_id(moment: str, length: int, path: str, user: int) -> str:
    size = {SMALL: 'small', ONE_MIB_PLUS: '1mib-plus', TWO_MIB_PLUS: '2mib-plus'}[length]
    return f'{moment}-{size}-{path}-{"guest" if user == GUEST else "admin"}'


async def leaves(s: seams.Store, visit: Visit, moment: str, length: int, path: str) -> None:
    """The request made, its client leaving at `moment`."""
    if moment == STORAGE:
        held = s.hold(KEY)
        task = asyncio.create_task(visit.run())
        try:
            assert await asyncio.to_thread(held.reached.wait, 30), 'the read of the object never reached storage'
            visit.leave()
            if path == PRODUCTION:
                await task  # the guest's request is cancelled at the leave, storage still being asked
        finally:
            held.go.set()
        await task
        assert visit.status is None, 'nothing reached the client'
    elif moment == STOPPED:
        task = asyncio.create_task(visit.run())
        await asyncio.wait_for(visit.stopped.wait(), 30)
        taken = len(visit.body)
        assert 0 < taken < length, ('the client stopped reading after the first chunk', taken)
        assert await asyncio.to_thread(s.wait_given, KEY, taken + 1), 'storage never gave the next chunk'
        visit.leave()
        await task
        assert len(visit.body) == taken
    else:
        await visit.run()
        if moment == HEADERS:
            assert (visit.status, bytes(visit.body)) == (200, b''), 'the client left before the first byte'
        elif moment == FIRST_CHUNK:
            assert 0 < len(visit.body) < length, ('the client left between two chunks', len(visit.body))
        else:
            assert len(visit.body) == length and not visit.complete, 'the client left after the last byte'


@pytest.mark.parametrize(('moment', 'length', 'path', 'user'), CASES, ids=[case_id(*case) for case in CASES])
def test_1_a_client_that_leaves_leaves_the_whole_object_or_no_file(regions_world, moment, length, path, user):
    """Test 1 (rules 1, 2, 6, 7): the client leaves at `moment`; afterwards the raw cache holds the whole object or no
    file, and no temporary is left; each body storage gave was closed once; the next request answers the whole
    object."""

    async def scenario(r: Regions) -> None:
        s = world(r)
        if path == PRODUCTION:
            r.monkeypatch.setenv('FRIDGE_ENV', 'production')
        data = raw_object(length)
        dataset_id, ids = await bucket_dataset(r, s, {KEY: data})
        if user == GUEST:
            await r.share(dataset_id, GUEST, 'view')
        sample = ids[KEY]
        visit = Visit(
            r,
            sample,
            {},
            user=user,
            leave_when={
                HEADERS: lambda v: v.status is not None,
                FIRST_CHUNK: lambda v: len(v.body) > 0,
                LAST_CHUNK: lambda v: len(v.body) >= length,
            }.get(moment),
            stop_when=(lambda v: len(v.body) > 0) if moment == STOPPED else None,
        )

        await leaves(s, visit, moment, length, path)
        gc.collect()  # the collector may run at any moment after a client left: here, at once

        held = await kept(seams.RAW, sample, {})
        assert held is None or held == data, ('the raw cache holds another size', len(held or b''), length)
        assert seams.temporaries() == []
        reads = s.reads_of(KEY)
        assert reads and [read.closed for read in reads] == [1] * len(reads), [read.closed for read in reads]

        again = await media(r, sample)
        assert (again.status_code, again.content == data) == (200, True), (again.status_code, len(again.content))

    regions_world(scenario)
