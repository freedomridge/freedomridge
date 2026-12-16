"""What the spec tests of contract g21, "the API never waits on AWS on its event loop", stand on
(test_aws_off_the_loop_spec.py). Written from the contract, not from the code: nothing here names how the build gets a
client; the one seam of a making is `boto3.client`, which the contract names (every making in the API process calls
it), and everything else is what a client of the app sees.

- `sandbox`: no AWS setting of the machine is read (HOME and both AWS files are temporary and empty, every AWS_*
  variable and the app's own S3 settings are removed, the instance metadata lookup is off) and boto3's shared default
  session starts afresh.
- `S3` and `EC2`: stand-ins for the two services on 127.0.0.1, which record what they were asked and can hold an
  answer until the test lets it go.
- `Makings`: boto3.client wrapped. Each making is recorded (its service, what it was asked, the thread it ran on, when
  it began and ended, what it gave), a test can hold one until it lets it go (or the hold's own timer does), and every
  making can be slowed down. An EC2 making is pointed at the EC2 stand-in.
- `Sends`: every request botocore sends, with its thread. Any address but the stand-ins' is refused, never sent.
- `App`: the whole app on a database of its own, asked over HTTP in the test's own event loop, as an admin signed in
  with an API token.

No backend module is imported at this module's import: a test imports them inside the sandbox, so a run of these tests
alone first imports the backend (whose storage module reads its settings at import) with no AWS setting to read.
"""

import asyncio
import io
import itertools
import json
import mimetypes
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, unquote, urlparse

import numpy as np
from PIL import Image

# How long a held making, or a held answer of a stand-in, waits for the test before its own timer lets it go. On a
# build where the held thing holds the event loop, a test waits this long and then fails; elsewhere the test lets it go.
HOLD = 15.0
# The first making of requests sent together is held this long (its timer), so the others come while it is made.
SETTLE = 3.0
# The longest any one wait of a test lasts.
LIMIT = 60.0
MIB = 1024 * 1024
SECRET = 'g21-spec-stand-in-secret'
REGION = 'us-east-1'
ADMIN = 1
INFO = {'scale': '4x4', 'shape': [16, 4], 'dtype': 'float32', 'model': 'stand-in'}
LAUNCHER_ALLOWED = 'AWS would start this machine with these settings.'
# Every configuration id is new in the whole run, so nothing a build keeps for one test's configuration is ever met by
# another test's (each test has a database of its own, whose ids would start again at 1).
_CONFIG_IDS = itertools.count(2101)
_KEY_IDS = itertools.count(1)
_SANDBOXED = (
    'BOTO_CONFIG',
    'HTTP_PROXY',
    'HTTPS_PROXY',
    'http_proxy',
    'https_proxy',
    'ALL_PROXY',
    'all_proxy',
    'NO_PROXY',
    'no_proxy',
    'S3_ACCESS_KEY_ID',
    'S3_SECRET_ACCESS_KEY',
    'S3_BUCKET',
    'S3_REGION',
    'S3_ENDPOINT_URL',
    'S3_LOCAL_CACHE_PATH',
    'STORAGE_TYPE',
    'FRIDGE_CONFIG',
    'FRIDGE_ENV',
    'DEMO_MODE',
)


def sandbox(monkeypatch: Any, folder: Any) -> None:
    """For this test: no AWS setting of the machine can be read, and boto3's shared default session starts afresh."""
    for name in list(os.environ):
        if name.startswith('AWS_') or name in _SANDBOXED:
            monkeypatch.delenv(name, raising=False)
    home = folder / 'home'
    home.mkdir()
    config = folder / 'aws-config'
    credentials = folder / 'aws-credentials'
    config.write_text('')
    credentials.write_text('')
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('AWS_CONFIG_FILE', str(config))
    monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', str(credentials))
    monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')
    monkeypatch.setenv('FRIDGE_CONFIG', str(folder / 'no-fridge-config'))
    import boto3

    monkeypatch.setattr(boto3, 'DEFAULT_SESSION', None)


def key_id() -> str:
    """A new access key id, never used before in this run (a making is told apart by it)."""
    return f'AKIAG21SPEC{next(_KEY_IDS):09d}'


# --- Holds ---


