"""Validate the disposable database before collection or any test fixture can write."""

import asyncio
import functools
import os
import subprocess
import tempfile
from urllib.parse import unquote, urlsplit

import asyncpg
import pytest

from scripts.backend_test_shards import load_timings, parse_shard, split
from scripts.db_test_safety import UnsafeTestDatabase, endpoint, require_container, require_test_url

IDENTITY_SQL = 'SELECT system_identifier FROM pg_control_system()'
# Where the backend points in a unit-only run: a local port nothing listens on, so a connection fails at once.
UNIT_ONLY_DATABASE_URL = 'postgres://fridge-unit-tests:unused@127.0.0.1:1/no_database'
_patch = pytest.MonkeyPatch()
# Where the suite's job runners look for boundary files: an empty directory, so no region set loads by itself
# whether or not this checkout has fetched the file (docs/REGIONS.md). A test that wants a file puts one there.
_regions_dir = tempfile.TemporaryDirectory(prefix='fridge-test-regions-')
# (total, available) RAM of the machine every test's map re-fit and SDK image metrics run on (fixed_host_memory): 64 GB,
# 48 GB available. That leaves them 35 GB after the fifth they keep free, where the largest re-fit in the suite asks for
# about 1 GB. They are round figures of no particular machine: a test that needs others sets its own.
HOST_MEMORY = (64 * 1024**3, 48 * 1024**3)


async def dsn_identity(dsn):
    connection = await asyncpg.connect(
        dsn,
        timeout=5,
        server_settings={
            'default_transaction_read_only': 'on',
            'statement_timeout': '5000',
            'application_name': 'fridge-test-identity',
        },
    )
    try:
        return str(await connection.fetchval(IDENTITY_SQL))
    finally:
        await connection.close()


def pytest_sessionstart(session):
    _patch.setenv('FRIDGE_TEST_MODE', '1')
    _patch.setenv('FRIDGE_REGIONS_DIR', _regions_dir.name)
    dsn = os.getenv('FRIDGE_TEST_POSTGRES_DSN')
    container = os.getenv('FRIDGE_TEST_POSTGRES_CONTAINER')
    if not dsn and not container:
        # Unit-only runs need no PostgreSQL server, and must not reach one: the backend's default
        # DATABASE_URL is the local dev database (localhost:5432), as may be a DATABASE_URL in the shell.
        # Backend modules capture this at import time, so pin it before collection.
        _patch.setenv('DATABASE_URL', UNIT_ONLY_DATABASE_URL)
        return
    try:
        if not dsn or not container:
            raise UnsafeTestDatabase('supply both FRIDGE_TEST_POSTGRES_DSN and FRIDGE_TEST_POSTGRES_CONTAINER')
        endpoint(dsn)
        if 'DATABASE_URL' in os.environ:
            require_test_url(os.environ['DATABASE_URL'])
        identity = require_container(container)
        if os.getenv('FRIDGE_DB_CONTAINER'):
            require_container(os.environ['FRIDGE_DB_CONTAINER'], identity)
        user = unquote(urlsplit(dsn).username or 'freedomridge')
        result = subprocess.run(
            [
                'docker',
                'exec',
                '-e',
                'PGOPTIONS=-c default_transaction_read_only=on',
                '-e',
                'PGCONNECT_TIMEOUT=5',
                identity,
                'psql',
                '-X',
                '-h',
                '/var/run/postgresql',
                '-U',
                user,
                '-d',
                'postgres',
                '-Atq',
                '-v',
                'ON_ERROR_STOP=1',
                '-c',
                IDENTITY_SQL,
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        system_identifier = result.stdout.strip()
        if not system_identifier.isdigit() or system_identifier != asyncio.run(dsn_identity(dsn)):
            raise UnsafeTestDatabase('DSN and container resolve to different PostgreSQL servers')
        # Backend modules capture this at import time, so pin it before collection.
        _patch.setenv('DATABASE_URL', dsn)
    except UnsafeTestDatabase as error:
        pytest.exit(str(error), returncode=2)
    except Exception:
        # Connection errors can contain connection strings; do not expose credentials.
        pytest.exit('Unsafe test database target: could not verify PostgreSQL server identity', returncode=2)


_shard = None


def pytest_configure(config):
    # Read the shard once and take it out of the environment: a nested pytest run that a test starts must not
    # inherit it and deselect its own tests.
    global _shard
    _shard = os.getenv('FRIDGE_TEST_SHARD')
    _patch.delenv('FRIDGE_TEST_SHARD', raising=False)


def pytest_collection_modifyitems(config, items):
    """FRIDGE_TEST_SHARD=K/N keeps only shard K's test files (scripts/backend_test_shards.py)."""
    spec = _shard
    if not spec:
        return
    try:
        index, count = parse_shard(spec)
    except ValueError as error:
        pytest.exit(str(error), returncode=pytest.ExitCode.USAGE_ERROR)

    def file_of(item):
        return item.path.relative_to(config.rootpath).as_posix()

    shard = set(split([file_of(item) for item in items], count, load_timings())[index - 1])
    kept = [item for item in items if file_of(item) in shard]
    dropped = [item for item in items if file_of(item) not in shard]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
    items[:] = kept


def pytest_unconfigure(config):
    _patch.undo()
    _regions_dir.cleanup()


@pytest.fixture(scope='session', autouse=True)
def fixed_host_memory():
    """A map re-fit asks at its start how much memory the machine has available, and with too little it skips itself:
    its job still ends `succeeded`. The SDK's worker asks before each image of a run of image metrics, and with too
    little the image waits, then is left without numbers. A test of either would then fail, or pass without a re-fit or
    without a number, by what else the machine does. So both look-ups, `map_refit.host_memory` and
    `fridge.image_metrics_worker._host_memory`, answer HOST_MEMORY for the whole session.

    A test that wants another machine sets it with its own `monkeypatch`, which goes on top of this and comes off
    before it. This is a MonkeyPatch of its own, not that fixture: a test's `monkeypatch.undo()` leaves it in place."""
    from fridge import image_metrics_worker

    from backend import map_refit  # here: backend modules read DATABASE_URL as they load, after pytest_sessionstart

    def fixed(real):
        @functools.wraps(real)  # the real one stays within reach (inspect.unwrap)
        def host_memory():
            return HOST_MEMORY

        return host_memory

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(map_refit, 'host_memory', fixed(map_refit.host_memory))
        patch.setattr(image_metrics_worker, '_host_memory', fixed(image_metrics_worker._host_memory))
        yield
