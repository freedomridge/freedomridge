"""A sample's file, read as the media route reads it: the one place that decides which files the server may read and
how, for the media route (backend/main.py, serve_media) and for the jobs that read sample files themselves (the image
metrics job, backend/image_metrics.py).

- A local path is read only under the data root (FRIDGE_DATA_ROOT); a relative one is anchored to it.
- An s3:// path is read only from a bucket one of the dataset's storage configurations covers (storage.route_s3_bucket,
  the guard against making the server fetch another bucket with stored credentials), with that configuration's client.
- An http(s):// path is never fetched by the server.

Every refusal is a typed error (MediaReadError), and an S3 error keeps storage's own error code (StorageError), so a
caller can tell a missing object from a refused one from storage that does not answer. The media route turns these
into its HTTP answers (main.py's wrappers); a job counts them. Nothing here is bound to the API process: the database
is read through the `source` a caller passes (a job runner's pool), and a cache is used only where a caller passes one.
"""

import asyncio
import io
import mimetypes
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Optional, Protocol

from .storage import StorageRoute, backend_for_route, route_s3_bucket

DATA_ROOT = os.getenv('FRIDGE_DATA_ROOT', os.path.join(os.getcwd(), 'data'))


class MediaReadError(Exception):
    """A sample's file that is not read, and why."""


class NotAllowed(MediaReadError):
    """A path the server may not read: a local path outside the data root, or an s3:// bucket the dataset's storage
    configurations do not cover (the media route's 403). Nothing is fetched for it."""


class UnsafePath(MediaReadError):
    """An s3:// key or bucket that would climb out of the cache folder (`..`, a leading `/`, a NUL byte): the media
    route's 400."""


class MalformedPath(MediaReadError):
    """An s3:// path without a bucket or a key: the media route's 500."""


class RemotePath(MediaReadError):
    """An http(s):// path, which the server never fetches."""


class Missing(MediaReadError):
    """A local file that is not there."""


class NotConfigured(MediaReadError):
    """The storage configuration chosen for a bucket has no S3 client (deleted between the routing and the read)."""


class StorageError(MediaReadError, OSError):
    """An error from S3 for one object, with storage's own error code: `code` is the error code S3 answered
    (`NoSuchKey`, `AccessDenied`, `SlowDown`, ...), or None where no answer came (a connection error, a timeout);
    `status` its HTTP status, if any. An OSError too, as the S3 object reader always raised."""

    def __init__(
        self,
        message: str,
        code: Optional[str],
        status: Optional[int],
        bucket: str,
        key: str,
        answered: bool = True,
    ):
        super().__init__(message)
        self.code, self.status, self.bucket, self.key = code, status, bucket, key
        # Whether S3 answered with an error (a botocore ClientError), rather than not answering at all.
        self.answered = answered


# How a job counts a StorageError (contract g14, rule 2.3): the object is not there, a policy refused that one object,
# or storage as a whole is not answering as it should (connection errors, 5xx, throttling, credentials), which is
# tried again and fails the job only after the queue's limit.
MISSING_CODES = frozenset({'NoSuchKey', 'NotFound', '404'})
REFUSED_CODES = frozenset({'AccessDenied', '403'})
CREDENTIAL_CODES = frozenset(
    {
        'InvalidAccessKeyId',
        'SignatureDoesNotMatch',
        'ExpiredToken',
        'InvalidToken',
        'TokenRefreshRequired',
        'AccountProblem',
        'AuthorizationHeaderMalformed',
    },
)
THROTTLING_CODES = frozenset(
    {'SlowDown', 'Throttling', 'ThrottlingException', 'RequestLimitExceeded', 'ServiceUnavailable', '503'},
)


def storage_failure(error: StorageError) -> str:
    """'missing', 'refused' or 'storage' (storage as a whole) for an S3 error on one object."""
    code, status = error.code, error.status
    if code in CREDENTIAL_CODES or code in THROTTLING_CODES or not error.answered:
        return 'storage'
    if code in MISSING_CODES or status == 404:
        return 'missing'
    if code in REFUSED_CODES or status == 403:
        return 'refused'
    if status is not None and (status >= 500 or status == 429):
        return 'storage'
    return 'refused'  # another refusal of this one object (an archived object, say)


