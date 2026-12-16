import asyncio
import configparser
import fnmatch
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, Optional

if TYPE_CHECKING:
    from mypy_boto3_s3.client import S3Client

# Make boto3 optional - only needed for S3
try:
    import boto3
    from botocore.client import Config

    HAS_BOTO3 = True
except ImportError:
    HAS_BOTO3 = False
    boto3 = None  # type: ignore[assignment]  # sentinel when boto3 absent; S3 paths check storage_type first
    Config = None  # type: ignore[assignment,misc]  # same optional-dependency sentinel

# boto3.client() makes every client on boto3's one shared default session, which is not safe to use from two threads at
# once: two makings at the same moment each look for credentials (where none are configured, each waits out the
# machine's metadata service) and can each set up a default session of their own. Clients are made in worker threads,
# never on the event loop, so every making in the process takes this lock: one at a time, and the credentials looked up
# once. A client once made is safe to share between threads; botocore refreshes its credentials under a lock of its own.
_MAKING = threading.Lock()


def make_aws_client(*args: Any, **kwargs: Any) -> Any:
    """boto3.client(...), one making at a time in the process. Blocking (it can wait on the network for seconds to find
    credentials): run it in a worker thread, never on the event loop."""
    with _MAKING:
        return boto3.client(*args, **kwargs)


class StorageConfig:
    """Configuration for file storage (local or S3)"""

    def __init__(self):
        self.storage_type = os.getenv("STORAGE_TYPE", "local")  # 'local' or 's3'
        # The service behind the S3 interface ('s3', 'minio' or 'gcs', a configuration's storage_type): gcs gives no
        # links to compute workers (LinkSigner).
        self.service = 's3'
        self.local_data_root = os.getenv("FRIDGE_DATA_ROOT", os.path.join(os.getcwd(), "data"))

        # S3 Configuration
        self.s3_bucket = os.getenv("S3_BUCKET")
        self.s3_region = os.getenv("S3_REGION", "us-east-1")
        self.s3_access_key = os.getenv("S3_ACCESS_KEY_ID")
        self.s3_secret_key = os.getenv("S3_SECRET_ACCESS_KEY")
        self.s3_endpoint_url = os.getenv("S3_ENDPOINT_URL")  # For MinIO or custom S3

        # S3 Local Cache (hybrid mode)
        # If set, check this path for S3 files before falling back to S3
        # Example: /mnt/s3-cache or /Users/.../s3-mirror
        self.s3_local_cache_path = os.getenv("S3_LOCAL_CACHE_PATH")

        # Env-var configs always carry credentials (or use the ambient chain);
        # the "public bucket / anonymous" mode is only expressed via the DB.
        self.is_public_bucket = False

        # Try loading from INI file if environment vars not set
        if not self.s3_access_key:
            self._load_from_ini()

    @classmethod
    def from_db_row(cls, row: dict, decrypted_secret: Optional[str]) -> "StorageConfig":
        """
        Construct a config from a `storage_configs` row plus the already-decrypted
        secret. Does NOT read environment variables — these credentials are entirely
        DB-driven. Always represents an S3-style backend (only type the table stores).
        """
        c = cls.__new__(cls)
        c.storage_type = 's3'
        c.service = row.get('storage_type') or 's3'
        c.local_data_root = os.getenv("FRIDGE_DATA_ROOT", os.path.join(os.getcwd(), "data"))
        c.s3_bucket = row['bucket_name']
        c.s3_region = row.get('region') or 'us-east-1'
        c.s3_access_key = row.get('access_key_id')
        c.s3_secret_key = decrypted_secret or None
        c.s3_endpoint_url = row.get('endpoint_url')
        c.s3_local_cache_path = os.getenv("S3_LOCAL_CACHE_PATH")
        # When true, the serving client issues anonymous (unsigned) requests
        # instead of signing with (possibly absent) credentials.
        c.is_public_bucket = bool(row.get('is_public_bucket'))
        return c

    def _load_from_ini(self):
        """Load S3 credentials from ~/.aws/credentials or custom INI file"""
        ini_path = os.getenv("FRIDGE_CONFIG", str(Path.home() / ".aws" / "credentials"))

        if not os.path.exists(ini_path):
            return

        config = configparser.ConfigParser()
        config.read(ini_path)

        # Try 'fridge' section first, then 'default'
        section = 'fridge' if config.has_section('fridge') else 'default'

        if config.has_section(section):
            self.s3_access_key = config.get(section, 'aws_access_key_id', fallback=None)
            self.s3_secret_key = config.get(section, 'aws_secret_access_key', fallback=None)
            self.s3_region = config.get(section, 'region', fallback=self.s3_region)

            # Freedom Ridge-specific settings
            if config.has_option(section, 's3_bucket'):
                self.s3_bucket = config.get(section, 's3_bucket')
            if config.has_option(section, 's3_endpoint_url'):
                self.s3_endpoint_url = config.get(section, 's3_endpoint_url')