class Hold:
    """Something held where it happens (a making, or an answer of a stand-in) until the test lets it go (`go`), or until
    `seconds` have passed: its own timer, so a test ends even where the held thing holds the event loop's thread."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self.reached = threading.Event()
        self.go = threading.Event()
        self.let_go_at: Optional[float] = None  # time.perf_counter() when it went on
        self.by_timer: Optional[bool] = None

    def wait(self) -> None:
        """Called by the held thing, on its own thread."""
        self.reached.set()
        self.by_timer = not self.go.wait(self.seconds)
        self.let_go_at = time.perf_counter()


# --- Stand-in services ---


@dataclass
class Asked:
    """A request a stand-in was sent."""

    method: str
    path: str
    headers: dict
    body: bytes
    at: float


class _HTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128  # many connections at once are taken, none refused


class Server:
    """A small HTTP server on 127.0.0.1 that answers by `answer(asked)` and records every request, from its own
    threads. A request a test holds (`hold`) waits there, before anything is answered, until the test lets it go."""

    def __init__(self, name: str, answer: Callable[[Asked], tuple]):
        self.answer = answer
        self.lock = threading.Lock()
        self.asked: list[Asked] = []
        self.waiting: list[tuple[Callable[[Asked], bool], Hold]] = []
        self.holds: list[Hold] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            disable_nagle_algorithm = True

            def log_message(self, *args: Any) -> None:
                pass

            def serve(self) -> None:
                length = int(self.headers.get('Content-Length') or 0)
                body = self.rfile.read(length) if length else b''
                headers = {name.lower(): value for name, value in self.headers.items()}
                asked = Asked(self.command, self.path, headers, body, time.perf_counter())
                hold = server.arrived(asked)
                if hold is not None:
                    hold.wait()
                status, extra, content = server.answer(asked)
                self.send_response(status)
                for name, value in extra.items():
                    self.send_header(name, value)
                self.send_header('Content-Length', str(len(content)))
                self.send_header('Connection', 'close')
                self.end_headers()
                if self.command != 'HEAD':
                    self.wfile.write(content)
                self.close_connection = True

            do_GET = do_PUT = do_POST = do_HEAD = serve

        self.httpd = _HTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.httpd.server_address[1]}'
        self.thread = threading.Thread(target=self.httpd.serve_forever, name=f'g21-stand-in-{name}', daemon=True)
        self.thread.start()

    def arrived(self, asked: Asked) -> Optional[Hold]:
        with self.lock:
            self.asked.append(asked)
            for index, (match, hold) in enumerate(self.waiting):
                if match(asked):
                    del self.waiting[index]
                    return hold
        return None

    def hold(self, match: Callable[[Asked], bool], seconds: float = HOLD) -> Hold:
        """The next request that `match`es waits at the stand-in until the test lets it go (or `seconds` pass)."""
        hold = Hold(seconds)
        with self.lock:
            self.waiting.append((match, hold))
            self.holds.append(hold)
        return hold

    def requests(self) -> list[Asked]:
        with self.lock:
            return list(self.asked)

    def let_go_all(self) -> None:
        with self.lock:
            holds = list(self.holds)
        for hold in holds:
            hold.go.set()

    def close(self) -> None:
        self.let_go_all()
        self.httpd.shutdown()
        self.httpd.server_close()


S3_XMLNS = 'http://s3.amazonaws.com/doc/2006-03-01/'


def _xml(status: int, body: str) -> tuple:
    return status, {'Content-Type': 'application/xml'}, ('<?xml version="1.0" encoding="UTF-8"?>' + body).encode()


class S3:
    """S3 for path-style requests (`/<bucket>/<key>`): objects by (bucket, key), ranged reads, a bucket's location
    and its listing, and the errors storage answers."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        self.denied: set[tuple[str, str]] = set()  # objects answered AccessDenied
        self.location_denied: set[str] = set()  # buckets whose location is answered AccessDenied
        self.missing_buckets: set[str] = set()  # buckets answered NoSuchBucket
        self.server = Server('s3', self.answer)
        self.url = self.server.url

    def put(self, bucket: str, key: str, data: bytes) -> None:
        self.objects[(bucket, key)] = data

    def of(self, bucket: str) -> list[Asked]:
        """The requests asked of `bucket`."""
        return [asked for asked in self.server.requests() if bucket_and_key(asked.path)[0] == bucket]

    @staticmethod
    def error(status: int, code: str, message: str) -> tuple:
        return _xml(status, f'<Error><Code>{code}</Code><Message>{message}</Message><RequestId>g21</RequestId></Error>')

    def answer(self, asked: Asked) -> tuple:
        bucket, key = bucket_and_key(asked.path)
        query = parse_qs(urlparse(asked.path).query, keep_blank_values=True)
        if bucket in self.missing_buckets:
            return self.error(404, 'NoSuchBucket', 'The specified bucket does not exist')
        if not key and 'location' in query:
            if bucket in self.location_denied:
                return self.error(403, 'AccessDenied', 'Access Denied')
            return _xml(200, f'<LocationConstraint xmlns="{S3_XMLNS}"></LocationConstraint>')
        if not key:
            keys = sorted(k for b, k in self.objects if b == bucket)[: int(query.get('max-keys', ['1000'])[0])]
            contents = ''.join(f'<Contents><Key>{k}</Key><Size>1</Size></Contents>' for k in keys)
            return _xml(
                200,
                f'<ListBucketResult xmlns="{S3_XMLNS}">'
                f'<Name>{bucket}</Name><Prefix></Prefix><KeyCount>{len(keys)}</KeyCount><MaxKeys>5</MaxKeys>'
                f'<IsTruncated>false</IsTruncated>{contents}</ListBucketResult>',
            )
        if (bucket, key) in self.denied:
            return self.error(403, 'AccessDenied', 'Access Denied')
        data = self.objects.get((bucket, key))
        if data is None:
            return self.error(404, 'NoSuchKey', 'The specified key does not exist.')
        headers = {'Content-Type': mimetypes.guess_type(key)[0] or 'application/octet-stream'}
        wanted = asked.headers.get('range')
        if wanted is None:
            return 200, headers, data
        first, _, last = wanted.removeprefix('bytes=').partition('-')
        start = int(first)
        end = min(int(last) if last else len(data) - 1, len(data) - 1)
        if start >= len(data):
            return self.error(416, 'InvalidRange', 'The requested range is not satisfiable')
        return 206, {**headers, 'Content-Range': f'bytes {start}-{end}/{len(data)}'}, data[start : end + 1]

    def close(self) -> None:
        self.server.close()