def storage_error(error: BaseException, bucket: str, key: str) -> StorageError:
    """`error`, raised by an S3 client reading s3://bucket/key, as a StorageError that keeps storage's code."""
    if isinstance(error, StorageError):
        return error
    response = getattr(error, 'response', None)
    code = status = None
    if isinstance(response, dict):
        code = response.get('Error', {}).get('Code') or None
        status = response.get('ResponseMetadata', {}).get('HTTPStatusCode')
    message = f"Couldn't read s3://{bucket}/{key}: {error}"
    return StorageError(message, code, status, bucket, key, answered=isinstance(response, dict))


# --- The path rules -------------------------------------------------------------------------------------------------


def parse_s3_path(s3_path: str) -> tuple[str, str]:
    """`s3://bucket/key/with/slashes` -> ('bucket', 'key/with/slashes')."""
    rest = s3_path[5:]  # strip "s3://"
    if '/' not in rest:
        return rest, ''
    bucket, key = rest.split('/', 1)
    return bucket, key


def validate_s3_key(key: str) -> None:
    """Refuse S3 keys that would escape the dataset-scoped cache folder `<cache>/{dataset_id}/{bucket}/{key}`: a
    `..` or `.` segment, a leading `/` or a NUL byte (UnsafePath)."""
    if not key:
        raise UnsafePath('Empty S3 key')
    if key.startswith('/') or '\x00' in key:
        raise UnsafePath(f'Unsafe S3 key: {key}')
    for segment in key.replace('\\', '/').split('/'):
        if segment in ('..', '.'):
            raise UnsafePath(f'Unsafe S3 key: {key}')


def validate_bucket(bucket: str) -> None:
    """Refuse bucket names that would escape the cache folder once part of its path (UnsafePath)."""
    if not bucket or bucket in ('..', '.') or '/' in bucket or '\\' in bucket or '\x00' in bucket:
        raise UnsafePath(f'Unsafe bucket name: {bucket}')


def resolve_local_path(path: str, data_root: Optional[str] = None) -> str:
    """The resolved absolute path of a local filepath, which must stay inside the data root (FRIDGE_DATA_ROOT, or
    `data_root`); else NotAllowed. A relative filepath is anchored to the data root, not the process's working folder
    (ingest tools store relative paths for portability); the containment check runs after the join and realpath, so
    `../` cannot climb out."""
    root = DATA_ROOT if data_root is None else data_root
    if not os.path.isabs(path):
        path = os.path.join(root, path)
    resolved = os.path.realpath(path)
    real_root = os.path.realpath(root)
    if resolved != real_root and not resolved.startswith(real_root + os.sep):
        raise NotAllowed('Local filepath is outside FRIDGE_DATA_ROOT')
    return resolved


@dataclass(frozen=True)
class LocalFile:
    path: str  # resolved, under the data root


@dataclass(frozen=True)
class S3Object:
    bucket: str
    key: str
    route: StorageRoute


@dataclass(frozen=True)
class Rules:
    """The functions the path rules and the reads are made with; each one not given is this module's (storage's
    routing, as imported here). The media route passes its own names for them (main.py), so what stands in for them
    in its tests stands in here too."""

    resolve: Optional[Callable[[str], str]] = None
    route: Optional[Callable[..., Awaitable[Optional[StorageRoute]]]] = None
    backend: Optional[Callable[..., Awaitable[Any]]] = None


DEFAULT_RULES = Rules()


async def locate(
    dataset_id: int,
    path: str,
    *,
    source: Any = None,
    rules: Rules = DEFAULT_RULES,
) -> LocalFile | S3Object:
    """Where a sample's file is, by the path rules, without reading it. `source` is the pool or connection the
    storage configurations are read from (the API's by default). Raises RemotePath, NotAllowed, MalformedPath or
    UnsafePath."""
    if path.startswith(('http://', 'https://')):
        raise RemotePath('The server never fetches an http(s):// path')
    if not path.startswith('s3://'):
        return LocalFile((rules.resolve or resolve_local_path)(path))
    bucket, key = parse_s3_path(path)
    if not bucket or not key:
        raise MalformedPath(f'Malformed s3 path: {path}')
    validate_s3_key(key)
    validate_bucket(bucket)
    route = await (rules.route or route_s3_bucket)(dataset_id, bucket, source)
    if route is None:
        raise NotAllowed('Bucket not authorized for this dataset')
    return S3Object(bucket, key, route)