class LinkSigner:
    """Makes links to objects for compute workers (contract g14b, 8.3), with a configuration's keys and region: a GET
    signed with SigV4 for the object's own bucket and key, living the seconds asked and never past the keys' own
    expiry (a role's keys expire; static keys don't); for a public bucket, the object's plain address. Made in a
    worker thread (finding keys can wait on the network), once per configuration (StorageBackend.get_signer). A link is
    an address the caller hands on: it is never stored or logged."""

    def __init__(self, config: StorageConfig):
        from botocore import UNSIGNED

        self.public = bool(getattr(config, 'is_public_bucket', False))
        with _MAKING:  # one making at a time in the process, as make_aws_client
            session = boto3.session.Session(
                aws_access_key_id=None if self.public else config.s3_access_key,
                aws_secret_access_key=None if self.public else config.s3_secret_key,
                region_name=config.s3_region,
            )
            self.client = session.client(
                's3',
                endpoint_url=config.s3_endpoint_url,
                config=Config(signature_version=UNSIGNED if self.public else 's3v4'),
            )
            self.credentials = None if self.public else session.get_credentials()

    def link(self, bucket: str, key: str, seconds: int) -> Optional[tuple[str, int]]:
        """(the address, its seconds to live), blocking; None where no link can be made (no keys, or keys that
        expire within a second)."""
        if not self.public:
            if self.credentials is None:
                return None
            self.credentials.get_frozen_credentials()  # keys near their expiry are refreshed first
            # botocore keeps a role's expiry here; static keys have none.
            expiry = getattr(self.credentials, '_expiry_time', None)
            if expiry is not None:
                seconds = min(seconds, int((expiry - datetime.now(timezone.utc)).total_seconds()))
            if seconds < 1:
                return None
        url = self.client.generate_presigned_url(
            'get_object',
            Params={'Bucket': bucket, 'Key': key},
            ExpiresIn=seconds,
        )
        return url, seconds


