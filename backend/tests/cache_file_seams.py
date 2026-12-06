"""What the spec tests of "a cache file is whole or absent" (contract g17, tests 1 to 6) need from the build that the
contract leaves to it. Written with those tests, before the code: THE BUILDER FILLS IN EVERY BODY THAT RAISES HERE,
keeping each name, signature and what its docstring promises; the tests themselves are not changed. Until a body is
filled in it raises NotImplementedError, and a test that needs it fails saying which.

What is here:
- where the media caches live for a test (`cache_roots`), and the paths of their files (`cache_file`);
- a stand-in object store for `s3://` samples (`store`, answering with a `Store`), whose answers a test can cut
  short, hold and count, and whose answer to rule 5's question of an object's length a test can make fail or never
  come; the server's time limit for that question (`length_limit`);
- planting a file in each cache the media routes read (`plant`) and a temporary beside one (`plant_temporary`),
  listing the temporaries on disk (`temporaries`);
- waiting until nothing the requests handed to the caches is still in hand (`settled`), so a test reads the caches
  after the work is done, never after a fixed sleep;
- running the caches' hourly pruning with a clock the test controls (`prune`).

`Store`, `Read` and `Hold` are written here in full: they are the record a test reads and the place the stand-in
reports to, not part of the build. Every knob is set through the test's `monkeypatch` (or undone otherwise when the
test ends), so it lasts for one test only. Paths and settings are read from the app as they are when a seam is
called, so a seam works in any world the test set up.
"""

import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import pytest

# The media caches `cache_file` and `plant` know.
RAW = 'raw'  # the raw S3 cache: a copy of each s3:// object read whole
CROP = 'crop'  # the crop cache: thumbnails and crops (a request with `w` or `crop`)
COMPOSITE = 'composite'  # the composite cache: overlays (a request with `overlay`)
MIRROR = 'mirror'  # a mirror's copies of its primary's answers

# The ways the stand-in fails rule 5's question of an object's length (`Store.length_fault`).
LENGTH_SLOW = 'slow'  # no answer until the test ends: the server's own time limit ends its wait
LENGTH_5XX = '5xx'  # storage answers its error 500
LENGTH_UNREACHABLE = 'unreachable'  # storage does not answer at all


def _todo(name: str) -> NotImplementedError:
    return NotImplementedError(
        f'cache_file_seams.{name} is not built yet: for the builder to fill in (see its docstring)',
    )


# --- The stand-in store's record ---


@dataclass
class Read:
    """One answer the stand-in gave to a read of an object's bytes (the whole object asked, as the media route's miss
    and the renderers' fetch ask it), kept up to date as its body is read and closed."""

    key: str
    given: int = 0  # how many bytes its body has given so far
    closed: int = 0  # how many times its body's close() was called


@dataclass
class Hold:
    """A read of an object's bytes held at the stand-in: `reached` is set when it gets there; it is answered once `go`
    is set."""

    reached: threading.Event = field(default_factory=threading.Event)
    go: threading.Event = field(default_factory=threading.Event)


@dataclass
class Store:
    """The stand-in object store `store` puts in place for one bucket: what it holds and how it misbehaves (the test
    sets these, and may change them between requests: the stand-in reads them at each ask), and what the server asked
    of it (the stand-in records these through the methods below, from any thread)."""

    bucket: str
    # Each object's bytes by its key.
    objects: dict[str, bytes] = field(default_factory=dict)
    # The datasets whose `s3://<bucket>/...` samples the stand-in serves; None: every dataset.
    datasets: Optional[set[int]] = None
    # Faults of a read of an object's bytes, by key (see `store`).
    ends_after: dict[str, int] = field(default_factory=dict)
    fails_after: dict[str, int] = field(default_factory=dict)
    no_length: set[str] = field(default_factory=set)
    # How rule 5's question of an object's length fails, by key: LENGTH_SLOW, LENGTH_5XX or LENGTH_UNREACHABLE.
    length_fault: dict[str, str] = field(default_factory=dict)
    # Reads of an object's bytes to hold, by key (`hold`); the stand-in takes each with `take_hold`.
    holds: dict[str, Hold] = field(default_factory=dict)
    # Every answer to a read of an object's bytes, in the order given.
    reads: list[Read] = field(default_factory=list)
    # The key of every question of an object's length alone (rule 5's), in the order asked.
    lengths: list[str] = field(default_factory=list)
    changed: threading.Condition = field(default_factory=threading.Condition, repr=False)

    # The test's side.

    def hold(self, key: str) -> Hold:
        """The next read of the object's bytes waits at the stand-in until the test sets the answer's `go`."""
        with self.changed:
            held = self.holds[key] = Hold()
        return held

    def reads_of(self, key: str) -> list[Read]:
        with self.changed:
            return [read for read in self.reads if read.key == key]

    def wait_given(self, key: str, count: int, seconds: float = 30.0) -> bool:
        """Blocks (call it in a thread) until a read of the object's bytes has given at least `count` bytes; False if
        that has not happened within `seconds`."""
        with self.changed:
            return self.changed.wait_for(
                lambda: any(read.key == key and read.given >= count for read in self.reads),
                timeout=seconds,
            )

    # The stand-in's side.

    def began(self, key: str) -> Read:
        """An answer to a read of the object's bytes is given: its record."""
        with self.changed:
            read = Read(key)
            self.reads.append(read)
            self.changed.notify_all()
        return read

    def gave(self, read: Read, count: int) -> None:
        """The answer's body gave `count` more bytes."""
        with self.changed:
            read.given += count
            self.changed.notify_all()

    def closed_body(self, read: Read) -> None:
        """The answer's body's close() was called."""
        with self.changed:
            read.closed += 1
            self.changed.notify_all()

    def asked_length(self, key: str) -> None:
        """Rule 5's question of the object's length reached the stand-in."""
        with self.changed:
            self.lengths.append(key)
            self.changed.notify_all()

    def take_hold(self, key: str) -> Optional[Hold]:
        """The hold the test put on the next read of the object's bytes, taken by that read (None: no hold)."""
        with self.changed:
            return self.holds.pop(key, None)