# --- Reading --------------------------------------------------------------------------------------------------------


class S3Cache(Protocol):
    """Where a caller keeps S3 objects it has read (the API's media cache); a job passes none."""

    def read(self, dataset_id: int, bucket: str, key: str) -> Awaitable[Optional[bytes]]: ...

    def write(self, dataset_id: int, bucket: str, key: str, body: bytes) -> None: ...


async def s3_client(target: S3Object, source: Any = None, rules: Rules = DEFAULT_RULES) -> Any:
    """The S3 client of the storage configuration that serves `target` (NotConfigured if it has none)."""
    backend = await (rules.backend or backend_for_route)(target.route, source)
    client = None if backend is None else await backend.get_s3_client()
    if not client:
        raise NotConfigured('S3 backend not configured for this dataset')
    return client


def read_s3_object(client: Any, bucket: str, key: str) -> tuple[bytes, str, Optional[int]]:
    """An S3 object's bytes, content type and length as storage gave it with the answer (None where it gave none),
    blocking (run it in a thread); storage's errors as StorageError. The body is closed in every ending, a read that
    failed too. A body that ended short of the length without an error (a store that does not check it) gives fewer
    bytes than the length: the caller tells."""
    try:
        answer = client.get_object(Bucket=bucket, Key=key)
    except Exception as error:
        raise storage_error(error, bucket, key) from error
    try:
        body = answer['Body'].read()
    except Exception as error:
        raise storage_error(error, bucket, key) from error
    finally:
        close_s3_body(answer['Body'])
    length = answer.get('ContentLength')
    content_type = answer.get('ContentType') or mimetypes.guess_type(key)[0] or 'application/octet-stream'
    return body, content_type, None if length is None else int(length)


def open_s3_object(client: Any, bucket: str, key: str) -> tuple[Optional[int], Any]:
    """An S3 object's length, as storage gives it with the answer's headers (None where the answer has none: not
    known), and its body, not read yet; blocking (run it in a thread). Storage's errors as StorageError. Read the body
    with read_s3_body, or close it unread."""
    try:
        answer = client.get_object(Bucket=bucket, Key=key)
    except Exception as error:
        raise storage_error(error, bucket, key) from error
    length = answer.get('ContentLength')
    return (None if length is None else int(length)), answer['Body']


def read_s3_body(body: Any, bucket: str, key: str) -> bytes:
    """The whole body open_s3_object opened, blocking; storage's errors as StorageError. The caller closes the body
    (close_s3_body) when it lets the bytes go."""
    try:
        return body.read()
    except Exception as error:
        raise storage_error(error, bucket, key) from error


def close_s3_body(body: Any) -> None:
    """Close a body, read or not, once its bytes are let go; a read of it still going on in another thread is
    ended."""
    try:
        body.close()
    except Exception:  # closing what storage already closed
        pass


def read_local_file(path: str) -> bytes:
    """A local file's bytes, blocking; Missing if it is not there."""
    try:
        with open(path, 'rb') as file:
            return file.read()
    except FileNotFoundError:
        raise Missing('File not found on disk') from None


async def file_bytes(
    dataset_id: int,
    path: str,
    *,
    source: Any = None,
    rules: Rules = DEFAULT_RULES,
    cache: Optional[S3Cache] = None,
) -> tuple[bytes, str]:
    """The bytes of a sample's file and their content type, read by the path rules (locate). A local file that is
    not there is Missing; an S3 error is a StorageError with storage's code. `cache` is read before an S3 object is
    fetched and given what is fetched (the API's media cache; a job passes none)."""
    target = await locate(dataset_id, path, source=source, rules=rules)
    if isinstance(target, LocalFile):
        if not os.path.exists(target.path):
            raise Missing('File not found on disk')
        body = await asyncio.to_thread(read_local_file, target.path)
        return body, mimetypes.guess_type(target.path)[0] or 'application/octet-stream'
    if cache is not None:
        cached = await cache.read(dataset_id, target.bucket, target.key)
        if cached is not None:
            return cached, mimetypes.guess_type(target.key)[0] or 'application/octet-stream'
    client = await s3_client(target, source, rules)
    body, content_type, length = await asyncio.to_thread(read_s3_object, client, target.bucket, target.key)
    # A cache copy is kept only whole: where storage gave a length, the bytes read must be that many.
    if cache is not None and (length is None or len(body) == length):
        cache.write(dataset_id, target.bucket, target.key, body)
    return body, content_type