class StorageBackend:
    """Unified interface for local and S3 storage"""

    def __init__(self, config: Optional[StorageConfig] = None):
        self.config = config or StorageConfig()
        self._s3_client: Optional["S3Client"] = None
        # The making of the S3 client while it runs: every request that needs the client meanwhile waits for it.
        self._making: Optional["asyncio.Task[S3Client]"] = None
        self._signer: Optional[LinkSigner] = None

    async def get_signer(self) -> Optional[LinkSigner]:
        """What makes links to this storage's objects for compute workers (LinkSigner), made the first time it is
        asked for, in a worker thread; None where workers read through the server instead: storage that isn't S3, and
        gcs."""
        if self.config.storage_type != 's3' or getattr(self.config, 'service', 's3') == 'gcs':
            return None
        if self._signer is None:
            self._signer = await asyncio.to_thread(LinkSigner, self.config)
        return self._signer

    async def get_s3_client(self) -> Optional["S3Client"]:
        """The S3 client (None for local storage), made the first time it is asked for.

        Making a client looks for credentials, which can wait on the network for seconds (with none configured, boto3
        asks the machine's metadata service and waits out its timeouts), so it is made in a worker thread, never on the
        event loop. Requests that ask while it is being made all wait for that one making; one that stops waiting (a
        time limit, a client that left) leaves it running for the others. A client made is kept, with credentials or
        without (a read with one without fails at once, with no request sent); only a making that raises is tried
        again, by the next request. Once made, the client is returned as it is, with no thread.
        """
        if self._s3_client is not None or self.config.storage_type != 's3':
            return self._s3_client
        making = self._making  # held here: it is cleared when the making ends
        if making is None:
            making = self._making = asyncio.create_task(self._make_s3_client())
            # When every waiter gave up before a making that raises ends, nothing else reads its error: it is read
            # here, so asyncio never logs it as never retrieved.
            making.add_done_callback(lambda done: done.cancelled() or done.exception())
        # Waiting does not cancel what is waited for: a waiter that is cancelled leaves the making to the others.
        await asyncio.wait([making])
        return making.result()

    async def _make_s3_client(self) -> "S3Client":
        try:
            client = await asyncio.to_thread(self._new_s3_client)
            self._s3_client = client
            return client
        finally:
            self._making = None

    def _new_s3_client(self) -> "S3Client":
        """A new S3 client, blocking (get_s3_client runs it in a worker thread).

        Tuned for serving lots of small images under concurrent load:
          - max_pool_connections=50: default is 10, which bottlenecks when a
            grid fires 100+ thumbnails in parallel.
          - connect_timeout=5 / read_timeout=30: bounds how long a hung S3
            response can pin a worker thread before failing fast.
        """
        base_cfg: dict[str, Any] = dict(max_pool_connections=50, connect_timeout=5, read_timeout=30)
        if getattr(self.config, 'is_public_bucket', False):
            # Public bucket → anonymous (unsigned) requests. Passing None
            # credentials instead would fall back to the ambient chain (env,
            # ~/.aws, EC2 instance role) and then either raise
            # NoCredentialsError or sign with the wrong identity — which is
            # exactly why public-bucket media used to 500. UNSIGNED makes the
            # GETs genuinely anonymous, matching what the connection test does.
            from botocore import UNSIGNED

            return make_aws_client(
                's3',
                region_name=self.config.s3_region,
                endpoint_url=self.config.s3_endpoint_url,
                config=Config(signature_version=UNSIGNED, **base_cfg),
            )
        else:
            return make_aws_client(
                's3',
                aws_access_key_id=self.config.s3_access_key,
                aws_secret_access_key=self.config.s3_secret_key,
                region_name=self.config.s3_region,
                endpoint_url=self.config.s3_endpoint_url,
                config=Config(**base_cfg),
            )

    def normalize_filepath(self, filepath: str) -> str:
        """
        Normalize filepath for storage in database.

        - Local files: Store as absolute paths
        - S3 files: Store as s3://bucket/key

        This allows mixing local and S3 files in same dataset.
        """
        if filepath.startswith('s3://'):
            return filepath
        elif filepath.startswith('http://') or filepath.startswith('https://'):
            # Convert HTTP S3 URL to s3:// format if possible
            if self.config.s3_bucket and self.config.s3_bucket in filepath:
                # Extract key from URL
                # Example: https://bucket.s3.amazonaws.com/path/to/file.jpg -> s3://bucket/path/to/file.jpg
                try:
                    from urllib.parse import urlparse

                    parsed = urlparse(filepath)
                    path = parsed.path.lstrip('/')
                    return f"s3://{self.config.s3_bucket}/{path}"
                except Exception:
                    return filepath
            return filepath
        else:
            # Local file - convert to absolute path
            if os.path.isabs(filepath):
                return filepath
            else:
                return os.path.join(self.config.local_data_root, filepath)


# Global instance
storage = StorageBackend()


# --- Per-dataset storage routing ---
#
# Which credentials serve s3://{bucket}/... for a dataset is decided on every request from the
# storage_configs table (a handful of rows), so a config added, changed, restricted or deleted through
# one backend worker applies on every worker at once. Only the S3 client is cached, one per config, and
# it is rebuilt when the row's updated_at changes (a trigger bumps it on every UPDATE).
#
# A config serves every dataset unless it is restricted; then it serves only the datasets listed in
# storage_config_datasets.