def bucket_and_key(path: str) -> tuple[str, str]:
    bucket, _, key = urlparse(path).path.lstrip('/').partition('/')
    return unquote(bucket), unquote(key)


class EC2:
    """EC2's query API for what the launcher's Check asks: an instance type's architectures, and a dry-run launch."""

    def __init__(self) -> None:
        self.architectures = {'r7g.2xlarge': ['arm64'], 'r7i.2xlarge': ['x86_64']}
        self.refuse: Optional[str] = None  # an error code a launch is answered with instead of DryRunOperation
        self.server = Server('ec2', self.answer)
        self.url = self.server.url

    @staticmethod
    def error(status: int, code: str, message: str) -> tuple:
        return _xml(
            status,
            f'<Response><Errors><Error><Code>{code}</Code><Message>{message}</Message></Error></Errors>'
            '<RequestID>g21</RequestID></Response>',
        )

    def answer(self, asked: Asked) -> tuple:
        form = parse_qs(asked.body.decode(), keep_blank_values=True)
        action = form.get('Action', [''])[0]
        if action == 'DescribeInstanceTypes':
            wanted = [values[0] for name, values in sorted(form.items()) if re.fullmatch(r'InstanceType\.\d+', name)]
            unknown = [name for name in wanted if name not in self.architectures]
            if unknown:
                message = f'The following supplied instance types do not exist: [{", ".join(unknown)}]'
                return self.error(400, 'InvalidInstanceType', message)
            items = ''.join(
                f'<item><instanceType>{name}</instanceType><processorInfo><supportedArchitectures>'
                + ''.join(f'<item>{arch}</item>' for arch in self.architectures[name])
                + '</supportedArchitectures></processorInfo></item>'
                for name in wanted
            )
            return _xml(
                200,
                '<DescribeInstanceTypesResponse xmlns="http://ec2.amazonaws.com/doc/2016-11-15/">'
                f'<requestId>g21</requestId><instanceTypeSet>{items}</instanceTypeSet></DescribeInstanceTypesResponse>',
            )
        if action == 'RunInstances':
            if self.refuse:
                return self.error(403, self.refuse, 'You are not authorized to perform this operation.')
            if form.get('DryRun') == ['true']:
                return self.error(412, 'DryRunOperation', 'Request would have succeeded, but DryRun flag is set.')
            return self.error(400, 'Unsupported', 'The stand-in starts no machine.')
        return self.error(400, 'InvalidAction', f'The stand-in does not answer {action!r}.')

    def close(self) -> None:
        self.server.close()


# --- The makings of clients, and the requests sent ---