def once_a_bucket(rules: Rules = DEFAULT_RULES) -> Rules:
    """`rules` whose routing of a bucket (storage.route_s3_bucket: a read of the storage configurations) is made once
    for each bucket, for the many samples of one dataset located at once (an offer of image metrics, a worker's
    links)."""
    routes: dict[str, Optional[StorageRoute]] = {}

    async def route(dataset_id: int, bucket: str, source: Any = None) -> Optional[StorageRoute]:
        if bucket not in routes:
            routes[bucket] = await (rules.route or route_s3_bucket)(dataset_id, bucket, source)
        return routes[bucket]

    return Rules(resolve=rules.resolve, route=route, backend=rules.backend)


async def links(
    dataset_id: int,
    paths: dict[int, str],
    seconds: int,
    *,
    source: Any = None,
    rules: Rules = DEFAULT_RULES,
) -> dict[int, tuple[str, int]]:
    """A link for each sample's file (by sample id) that a compute worker may read without the server (contract
    g14b, 8.3), as (address, seconds to live), by the path rules (locate): an object whose storage can sign gets a
    link signed for its own bucket and key with the keys and region of the configuration that serves it, living at
    most `seconds` and never past those keys' expiry; a public bucket's object its plain address with `seconds`. The
    others are left out, to be read through the server: a local file, gcs, storage without S3, a path the rules
    refuse, and an object no link could be made for. The configurations are read once a bucket."""
    once = once_a_bucket(rules)
    signers: dict[StorageRoute, Any] = {}
    signing: list[tuple[int, Any, str, str]] = []
    for sample_id, path in paths.items():
        try:
            target = await locate(dataset_id, path, source=source, rules=once)
        except MediaReadError:
            continue
        if not isinstance(target, S3Object):
            continue
        if target.route not in signers:
            backend = await (rules.backend or backend_for_route)(target.route, source)
            get_signer = getattr(backend, 'get_signer', None)
            try:
                signers[target.route] = None if get_signer is None else await get_signer()
            except Exception:  # its client could not be made: its objects go through the server
                signers[target.route] = None
        if signers[target.route] is not None:
            signing.append((sample_id, signers[target.route], target.bucket, target.key))

    def sign() -> dict[int, tuple[str, int]]:
        made = {}
        for sample_id, signer, bucket, key in signing:
            try:
                link = signer.link(bucket, key, seconds)
            except Exception:  # the keys could not be had or refreshed: that sample goes through the server
                link = None
            if link is not None:
                made[sample_id] = link
        return made

    return await asyncio.to_thread(sign) if signing else {}


class S3ObjectFile(io.RawIOBase):
    """An S3 object as a seekable file read by byte ranges, so Pillow reads an image's header without the whole object
    (a PNG's header is in its first bytes; a TIFF's directory can be anywhere in the file). A storage error is a
    StorageError, an OSError that keeps storage's code."""

    def __init__(self, client, bucket: str, key: str):
        self.client, self.bucket, self.key = client, bucket, key
        self.position = 0
        self.size: int | None = None

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_END and self.size is None:
            raise io.UnsupportedOperation("The object's size isn't known yet")
        self.position = max(0, offset + (0, self.position, self.size or 0)[whence])
        return self.position

    def readinto(self, buffer) -> int:
        if not len(buffer) or (self.size is not None and self.position >= self.size):
            return 0
        try:
            answer = self.client.get_object(
                Bucket=self.bucket,
                Key=self.key,
                Range=f'bytes={self.position}-{self.position + len(buffer) - 1}',
            )
            self.size = int(answer['ContentRange'].rsplit('/', 1)[1])
            body = answer['Body']
            try:
                data = body.read(len(buffer))
            finally:
                body.close()
        except Exception as error:  # a storage error, or no byte range in the answer: the image isn't read
            raise storage_error(error, self.bucket, self.key) from error
        buffer[: len(data)] = data
        self.position += len(data)
        return len(data)