class StorageRoute(NamedTuple):
    """The credentials that serve a bucket for a dataset: a storage_configs row, or the env-var backend."""

    config_id: Optional[int]  # None: the env-var backend (`storage`)
    updated_at: Optional[datetime]


ENV_ROUTE = StorageRoute(None, None)

# config id -> (backend, the row's updated_at when it was built)
_backend_cache: dict[int, tuple[StorageBackend, datetime]] = {}

_ROUTE_SQL = """
    SELECT c.id, c.bucket_name, c.bucket_patterns, c.is_default, c.restricted, c.updated_at,
           c.id = (SELECT storage_config_id FROM datasets WHERE id = $1) AS assigned,
           s.dataset_id IS NOT NULL AS listed
    FROM storage_configs c
    LEFT JOIN storage_config_datasets s ON s.storage_config_id = c.id AND s.dataset_id = $1
"""


def _covers(row: Any, bucket: str) -> bool:
    return row['bucket_name'] == bucket or any(fnmatch.fnmatchcase(bucket, p) for p in row['bucket_patterns'] or [])


async def route_s3_bucket(dataset_id: int, bucket: str, source=None) -> Optional[StorageRoute]:
    """Which credentials serve s3://{bucket}/... for this dataset, or None when it may not read the bucket.

    This is the SSRF / confused-deputy guard as well as the router: a user who can set a sample's media
    path must not be able to make the server fetch an arbitrary bucket with stored credentials.

    Candidates are the configs that cover the bucket (its bucket_name, or a bucket_patterns glob) and
    that this dataset may use (unrestricted, or restricted with the dataset listed). The most specific
    wins: the dataset's own config (datasets.storage_config_id), then a restricted config listing it,
    then one serving every dataset; an exact bucket_name beats a pattern; then the oldest. With no
    candidate, the env-var backend serves its own bucket, but only to a dataset that has neither a
    config of its own nor a default config to fall back to. ``source`` is the pool or connection to read
    the configs from (the API's by default; a job runner passes its own).
    """
    from .database import db

    rows = await (source or db).fetch(_ROUTE_SQL, dataset_id)
    usable = [r for r in rows if _covers(r, bucket) and (not r['restricted'] or r['listed'])]
    if usable:
        best = min(usable, key=lambda r: (not r['assigned'], not r['restricted'], r['bucket_name'] != bucket, r['id']))
        return StorageRoute(best['id'], best['updated_at'])
    if any(r['assigned'] or r['is_default'] for r in rows):
        return None
    return ENV_ROUTE if storage.config.s3_bucket == bucket else None


async def backend_for_route(route: StorageRoute, source=None) -> Optional[StorageBackend]:
    """The StorageBackend for a route just chosen by route_s3_bucket (one cached S3 client per config,
    rebuilt when the row's updated_at changes), or None if the config was deleted in between. Concurrent
    first requests for a config get one backend, so its client is made once. ``source`` is as for
    route_s3_bucket."""
    if route.config_id is None:
        return storage
    cached = _backend_cache.get(route.config_id)
    if cached is not None and cached[1] == route.updated_at:
        return cached[0]

    # Avoid module-load-time circular import: db is a runtime singleton.
    from .crypto import decrypt_secret
    from .database import db

    row = await (source or db).fetchrow(
        """
        SELECT bucket_name, region, access_key_id, secret_access_key_encrypted, endpoint_url,
               is_public_bucket, storage_type, updated_at
        FROM storage_configs WHERE id = $1
        """,
        route.config_id,
    )
    if row is None:
        return None
    # Requests that all missed the cache read the row at once: the first back builds the backend, the others use it.
    cached = _backend_cache.get(route.config_id)
    if cached is not None and cached[1] == row['updated_at']:
        return cached[0]
    secret_enc = row['secret_access_key_encrypted']
    secret = decrypt_secret(secret_enc) if secret_enc else None
    backend = StorageBackend(config=StorageConfig.from_db_row(dict(row), secret))
    _backend_cache[route.config_id] = (backend, row['updated_at'])
    return backend