# --- Seams ---


def cache_roots(monkeypatch: pytest.MonkeyPatch, folder: Path) -> None:
    """From now until the test ends, every media cache the media routes read and write lives under `folder`, each in a
    folder of its own inside it (made when missing): the raw S3 cache (what S3_LOCAL_CACHE_PATH sets; a mirror's copies
    of its primary's answers sit in it too, as today), the crop cache (FRIDGE_CROP_CACHE_PATH) and the composite cache
    (FRIDGE_COMPOSITE_CACHE_PATH). The cache's budget is the app's as it is. Nothing a media route writes goes
    anywhere else, and nothing else changes."""
    from backend.tests import cache_file_stand_in

    cache_file_stand_in.set_cache_roots(monkeypatch, folder)


def store(monkeypatch: pytest.MonkeyPatch, bucket: str) -> Store:
    """From now until the test ends, a stand-in object store answers for `bucket`; returns its record, a new `Store`
    of that bucket, which the test fills and reads. How the stand-in answers, read from the record at each ask:

    - Which samples. Every sample whose path is `s3://<bucket>/<key>` in a dataset of `Store.datasets` (in any dataset
      while it is None) is read from the stand-in by every reader of the server (the media route, its thumbnails,
      crops and overlays, rule 5's question), as that dataset's storage would answer it, with the bucket routed as
      one of the dataset's storage configurations routes it. The routing of every other bucket, and of this one for a
      dataset not in `datasets`, is the app's own: so a mirror whose dataset is not in `datasets` cannot read the
      bucket itself and asks its primary. Nothing is fetched from anywhere else.
    - The objects. `Store.objects` holds each object's bytes by key. A key it does not hold answers as storage's "no
      such key" (a botocore ClientError, code NoSuchKey, HTTP status 404), to a read and to a question alike. An
      answer's content type is the key's by its suffix (mimetypes.guess_type), else application/octet-stream.
    - A read of an object's bytes (the whole object asked, as the media route's miss and the renderers' fetch ask
      it): its answer carries the object's length (ContentLength) as storage gives it with the headers, unless the key
      is in `Store.no_length`; its body gives the object's bytes in order, a read(amt) at most amt bytes and read()
      all that is left. The stand-in records each such answer: `Store.began(key)` when the answer is given (its
      `Read`), `Store.gave(read, n)` each time its body gives n > 0 bytes, `Store.closed_body(read)` each time its
      body's close() is called. A ranged read (Range) answers the bytes asked, with the object's length in its
      ContentRange, and is not a `Read`.
    - Faults of a read of an object's bytes. `Store.ends_after[key] = n`: the body gives the object's first n bytes
      (no read crosses n) and then answers b'' to every read, with no error, while the answer's length stays the whole
      object's: storage ending the body short, as a reader that does not check the length sees it; n = 0 is "a length
      and no bytes". `Store.fails_after[key] = n`: the body gives the first n bytes and the next read raises
      botocore.exceptions.IncompleteReadError(actual_bytes=n, expected_bytes=<the object's length>), as botocore's
      StreamingBody does when the stream ends before its length. `Store.no_length`: the answer carries no length (no
      ContentLength key at all) and the body gives the whole object.
    - Holds. A read of an object's bytes takes `Store.take_hold(key)` when it reaches the stand-in; given a `Hold`, it
      sets `reached` and waits, before anything of it is answered (its length, its first byte), until `go` is set or
      the test ends, then answers as above. Only the read that took the hold waits.
    - Rule 5's question. Each time the server asks the stand-in for an object's length alone, to compare it with a
      cached file (however the build asks it: a HEAD, a ranged read of a few bytes, an answer closed unread), the
      stand-in calls `Store.asked_length(key)` when the question reaches it, and answers with the object's length, or
      as `Store.length_fault[key]` says: LENGTH_SLOW, no answer until the test ends (the server's own limit for the
      question, `length_limit`, ends its wait); LENGTH_5XX, storage's error 500 (a botocore ClientError, code
      InternalError, HTTP status 500); LENGTH_UNREACHABLE, no answer at all (botocore EndpointConnectionError). A
      question is never a `Read`: it gives no bytes of the body to anyone.
    - A read or a question still waiting at the stand-in when the test ends is let go then, so nothing hangs."""
    from backend.tests import cache_file_stand_in

    return cache_file_stand_in.install_store(monkeypatch, bucket)