@dataclass
class Making:
    """One call of boto3.client."""

    service: Optional[str]
    kwargs: dict  # what it was asked, as given
    thread: int
    thread_name: str
    began: float
    ended: Optional[float] = None
    client: Any = None
    error: Optional[BaseException] = None
    done: threading.Event = field(default_factory=threading.Event)

    @property
    def key_id(self) -> Optional[str]:
        return self.kwargs.get('aws_access_key_id')

    def __repr__(self) -> str:
        return f'<making of {self.service} key {self.key_id} on thread {self.thread_name}>'


class Makings:
    """boto3.client wrapped: every making recorded, one held where a test asks, every one slowed by `delay`."""

    def __init__(self, original: Callable[..., Any], ec2_url: str):
        self.original, self.ec2_url = original, ec2_url
        self.lock = threading.Lock()
        self.all: list[Making] = []
        self.waiting: list[tuple[Optional[str], Optional[str], Hold]] = []
        self.holds: list[Hold] = []
        self.delay = 0.0  # seconds every making takes besides its own, inside the call

    def hold(self, seconds: float = HOLD, *, service: Optional[str] = None, key_id: Optional[str] = None) -> Hold:
        """The next making of `service` (any, if None) with access key `key_id` (any, if None) waits until the test
        lets it go, or until `seconds` pass."""
        hold = Hold(seconds)
        with self.lock:
            self.waiting.append((service, key_id, hold))
            self.holds.append(hold)
        return hold

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        service = args[0] if args else kwargs.get('service_name')
        making = Making(
            service,
            dict(kwargs),
            threading.get_ident(),
            threading.current_thread().name,
            time.perf_counter(),
        )
        hold = None
        with self.lock:
            self.all.append(making)
            for index, (wanted_service, wanted_key, waiting) in enumerate(self.waiting):
                if wanted_service in (None, service) and wanted_key in (None, making.key_id):
                    hold = waiting
                    del self.waiting[index]
                    break
        try:
            if hold is not None:
                hold.wait()
            if self.delay:
                time.sleep(self.delay)
            if service == 'ec2' and not kwargs.get('endpoint_url'):
                kwargs = {**kwargs, 'endpoint_url': self.ec2_url}  # EC2 is the stand-in's, never AWS
            making.client = self.original(*args, **kwargs)
            return making.client
        except BaseException as error:
            making.error = error
            raise
        finally:
            making.ended = time.perf_counter()
            making.done.set()

    def of(self, *, service: Optional[str] = None, key_id: Optional[str] = None) -> list[Making]:
        with self.lock:
            return [m for m in self.all if service in (None, m.service) and key_id in (None, m.key_id)]

    def since(self, mark: int) -> list[Making]:
        with self.lock:
            return list(self.all[mark:])

    def count(self) -> int:
        with self.lock:
            return len(self.all)

    def let_go_all(self) -> None:
        with self.lock:
            holds = list(self.holds)
        for hold in holds:
            hold.go.set()


@dataclass
class Sent:
    thread: int
    thread_name: str
    method: str
    url: str


class Refused(Exception):
    """A request to an address that is not a stand-in's: refused, never sent."""


class Sends:
    """Every request botocore sends (metadata lookups and calls alike), with the thread that sent it."""

    def __init__(self, allowed: tuple[str, ...]):
        self.allowed = allowed
        self.lock = threading.Lock()
        self.all: list[Sent] = []
        self.refused: list[str] = []

    def install(self, monkeypatch: Any) -> None:
        from botocore.httpsession import URLLib3Session

        original = URLLib3Session.send
        sends = self

        def send(session: Any, request: Any) -> Any:
            sent = Sent(threading.get_ident(), threading.current_thread().name, request.method, request.url)
            allowed = request.url.startswith(sends.allowed)
            with sends.lock:
                sends.all.append(sent)
                if not allowed:
                    sends.refused.append(request.url)
            if not allowed:
                raise Refused(request.url)
            return original(session, request)

        monkeypatch.setattr(URLLib3Session, 'send', send)

    def to(self, *urls: str) -> list[Sent]:
        with self.lock:
            return [sent for sent in self.all if sent.url.startswith(urls)]


@dataclass
class Aws:
    """The stand-ins and the recorders of one test."""

    s3: S3
    ec2: EC2
    makings: Makings
    sends: Sends

    def let_go_all(self) -> None:
        self.makings.let_go_all()
        self.s3.server.let_go_all()
        self.ec2.server.let_go_all()