def length_limit(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """From now until the test ends, the server waits at most `seconds` for storage's answer to rule 5's question of an
    object's length (the question's own short limit, review 3); when no answer has come by then, the cached file is
    served as it is and nothing is written, as when the question fails."""
    from backend import main

    monkeypatch.setattr(main, '_LENGTH_QUESTION_SECONDS', seconds)


async def cache_file(
    kind: str,
    sample_id: int,
    params: dict[str, Any],
    media_type: str = 'image/jpeg',
) -> Path:
    """The path of the file the media cache `kind` holds, or would hold, for the answer to
    GET /api/samples/{sample_id}/media with the query `params` (exactly the query the test sends: {} for the sample's
    own file), as the media route finds it now, reading the sample as the route does (the app's database). It is
    answered whether or not the file exists. The kinds:

    - RAW: the raw S3 cache's copy of the s3:// object the request reads (the sample's field that params['field']
      names, `filepath` without one; for a thumbnail, crop or overlay request, the base image's object).
    - CROP: the crop cache's file of a thumbnail or crop request (params with `w` and/or `crop`).
    - COMPOSITE: the composite cache's file of an overlay request (params with `overlay`).
    - MIRROR: the mirror's copy of its primary's answer to that request (`sample_id` a sample of a mirror whose primary
      serves its images): the file it holds, when it holds one; else the path its writer would give the copy of a
      primary's answer of type `media_type`.

    `media_type` is read for MIRROR only."""
    from backend.tests import cache_file_stand_in

    return await cache_file_stand_in.cache_path(kind, sample_id, params, media_type)


async def plant(
    kind: str,
    sample_id: int,
    params: dict[str, Any],
    body: bytes,
    media_type: str = 'image/jpeg',
) -> Path:
    """The media cache `kind` holds `body` as its file for that answer (`cache_file`'s path, with the same arguments),
    as if its own writer had committed it earlier: whatever the file held before is replaced, its folders are made,
    and whatever the build keeps beside a committed file, if anything, is as for a committed one. Returns the file's
    path. Nothing else of the cache changes. `body` may be empty or cut short: planting is how a test puts a bad file
    in a cache, as the fault left them."""
    from backend.tests import cache_file_stand_in

    return await cache_file_stand_in.plant(kind, sample_id, params, body, media_type)


def plant_temporary(cached: Path, body: bytes) -> Path:
    """A temporary of the cache's own writer for the cache file `cached` (a path `cache_file` gave), holding `body`, as
    a writer that stopped before its end leaves one: where, and under the name, the build gives a temporary of that
    file, its modification time now. `cached` itself is not touched (it may or may not exist). Returns the temporary's
    path. The test may set its modification time with os.utime, to say when it was last written (rule 7: the pruning
    removes one last written more than an hour before)."""
    from backend.tests import cache_file_stand_in

    return cache_file_stand_in.plant_temporary(cached, body)


def temporaries() -> list[Path]:
    """Every temporary of the media caches' writers on disk now (a file a writer made and has not yet renamed into
    place or removed), in every cache under the folder `cache_roots` set, as a sorted list of paths: [] when there is
    none."""
    from backend.tests import cache_file_stand_in

    return cache_file_stand_in.temporaries()


async def settled(seconds: float = 30.0) -> None:
    """Returns once nothing the requests made so far handed to the media caches is still in hand: every copy into a
    cache begun as an answer streamed has ended (kept or dropped), every cache write handed off has finished (written
    or refused), and every read of storage a request began for an answer has ended, its body closed. Rule 1: this does
    not wait for the garbage collector, and does not depend on it having run or not; a test calls it right after a
    client has left. If that has not happened within `seconds`, raises AssertionError naming what is still in hand."""
    from backend.tests import cache_file_stand_in

    await cache_file_stand_in.settled(seconds)


def prune(now: float) -> None:
    """Runs the media caches' hourly pruning once (what the worker runs every hour: scripts/prune_cache.py over the
    caches, here over the caches `cache_roots` placed, with the app's budget), as if the wall clock read `now` (a
    time.time() value) for everything the pruning reads the time for, and returns when it is done. A temporary whose
    modification time is more than 3600 seconds before `now` is removed, and one less than 3600 seconds before is
    kept, as today (rule 7); a whole cache file is removed only as the budget asks, as today."""
    from backend.tests import cache_file_stand_in

    cache_file_stand_in.prune(now)