def stand_ins(monkeypatch: Any) -> Aws:
    """The stand-ins, boto3.client recorded, and botocore's sends recorded and kept to the stand-ins."""
    import boto3

    s3, ec2 = S3(), EC2()
    makings = Makings(boto3.client, ec2.url)
    monkeypatch.setattr(boto3, 'client', makings)
    sends = Sends((s3.url, ec2.url))
    sends.install(monkeypatch)
    return Aws(s3, ec2, makings, sends)


# --- The app ---


class App:
    """The whole app on a database of its own, asked over HTTP (httpx's ASGI transport, in the test's own event loop),
    signed in as an admin with an API token; one dataset of its own."""

    def __init__(self, database: Any, client: Any, aws: Aws):
        self.database, self.client, self.aws = database, client, aws
        self.token = ''
        self.dataset_id = 0
        self.tasks: list[asyncio.Future] = []

    async def start(self) -> None:
        from backend.crypto import hash_token

        # schema.sql seeds the admin as user 1, who must change the password before using the API.
        await self.database.execute(
            "INSERT INTO users (id, username, role) VALUES ($1, 'g21-admin', 'admin') "
            'ON CONFLICT (id) DO UPDATE SET role = EXCLUDED.role, must_change_password = FALSE',
            ADMIN,
        )
        self.token = secrets.token_urlsafe(32)
        await self.database.execute(
            "INSERT INTO api_tokens (user_id, token, name) VALUES ($1, $2, 'g21-spec')",
            ADMIN,
            hash_token(self.token),
        )
        made = await self.post('/api/datasets', {'name': 'aws-off-the-loop'})
        assert made.status_code == 200, made.text
        self.dataset_id = int(made.json()['id'])

    async def call(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = {'Authorization': f'Bearer {self.token}'}
        return await self.client.request(method, path, headers=headers, **kwargs)

    async def get(self, path: str, **params: Any) -> Any:
        return await self.call('GET', path, params=params)

    async def post(self, path: str, body: Any = None) -> Any:
        return await self.call('POST', path, json=body)

    async def media(self, sample_id: int, **params: Any) -> Any:
        """GET /api/samples/{sample_id}/media with `params`."""
        return await self.get(f'/api/samples/{sample_id}/media', **params)

    async def record(self) -> Any:
        """A request that needs no AWS: the dataset's record."""
        return await self.get(f'/api/datasets/{self.dataset_id}')

    async def samples(self, paths: list[str], metadata: Optional[list[dict]] = None) -> list[int]:
        """A sample in the dataset for each path; their ids, in order."""
        sent = [{'filepath': path, 'metadata': (metadata or [{}] * len(paths))[i]} for i, path in enumerate(paths)]
        added = await self.post(f'/api/datasets/{self.dataset_id}/samples', {'samples': sent})
        assert added.status_code == 200, added.text
        return [int(sample_id) for sample_id in added.json()['ids']]

    async def config(
        self,
        bucket: str,
        *,
        key: Optional[str] = None,
        secret: Optional[str] = SECRET,
        public: bool = False,
    ) -> int:
        """A storage configuration's row serving `bucket` to every dataset, on the S3 stand-in: with the access key
        `key` and its secret (none without a key; a key with `secret` None has no secret), or public. Its id."""
        from backend.crypto import encrypt_secret

        config_id = next(_CONFIG_IDS)
        await self.database.execute(
            'INSERT INTO storage_configs (id, name, bucket_name, region, access_key_id, secret_access_key_encrypted, '
            'endpoint_url, is_public_bucket) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)',
            config_id,
            f'g21-{config_id}',
            bucket,
            REGION,
            key,
            encrypt_secret(secret) if key and secret else None,
            self.aws.s3.url,
            public,
        )
        return config_id

    async def changed(self, *config_ids: int) -> None:
        """The configurations' rows change (their updated_at with them): each is a configuration as it stands anew."""
        await self.database.execute('UPDATE storage_configs SET region = region WHERE id = ANY($1::int[])', config_ids)

    async def launcher(self, *, key: Optional[str], region: str = REGION, instance_type: str = 'r7g.2xlarge') -> None:
        """The launcher's saved settings: the region, the instance type, and the access key `key` with its secret
        (None: the server's own credentials)."""
        from backend.crypto import encrypt_secret

        await self.database.execute(
            'UPDATE compute_launcher SET region = $1, instance_type = $2, access_key_id = $3, '
            'secret_access_key_encrypted = $4',
            region,
            instance_type,
            key,
            encrypt_secret(SECRET) if key else None,
        )

    def spawn(self, coroutine: Any) -> asyncio.Future:
        """A request sent now, answered in the background."""
        task = asyncio.ensure_future(coroutine)
        self.tasks.append(task)
        return task

    async def answer(self, task: asyncio.Future) -> Any:
        return await asyncio.wait_for(task, LIMIT)

    async def together(self, *coroutines: Any) -> list[Any]:
        """Requests sent at the same moment; their answers, in order."""
        return list(await asyncio.wait_for(asyncio.gather(*coroutines), LIMIT))

    async def while_held(self, hold: Hold, request: Callable[[], Any]) -> tuple[Any, float]:
        """Once `hold` is reached (waited for off the loop), `request()` is sent: its answer and when it came. Where the
        held thing holds the event loop's thread, this goes on only after it was let go."""
        reached = await asyncio.to_thread(hold.reached.wait, LIMIT)
        assert reached, 'nothing was held: the request never reached what the test holds'
        answered = await asyncio.wait_for(request(), LIMIT)
        return answered, time.perf_counter()

    async def end(self) -> None:
        """Lets go of everything held, and ends every request still in the background."""
        self.aws.let_go_all()
        for task in self.tasks:
            if not task.done():
                task.cancel()
        if self.tasks:
            await asyncio.wait(self.tasks, timeout=LIMIT)


# --- What the tests compare ---


def client_settings(making: Making) -> dict:
    """What a client was made with, as the effect of its arguments (a setting not given is botocore's default)."""
    from botocore import UNSIGNED
    from botocore.config import Config

    config = making.kwargs.get('config') or Config()
    retries = dict(config.retries or {})  # botocore turns max_attempts (retries) into total_max_attempts (attempts)
    attempts = retries.get('total_max_attempts', retries['max_attempts'] + 1 if 'max_attempts' in retries else None)
    return {
        'service': making.service,
        'region': making.kwargs.get('region_name'),
        'endpoint': making.kwargs.get('endpoint_url'),
        'key': making.kwargs.get('aws_access_key_id'),
        'secret': making.kwargs.get('aws_secret_access_key'),
        'unsigned': config.signature_version is UNSIGNED,
        'pool': config.max_pool_connections,
        'connect_timeout': config.connect_timeout,
        'read_timeout': config.read_timeout,
        'attempts': attempts,
    }


def unhandled(response: Any) -> str:
    """An unhandled error's answer (500), as the app gives one outside production: its detail, without its error id."""
    assert response.status_code == 500, (response.status_code, response.text)
    return re.sub(r' \[error_id=[0-9a-f]+\]$', '', response.json()['detail'])


def overlapping(makings: list[Making]) -> list[tuple[Making, Making]]:
    """The pairs of makings that ran at the same time (one began before the other ended)."""
    ordered = sorted(makings, key=lambda m: m.began)
    return [(a, b) for i, a in enumerate(ordered) for b in ordered[i + 1 :] if b.began < (a.ended or float('inf'))]


def jpeg(size: tuple[int, int] = (600, 300), colour: tuple[int, int, int] = (40, 120, 200)) -> bytes:
    """A picture of one colour; its thumbnail (w=256, the smallest width the media route makes) is 256 x 128."""
    buffer = io.BytesIO()
    Image.new('RGB', size, colour).save(buffer, format='JPEG', quality=90)
    return buffer.getvalue()


def png16(size: tuple[int, int] = (40, 20)) -> bytes:
    """A 16-bit grey PNG (its full view is converted, after its header is read)."""
    values = (np.arange(size[0] * size[1], dtype=np.uint16) * 7).reshape(size[1], size[0])
    buffer = io.BytesIO()
    Image.fromarray(values).save(buffer, format='PNG')
    return buffer.getvalue()


def heatmap(size: tuple[int, int] = (600, 300)) -> bytes:
    buffer = io.BytesIO()
    Image.new('L', size, 200).save(buffer, format='PNG')
    return buffer.getvalue()


def whole_mib() -> bytes:
    """An object of exactly 1 MiB, a JPEG by its first bytes: a cached copy of this size has its length asked."""
    return (b'\xff\xd8\xff\xe0' + bytes(range(256)) * (MIB // 256))[:MIB]


def info(**changes: Any) -> bytes:
    return json.dumps({**INFO, **changes}).encode()


def picture_size(body: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(body)) as image:
        return image.size
