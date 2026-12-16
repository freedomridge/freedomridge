"""The API never waits on AWS on its event loop (contract g21): its spec tests 1 to 5, written from the contract by a
writer who has not seen the build. Test 6 is the builder's evidence.

The world (aws_off_the_loop_spec_helpers.py). Every test runs in a sandbox in which no AWS setting of the machine is
read and nothing reaches AWS: S3 and EC2 are stand-ins on 127.0.0.1, and every request botocore sends to another
address is refused (the test then ends with an error). The app runs whole on a database of its own, asked over HTTP in
the test's own event loop as an admin; a storage configuration is a `storage_configs` row on the S3 stand-in. The one
seam of a making is `boto3.client`, which the contract names: a stand-in wraps it, records each making (the thread it
ran on, when it began and ended, what it was asked and gave) and can hold one until the test lets it go. Beyond that
the tests read only what a client of the app sees: what a route answers and when, and what the stand-ins were sent.

How the contract is read here:
- "The event loop's thread" is the thread the test's event loop runs on (the app runs in it, as in a worker process).
- A held making, or a held answer of the S3 stand-in, also has its own timer (HOLD seconds): where it holds the event
  loop's thread, nothing of the test can run until the timer lets it go, so such a test ends, and fails, by an
  assertion on the order of things. Where it does not, the test lets it go itself once it has seen what it waits for.
- "The same configuration" is a configuration's row as it stands (its id and updated_at); "ten at once on a new
  process" is ten first requests sent together with no client made yet for that configuration. Every configuration id
  is new in the whole run, so nothing kept for one test's configuration can serve another test.
- "One making" is one call of boto3.client for that configuration's key; "never overlap" is that no making began before
  another had ended.
- Requests sent together are full views of S3 objects never read before (no cached copy, and no bound on renders in
  their way), so each of them needs the configuration's client.
- "Today's answers" (test 4) are the status and the body a client receives, read on the code before this piece.
"""

import asyncio
import json
import os
import threading
import time

import pytest
from botocore.exceptions import PartialCredentialsError

from backend.tests import aws_off_the_loop_spec_helpers as spec
from backend.tests import test_upgrade_paths
from backend.tests.aws_off_the_loop_spec_helpers import LIMIT, REGION, SECRET, SETTLE

database = test_upgrade_paths.database
pytestmark = pytest.mark.skipif(
    not (os.getenv('FRIDGE_TEST_POSTGRES_DSN') and os.getenv('FRIDGE_TEST_POSTGRES_CONTAINER')),
    reason='Requires disposable PostgreSQL',
)

IMMUTABLE = 'private, max-age=31536000, immutable'
FULL = 'private, max-age=3600'
# The answer to a request whose client raised as it was made: an unhandled error, today's 500.
KEY_WITHOUT_SECRET = (
    f"PartialCredentialsError: {PartialCredentialsError(provider='explicit', cred_var='aws_secret_access_key')}"
)


@pytest.fixture
def aws(monkeypatch, tmp_path):
    """The sandbox, the stand-ins and the recorders of one test. Nothing may have been sent to another address."""
    spec.sandbox(monkeypatch, tmp_path)
    stand_ins = spec.stand_ins(monkeypatch)
    try:
        yield stand_ins
    finally:
        stand_ins.let_go_all()
        stand_ins.s3.close()
        stand_ins.ec2.close()
    assert stand_ins.sends.refused == [], f'requests to an address that is not a stand-in: {stand_ins.sends.refused}'


@pytest.fixture
def world(aws, database, monkeypatch, tmp_path):
    """world(scenario): runs `await scenario(app)` in a new event loop, the app on a database of its own (spec.App).
    The backend's caches of clients start empty."""
    make = database[0]

    def run(scenario):
        from unittest.mock import AsyncMock
        from urllib.parse import urlparse

        import asyncpg
        import httpx

        from backend import database as database_module
        from backend import main, storage
        from backend.database import PLANNING, Database, init_connection
        from backend.routers import datasets
        from backend.tests import cache_file_seams as seams

        name = make((test_upgrade_paths.ROOT / 'backend/db/schema.sql').read_text())
        url = urlparse(os.environ['FRIDGE_TEST_POSTGRES_DSN'])._replace(path=f'/{name}').geturl()
        monkeypatch.setattr(database_module, 'DATABASE_URL', url)
        monkeypatch.setenv('DATABASE_URL', url)
        monkeypatch.setattr(datasets, '_array_columns_cache', None)
        monkeypatch.setattr(datasets, 'require_free_space', AsyncMock())
        monkeypatch.setattr(datasets, 'validate_embedding_dims', AsyncMock())
        monkeypatch.setattr(storage, '_backend_cache', {})
        monkeypatch.setattr(storage.storage.config, 's3_bucket', None)
        seams.cache_roots(monkeypatch, tmp_path / 'caches')

        async def body():
            pool = await asyncpg.create_pool(
                url,
                min_size=1,
                max_size=8,
                init=init_connection,
                server_settings={'statement_timeout': '30000', **PLANNING},
            )
            monkeypatch.setattr(database_module.db, 'pool', pool)
            database_ = Database()
            database_.pool = pool
            try:
                transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
                async with httpx.AsyncClient(transport=transport, base_url='http://test', timeout=LIMIT) as client:
                    app = spec.App(database_, client, aws)
                    await app.start()
                    try:
                        await scenario(app)
                        await seams.settled()
                    finally:
                        await app.end()
            finally:
                try:
                    await asyncio.wait_for(pool.close(), LIMIT)
                except TimeoutError:
                    pool.terminate()

        asyncio.run(body())

    return run


def on_the_loop(items, loop_thread):
    return [item for item in items if item.thread == loop_thread]


# --- Test 1 (rule 1): a held making holds its own request only ---


def test_1_a_held_making_of_an_s3_configuration_holds_its_request_only(world):
    """Rule 1, test 1, an S3 configuration: while the making of a configuration's client is held, the thumbnail that
    needs it waits, and a request that needs no AWS (the dataset's record) is answered meanwhile."""

    async def scenario(app):
        key = spec.key_id()
        await app.config('held-bucket', key=key)
        app.aws.s3.put('held-bucket', 'a.jpg', spec.jpeg())
        [sample] = await app.samples(['s3://held-bucket/a.jpg'])
        hold = app.aws.makings.hold(key_id=key)
        thumbnail = app.spawn(app.media(sample, w=256))
        record, answered = await app.while_held(hold, app.record)
        hold.go.set()
        answer = await app.answer(thumbnail)

        assert record.status_code == 200, record.text
        assert (answer.status_code, spec.picture_size(answer.content)) == (200, (256, 128)), answer.text
        assert len(app.aws.makings.of(key_id=key)) == 1
        assert answered < hold.let_go_at, (
            "the dataset's record was answered only after the making was let go: the making held the event loop"
        )

    world(scenario)


def test_1_a_held_making_of_the_launchers_client_holds_its_check_only(world):
    """Rule 1, test 1, the launcher's Check: while the making of its EC2 client is held, the Check waits, and the
    dataset's record is answered meanwhile."""

    async def scenario(app):
        await app.launcher(key=spec.key_id())
        hold = app.aws.makings.hold(service='ec2')
        check = app.spawn(app.post('/api/compute-launcher/check'))
        record, answered = await app.while_held(hold, app.record)
        hold.go.set()
        answer = await app.answer(check)

        assert record.status_code == 200, record.text
        assert (answer.status_code, answer.json()) == (200, {'ok': True, 'message': spec.LAUNCHER_ALLOWED})
        assert answered < hold.let_go_at, (
            "the dataset's record was answered only after the making was let go: the making held the event loop"
        )

    world(scenario)


def test_1_a_held_making_of_the_storage_tests_client_holds_its_test_only(world):
    """Rule 1, test 1, the storage page's Test, its making: while the making of its S3 client is held, the Test waits,
    and the dataset's record is answered meanwhile."""

    async def scenario(app):
        key = spec.key_id()
        config = await app.config('tested-bucket', key=key)
        app.aws.s3.put('tested-bucket', 'a.jpg', b'a')
        hold = app.aws.makings.hold(key_id=key)
        test = app.spawn(app.post(f'/api/storage/configs/{config}/test'))
        record, answered = await app.while_held(hold, app.record)
        hold.go.set()
        answer = await app.answer(test)

        assert record.status_code == 200, record.text
        assert (answer.status_code, answer.json()['success']) == (200, True), answer.text
        assert answered < hold.let_go_at, (
            "the dataset's record was answered only after the making was let go: the making held the event loop"
        )

    world(scenario)


def test_1_the_storage_tests_calls_answered_slowly_hold_its_test_only(world):
    """Rule 1, test 1, the storage page's Test, its calls: while S3 holds its answer to each of the Test's two calls
    (the bucket's location, then its listing), the Test waits, and the dataset's record is answered meanwhile."""

    async def scenario(app):
        config = await app.config('slow-bucket', key=spec.key_id())
        app.aws.s3.put('slow-bucket', 'a.jpg', b'a')
        location = app.aws.s3.server.hold(lambda asked: 'location' in asked.path)
        listing = app.aws.s3.server.hold(lambda asked: 'list-type=2' in asked.path)
        test = app.spawn(app.post(f'/api/storage/configs/{config}/test'))
        first, first_answered = await app.while_held(location, app.record)
        location.go.set()
        second, second_answered = await app.while_held(listing, app.record)
        listing.go.set()
        answer = await app.answer(test)

        assert (first.status_code, second.status_code) == (200, 200)
        assert (answer.status_code, answer.json()['success']) == (200, True), answer.text
        assert first_answered < location.let_go_at, (
            "the dataset's record was answered only after S3 answered the bucket's location: that call held the loop"
        )
        assert second_answered < listing.let_go_at, (
            "the dataset's record was answered only after S3 answered the listing: that call held the event loop"
        )

    world(scenario)


# --- Test 2 (rule 2): one making for a configuration as it stands, shared; makings never two at once ---


def test_2_two_first_requests_for_one_configuration_cause_one_making(world):
    """Rule 2, test 2: two requests that need the same configuration's client while it is being made (the second is
    sent while the first's making is held) cause one making, and both are answered with it."""

    async def scenario(app):
        key = spec.key_id()
        await app.config('two-bucket', key=key)
        a, b = spec.jpeg(), spec.jpeg(colour=(90, 50, 10))
        app.aws.s3.put('two-bucket', 'a.jpg', a)
        app.aws.s3.put('two-bucket', 'b.jpg', b)
        first_sample, second_sample = await app.samples(['s3://two-bucket/a.jpg', 's3://two-bucket/b.jpg'])
        hold = app.aws.makings.hold(SETTLE, key_id=key)
        first = app.spawn(app.media(first_sample))
        reached = await asyncio.to_thread(hold.reached.wait, LIMIT)
        sent_while_held = hold.let_go_at is None
        second = app.spawn(app.media(second_sample))
        answers = [await app.answer(first), await app.answer(second)]

        assert reached, 'no making was held'
        assert sent_while_held, (
            'the second request could be sent only after the making was let go: the making held the event loop'
        )
        assert [(r.status_code, r.content) for r in answers] == [(200, a), (200, b)]
        made = app.aws.makings.of(key_id=key)
        assert len(made) == 1, f'{len(made)} makings of one configuration for two requests: {made}'

    world(scenario)


def test_2_ten_first_requests_at_once_on_a_new_process_cause_one_making_and_one_client(world):
    """Rule 2, test 2: ten first requests at once for one configuration, with no client made yet, cause one making:
    one client serves all ten."""

    async def scenario(app):
        key = spec.key_id()
        await app.config('ten-bucket', key=key)
        names = [f'{i}.jpg' for i in range(10)]
        for i, name in enumerate(names):
            app.aws.s3.put('ten-bucket', name, spec.jpeg(colour=(20 * i, 30, 40)))
        samples = await app.samples([f's3://ten-bucket/{name}' for name in names])
        hold = app.aws.makings.hold(SETTLE, key_id=key)
        answers = await app.together(*(app.media(sample) for sample in samples))

        assert [a.status_code for a in answers] == [200] * 10, [a.text for a in answers if a.status_code != 200]
        assert [a.content for a in answers] == [app.aws.s3.objects[('ten-bucket', name)] for name in names]
        assert hold.reached.is_set(), 'no making was held'
        made = app.aws.makings.of(key_id=key)
        assert len(made) == 1, f'{len(made)} makings of one configuration for ten first requests at once: {made}'
        assert len({id(m.client) for m in made}) == 1
        asked = sorted(spec.bucket_and_key(a.path)[1] for a in app.aws.s3.of('ten-bucket') if a.method == 'GET')
        assert asked == sorted(names), 'each object was read from S3 once, with that one client'

    world(scenario)


def test_2_a_making_that_raises_answers_both_waiting_requests_with_todays_error(world):
    """Rule 2, test 2: two requests wait for the same making, and the making raises (a key without its secret, as
    boto3.client raises today): one making, and both are answered with today's error."""

    async def scenario(app):
        key = spec.key_id()
        await app.config('raising-bucket', key=key, secret=None)
        samples = await app.samples(['s3://raising-bucket/a.jpg', 's3://raising-bucket/b.jpg'])
        hold = app.aws.makings.hold(SETTLE, key_id=key)
        answers = await app.together(*(app.media(sample) for sample in samples))

        assert [spec.unhandled(a) for a in answers] == [KEY_WITHOUT_SECRET] * 2
        assert hold.reached.is_set(), 'no making was held'
        made = app.aws.makings.of(key_id=key)
        assert all(isinstance(m.error, PartialCredentialsError) for m in made), made
        assert len(made) == 1, f'{len(made)} makings for two requests waiting on the same making: {made}'

    world(scenario)


def test_2_a_making_that_raises_is_not_kept_and_the_next_request_makes_it_again(world):
    """Rule 2, test 2: a making that raises is not kept: each later request makes it again, answered with today's
    error; once the configuration can be made (its row changed), the next request makes it and is served."""

    async def scenario(app):
        key = spec.key_id()
        config = await app.config('again-bucket', key=key, secret=None)
        for name in ('a.jpg', 'b.jpg', 'c.jpg'):
            app.aws.s3.put('again-bucket', name, spec.jpeg())
        a, b, c = await app.samples([f's3://again-bucket/{name}' for name in ('a.jpg', 'b.jpg', 'c.jpg')])
        first = await app.media(a, w=256)
        second = await app.media(b)

        assert [spec.unhandled(first), spec.unhandled(second)] == [KEY_WITHOUT_SECRET] * 2
        made = app.aws.makings.of(key_id=key)
        assert len(made) == 2 and all(isinstance(m.error, PartialCredentialsError) for m in made), made

        from backend.crypto import encrypt_secret

        await app.database.execute(
            'UPDATE storage_configs SET secret_access_key_encrypted = $2 WHERE id = $1',
            config,
            encrypt_secret(SECRET),
        )
        third = await app.media(c, w=256)
        assert (third.status_code, spec.picture_size(third.content)) == (200, (256, 128)), third.text
        made = app.aws.makings.of(key_id=key)
        assert len(made) == 3 and made[-1].error is None, made

    world(scenario)


def test_2_a_client_made_without_credentials_is_kept_and_reads_with_it_fail_as_today(world):
    """Rule 2, test 2: a making that finds no credentials (no keys, not public, none on the machine) gives a client,
    and it is kept: the next request makes none, and reads with it fail at once, as today (502), sending nothing."""

    async def scenario(app):
        await app.config('bare-bucket')
        for name in ('a.jpg', 'b.jpg', 'c.jpg'):
            app.aws.s3.put('bare-bucket', name, spec.jpeg())
        a, b, c = await app.samples([f's3://bare-bucket/{name}' for name in ('a.jpg', 'b.jpg', 'c.jpg')])
        answers = [await app.media(a, w=256), await app.media(b), await app.media(c, w=256)]

        assert [(r.status_code, r.json()) for r in answers] == [(502, {'detail': 'Storage backend unreachable'})] * 3
        made = app.aws.makings.of(service='s3')
        assert len(made) == 1, f'{len(made)} makings: a client made without credentials is kept: {made}'
        assert made[0].error is None and made[0].client is not None
        assert app.aws.s3.of('bare-bucket') == [], 'a read with a client without credentials sends nothing'

    world(scenario)


REPEATS = 12


def test_2_two_configurations_asked_at_the_same_moment_are_both_made_and_never_at_once(world):
    """Rule 2 (one lock around every making), test 2: two different configurations asked for at the same moment, many
    times over (each time as their rows stand anew): both are made every time, and their makings never overlap."""

    async def scenario(app):
        keys = {'one': spec.key_id(), 'two': spec.key_id()}
        configs = [await app.config(f'pair-{name}', key=key) for name, key in keys.items()]
        paths = {name: [f's3://pair-{name}/{r}.jpg' for r in range(REPEATS)] for name in keys}
        for name in keys:
            for r in range(REPEATS):
                app.aws.s3.put(f'pair-{name}', f'{r}.jpg', spec.jpeg(colour=(r * 9, 60, 90)))
        samples = {name: await app.samples(paths[name]) for name in keys}
        app.aws.makings.delay = 0.05  # each making lasts long enough to overlap another if two ran at once
        for r in range(REPEATS):
            if r:
                await app.changed(*configs)
            mark = app.aws.makings.count()
            answers = await app.together(*(app.media(samples[name][r]) for name in keys))
            made = app.aws.makings.since(mark)

            assert [a.status_code for a in answers] == [200, 200], (r, [a.text for a in answers])
            assert sorted(m.key_id for m in made) == sorted(keys.values()), f'repeat {r}: both are made: {made}'
            assert spec.overlapping(made) == [], f'repeat {r}: makings at the same time: {spec.overlapping(made)}'

    world(scenario)


def test_2_makings_of_a_configuration_the_launcher_and_the_storage_test_never_overlap(world):
    """Rule 2 (one lock for the whole process, around the launcher's and the storage Test's makings too), test 2: a
    configuration's full view, the launcher's Check and the storage Test asked at the same moment, many times over:
    the configuration is made every time (as its row stands anew), the launcher's and the Test's clients at least once,
    and no two makings ever run at once."""

    async def scenario(app):
        media_key, test_key, launcher_key = spec.key_id(), spec.key_id(), spec.key_id()
        media_config = await app.config('mixed-media', key=media_key)
        test_config = await app.config('mixed-test', key=test_key)
        app.aws.s3.put('mixed-test', 'a.jpg', b'a')
        await app.launcher(key=launcher_key)
        for r in range(REPEATS // 2):
            app.aws.s3.put('mixed-media', f'{r}.jpg', spec.jpeg())
        samples = await app.samples([f's3://mixed-media/{r}.jpg' for r in range(REPEATS // 2)])
        app.aws.makings.delay = 0.05
        for r in range(REPEATS // 2):
            if r:
                await app.changed(media_config)
            mark = app.aws.makings.count()
            full, check, test = await app.together(
                app.media(samples[r]),
                app.post('/api/compute-launcher/check'),
                app.post(f'/api/storage/configs/{test_config}/test'),
            )
            made = app.aws.makings.since(mark)

            assert (full.status_code, check.status_code, test.status_code) == (200, 200, 200), (r, test.text)
            assert [m.key_id for m in made].count(media_key) == 1, f'repeat {r}: {made}'
            assert spec.overlapping(made) == [], f'repeat {r}: makings at the same time: {spec.overlapping(made)}'
        made_keys = {m.key_id for m in app.aws.makings.of()}
        assert {media_key, test_key, launcher_key} <= made_keys, made_keys

    world(scenario)


# --- Test 3 (rules 1 and 3): nothing on the loop's thread makes a client or sends to AWS ---


async def _thumbnail(app):
    await app.config('route-bucket', key=spec.key_id())
    app.aws.s3.put('route-bucket', 'a.jpg', spec.jpeg())
    [sample] = await app.samples(['s3://route-bucket/a.jpg'])
    answer = await app.media(sample, w=256)
    assert answer.status_code == 200, answer.text


async def _crop(app):
    await app.config('route-bucket', key=spec.key_id())
    app.aws.s3.put('route-bucket', 'a.jpg', spec.jpeg())
    [sample] = await app.samples(['s3://route-bucket/a.jpg'])
    answer = await app.media(sample, crop='0,0,30,20')
    assert answer.status_code == 200, answer.text


async def _overlay(app):
    await app.config('route-bucket', key=spec.key_id())
    app.aws.s3.put('route-bucket', 'a.jpg', spec.jpeg())
    app.aws.s3.put('route-bucket', 'heat.png', spec.heatmap())
    heat = {'type': 'heatmap', 'map_path': 's3://route-bucket/heat.png', 'range': [0, 255]}
    [sample] = await app.samples(['s3://route-bucket/a.jpg'], [{'heat': heat}])
    answer = await app.media(sample, overlay='heat', w=256)
    assert answer.status_code == 200, answer.text


async def _full_view(app):
    await app.config('route-bucket', key=spec.key_id())
    app.aws.s3.put('route-bucket', 'a.jpg', spec.jpeg())
    [sample] = await app.samples(['s3://route-bucket/a.jpg'])
    answer = await app.media(sample)
    assert (answer.status_code, answer.headers.get('x-cache')) == (200, 'MISS'), answer.text


async def _length_question(app):
    from backend.tests import cache_file_seams as seams

    await app.config('route-bucket', key=spec.key_id())
    data = spec.whole_mib()
    app.aws.s3.put('route-bucket', 'big.jpg', data)
    [sample] = await app.samples(['s3://route-bucket/big.jpg'])
    await seams.plant(seams.RAW, sample, {}, data)  # a copy of a whole MiB: its length is asked before it is served
    answer = await app.media(sample)
    assert (answer.status_code, answer.headers.get('x-cache')) == (200, 'HIT'), answer.text
    ranged = [a for a in app.aws.s3.of('route-bucket') if 'range' in a.headers]
    assert ranged, "the copy's length was not asked of storage"


async def _sixteen_bit_full_view(app):
    await app.config('route-bucket', key=spec.key_id())
    app.aws.s3.put('route-bucket', 'band.png', spec.png16())
    [sample] = await app.samples(['s3://route-bucket/band.png'])
    answer = await app.media(sample)
    assert (answer.status_code, answer.headers.get('content-type')) == (200, 'image/jpeg'), answer.text
    ranged = [a for a in app.aws.s3.of('route-bucket') if 'range' in a.headers]
    assert ranged, "the picture's header was not read by byte ranges"


async def _patch_import(app):
    await app.config('route-bucket', key=spec.key_id())
    app.aws.s3.put('route-bucket', 'vectors/info.json', spec.info())
    answer = await app.post(
        f'/api/datasets/{app.dataset_id}/embeddings/patches/import',
        {'prefix': 's3://route-bucket/vectors/'},
    )
    assert answer.status_code == 202, answer.text


async def _launcher_check(app):
    await app.launcher(key=spec.key_id())
    answer = await app.post('/api/compute-launcher/check')
    assert answer.status_code == 200, answer.text


async def _storage_test(app):
    config = await app.config('route-bucket', key=spec.key_id())
    app.aws.s3.put('route-bucket', 'a.jpg', b'a')
    answer = await app.post(f'/api/storage/configs/{config}/test')
    assert (answer.status_code, answer.json()['success']) == (200, True), answer.text


ROUTES = {
    'thumbnail': _thumbnail,
    'crop': _crop,
    'overlay': _overlay,
    'full-view': _full_view,
    'length-question': _length_question,
    'sixteen-bit-full-view': _sixteen_bit_full_view,
    'patch-import-check': _patch_import,
    'launcher-check': _launcher_check,
    'storage-test': _storage_test,
}


@pytest.mark.parametrize('route', list(ROUTES))
def test_3_nothing_on_the_loops_thread_makes_a_client_or_sends_to_aws(world, route):
    """Rules 1 and 3, test 3: across the routes of the contract's background 1 and 4 (a thumbnail, a crop and an
    overlay; a full view; a full view whose cached copy has its length asked; a 16-bit picture's full view, its header
    read by byte ranges; a patch import's check; the launcher's Check; the storage page's Test), every making of a
    client and every request sent to AWS runs on a thread that is not the event loop's."""

    async def scenario(app):
        loop_thread = threading.get_ident()
        await ROUTES[route](app)
        made = app.aws.makings.of()
        sent = app.aws.sends.to(app.aws.s3.url, app.aws.ec2.url)

        assert made, 'the route made no client'
        assert sent, 'the route sent nothing to AWS'
        assert on_the_loop(made, loop_thread) == [], f'makings on the event loop thread: {made}'
        on_loop = [(s.method, s.url) for s in on_the_loop(sent, loop_thread)]
        assert on_loop == [], f'requests sent from the event loop thread: {on_loop}'

    world(scenario)


def test_3_the_making_property_and_the_two_uncalled_methods_are_gone(world):
    """Rule 3, test 3: StorageBackend no longer has the property that makes a client when read (`s3_client`), nor
    `generate_presigned_url` and `file_exists`; and reading every attribute of a configuration's backend (as
    backend_for_route hands it out) makes no client."""

    async def scenario(app):
        import inspect

        from backend import storage

        await app.config('read-bucket', key=spec.key_id())
        route = await storage.route_s3_bucket(app.dataset_id, 'read-bucket')
        assert route is not None
        backend = await storage.backend_for_route(route)
        mark = app.aws.makings.count()
        for name in dir(backend):
            if not name.startswith('__'):
                value = getattr(backend, name, None)
                if inspect.iscoroutine(value):
                    value.close()
        made_by_reading = app.aws.makings.since(mark)
        still_there = [
            name for name in ('s3_client', 'generate_presigned_url', 'file_exists') if hasattr(type(backend), name)
        ]

        assert still_there == [], f'StorageBackend still has {still_there}'
        assert made_by_reading == [], f'reading attributes of a backend made a client: {made_by_reading}'

    world(scenario)


# --- Test 4: pins of today's answers, before and after ---


def test_4_a_media_read_from_a_signed_configuration_answers_as_today(world):
    """Test 4 (rule 5): a thumbnail and a full view read with a configuration's keys answer as today, errors included
    (a missing object 404, a refused one 500); the client signs with the configuration's key and is made with today's
    settings (50 connections, 5 s to connect, 30 s to read)."""

    async def scenario(app):
        key = spec.key_id()
        await app.config('signed-bucket', key=key)
        a, b = spec.jpeg(), spec.jpeg(size=(90, 30), colour=(200, 10, 10))
        app.aws.s3.put('signed-bucket', 'a.jpg', a)
        app.aws.s3.put('signed-bucket', 'b.jpg', b)
        app.aws.s3.put('signed-bucket', 'refused.jpg', a)
        app.aws.s3.denied.add(('signed-bucket', 'refused.jpg'))
        names = ('a.jpg', 'b.jpg', 'missing.jpg', 'refused.jpg')
        thumb_sample, full_sample, missing, refused = await app.samples([f's3://signed-bucket/{n}' for n in names])

        thumbnail = await app.media(thumb_sample, w=256)
        assert thumbnail.status_code == 200, thumbnail.text
        assert spec.picture_size(thumbnail.content) == (256, 128)
        assert thumbnail.headers['content-type'] == 'image/jpeg'
        assert (thumbnail.headers['x-cache'], thumbnail.headers['cache-control']) == ('MISS', IMMUTABLE)
        full = await app.media(full_sample)
        assert (full.status_code, full.content) == (200, b), full.text
        assert full.headers['content-type'] == 'image/jpeg'
        assert full.headers['content-length'] == str(len(b))
        assert (full.headers['x-cache'], full.headers['cache-control']) == ('MISS', FULL)
        for params in ({}, {'w': 64}):
            gone = await app.media(missing, **params)
            assert (gone.status_code, gone.json()) == (404, {'detail': 'S3 key not found: signed-bucket/missing.jpg'})
            denied = await app.media(refused, **params)
            assert (denied.status_code, denied.json()) == (
                500,
                {'detail': 'Storage backend denied access (check credentials)'},
            )

        signatures = {a.headers.get('authorization', '').split(',')[0] for a in app.aws.s3.of('signed-bucket')}
        assert {s.split('/')[0] for s in signatures} == {f'AWS4-HMAC-SHA256 Credential={key}'}, signatures
        made = app.aws.makings.of(key_id=key)
        assert made
        for making in made:
            assert spec.client_settings(making) == {
                'service': 's3',
                'region': REGION,
                'endpoint': app.aws.s3.url,
                'key': key,
                'secret': SECRET,
                'unsigned': False,
                'pool': 50,
                'connect_timeout': 5,
                'read_timeout': 30,
                'attempts': None,
            }

    world(scenario)


def test_4_a_media_read_from_a_public_bucket_answers_as_today(world):
    """Test 4 (rule 5): a thumbnail and a full view from a public bucket answer as today; nothing is signed: the
    client is the unsigned one, made with today's settings."""

    async def scenario(app):
        await app.config('open-bucket', public=True)
        a, b = spec.jpeg(), spec.jpeg(size=(90, 30))
        app.aws.s3.put('open-bucket', 'a.jpg', a)
        app.aws.s3.put('open-bucket', 'b.jpg', b)
        thumb_sample, full_sample = await app.samples(['s3://open-bucket/a.jpg', 's3://open-bucket/b.jpg'])

        thumbnail = await app.media(thumb_sample, w=256)
        assert (thumbnail.status_code, spec.picture_size(thumbnail.content)) == (200, (256, 128)), thumbnail.text
        full = await app.media(full_sample)
        assert (full.status_code, full.content, full.headers['x-cache']) == (200, b, 'MISS'), full.text

        asked = app.aws.s3.of('open-bucket')
        assert asked and all('authorization' not in a.headers for a in asked), 'a public bucket is read unsigned'
        made = app.aws.makings.of(service='s3')
        assert made
        for making in made:
            assert spec.client_settings(making) == {
                'service': 's3',
                'region': REGION,
                'endpoint': app.aws.s3.url,
                'key': None,
                'secret': None,
                'unsigned': True,
                'pool': 50,
                'connect_timeout': 5,
                'read_timeout': 30,
                'attempts': None,
            }

    world(scenario)


def test_4_a_patch_imports_check_answers_as_today(world):
    """Test 4: a patch import's check of its prefix answers as today: queued (202) for a valid info.json; 400 for one
    that is missing, not JSON or of another dtype; today's unhandled 500 for one storage refuses; 403 for a bucket no
    configuration serves."""

    async def scenario(app):
        await app.config('vectors-bucket', key=spec.key_id())
        s3 = app.aws.s3
        s3.put('vectors-bucket', 'good/info.json', spec.info())
        s3.put('vectors-bucket', 'text/info.json', b'not json')
        s3.put('vectors-bucket', 'half/info.json', spec.info(dtype='float16'))
        s3.put('vectors-bucket', 'refused/info.json', spec.info())
        s3.denied.add(('vectors-bucket', 'refused/info.json'))
        try:
            json.loads(b'not json')
        except ValueError as error:
            not_json = str(error)

        async def imported(prefix):
            return await app.post(f'/api/datasets/{app.dataset_id}/embeddings/patches/import', {'prefix': prefix})

        good = await imported('s3://vectors-bucket/good/')
        assert good.status_code == 202, good.text
        assert sorted(good.json()) == ['job_id', 'state'] and good.json()['state'] == 'queued', good.json()
        cases = {
            's3://vectors-bucket/none/': (400, 's3://vectors-bucket/none/info.json is missing'),
            's3://vectors-bucket/text/': (400, f's3://vectors-bucket/text/info.json is not JSON: {not_json}'),
            's3://vectors-bucket/half/': (400, "info.json: dtype must be \"float32\", not 'float16'"),
            's3://unserved/x/': (
                403,
                'No storage configuration serves s3://unserved to this dataset (Settings → Storage Configuration)',
            ),
        }
        for prefix, expected in cases.items():
            answer = await imported(prefix)
            assert (answer.status_code, answer.json()['detail']) == expected, prefix
        refused = await imported('s3://vectors-bucket/refused/')
        assert spec.unhandled(refused) == (
            'AccessDenied: An error occurred (AccessDenied) when calling the GetObject operation: Access Denied'
        )

    world(scenario)


def test_4_the_storage_test_answers_as_today(world):
    """Test 4: the storage page's Test answers as today: connected, with the bucket's location and first objects; the
    location unknown where it is refused; storage's error for a missing bucket; "no credentials" for a public bucket on
    a machine without credentials (today's answer, kept); 404 for no such configuration. Its client is made as today."""

    async def scenario(app):
        s3 = app.aws.s3
        key = spec.key_id()
        keyed = await app.config('test-bucket', key=key)
        public = await app.config('public-test-bucket', public=True)
        s3.put('test-bucket', 'a.jpg', b'a')
        s3.put('test-bucket', 'b.jpg', b'b')
        s3.put('public-test-bucket', 'a.jpg', b'a')

        async def tested(config_id):
            answer = await app.post(f'/api/storage/configs/{config_id}/test')
            return answer.status_code, answer.json()

        connected = "Successfully connected to bucket 'test-bucket'"
        assert await tested(keyed) == (
            200,
            {'success': True, 'message': connected, 'bucket_location': REGION, 'sample_objects': ['a.jpg', 'b.jpg']},
        )
        s3.location_denied.add('test-bucket')
        assert await tested(keyed) == (
            200,
            {
                'success': True,
                'message': connected,
                'bucket_location': 'unknown (no GetBucketLocation permission)',
                'sample_objects': ['a.jpg', 'b.jpg'],
            },
        )
        s3.missing_buckets.add('test-bucket')
        assert await tested(keyed) == (
            200,
            {
                'success': False,
                'message': 'AWS Error (NoSuchBucket): The specified bucket does not exist',
                'bucket_location': None,
                'sample_objects': None,
            },
        )
        assert await tested(public) == (
            200,
            {
                'success': False,
                'message': 'No credentials provided and bucket is not public',
                'bucket_location': None,
                'sample_objects': None,
            },
        )
        assert await tested(999_999) == (404, {'detail': 'Storage config 999999 not found'})

        keyed_settings = {
            'service': 's3',
            'region': REGION,
            'endpoint': s3.url,
            'key': key,
            'secret': SECRET,
            'unsigned': False,
            'pool': 10,
            'connect_timeout': 60,
            'read_timeout': 60,
            'attempts': None,
        }
        made = app.aws.makings.of(service='s3')
        assert made
        for making in made:
            expected = keyed_settings if making.key_id else {**keyed_settings, 'key': None, 'secret': None}
            assert spec.client_settings(making) == expected

    world(scenario)


def test_4_the_launchers_check_answers_as_today(world):
    """Test 4: the launcher's Check answers as today: allowed; AWS's refusal of the launch or of the instance type;
    "Unable to locate credentials" without keys on a machine without credentials; no region. Its EC2 client is made
    as today (the saved region and keys, 5 s to connect, 30 s to read, 2 attempts)."""

    async def scenario(app):
        key = spec.key_id()

        async def checked():
            answer = await app.post('/api/compute-launcher/check')
            return answer.status_code, answer.json()

        await app.launcher(key=key)
        assert await checked() == (200, {'ok': True, 'message': spec.LAUNCHER_ALLOWED})
        app.aws.ec2.refuse = 'UnauthorizedOperation'
        assert await checked() == (
            400,
            {
                'detail': 'AWS would refuse it: An error occurred (UnauthorizedOperation) when calling the '
                'RunInstances operation: You are not authorized to perform this operation.',
            },
        )
        app.aws.ec2.refuse = None
        await app.launcher(key=key, instance_type='x1.nano')
        assert await checked() == (
            400,
            {
                'detail': 'AWS would refuse it: An error occurred (InvalidInstanceType) when calling the '
                'DescribeInstanceTypes operation: The following supplied instance types do not exist: [x1.nano]',
            },
        )
        await app.launcher(key=None)
        assert await checked() == (400, {'detail': 'AWS would refuse it: Unable to locate credentials'})
        await app.launcher(key=key, region='')
        assert await checked() == (400, {'detail': 'Give the AWS region first'})

        made = app.aws.makings.of(service='ec2')
        assert made
        for making in made:
            expected = {
                'service': 'ec2',
                'region': REGION,
                'endpoint': None,
                'key': key if making.key_id else None,
                'secret': SECRET if making.key_id else None,
                'unsigned': False,
                'pool': 10,
                'connect_timeout': 5,
                'read_timeout': 30,
                'attempts': 3,  # max_attempts 2: three attempts in all
            }
            assert spec.client_settings(making) == expected

    world(scenario)


# --- Test 5 (rule 2): a waiter that gives up does not lose the making ---


def test_5_a_request_cancelled_while_its_making_is_held_does_not_lose_the_making(world):
    """Rule 2, test 5: the request whose making is held is cancelled (its client left); let go, the making completes
    once, and the next request is served with that client, without another making."""

    async def scenario(app):
        key = spec.key_id()
        await app.config('cancel-bucket', key=key)
        app.aws.s3.put('cancel-bucket', 'a.jpg', spec.jpeg())
        app.aws.s3.put('cancel-bucket', 'b.jpg', spec.jpeg(size=(90, 30)))
        a, b = await app.samples(['s3://cancel-bucket/a.jpg', 's3://cancel-bucket/b.jpg'])
        hold = app.aws.makings.hold(key_id=key)
        first = app.spawn(app.media(a))
        reached = await asyncio.to_thread(hold.reached.wait, LIMIT)
        held_when_cancelled = hold.let_go_at is None
        first.cancel()
        await asyncio.wait([first], timeout=LIMIT)
        ended_when_cancelled = first.done()
        hold.go.set()
        [making] = app.aws.makings.of(key_id=key)
        completed = await asyncio.to_thread(making.done.wait, LIMIT)
        second = await app.media(b)

        assert reached, 'no making was held'
        assert held_when_cancelled, 'the request was cancelled only after the making was let go: it held the loop'
        assert ended_when_cancelled
        assert completed and making.error is None and making.client is not None, making
        assert (second.status_code, second.content) == (200, app.aws.s3.objects[('cancel-bucket', 'b.jpg')])
        made = app.aws.makings.of(key_id=key)
        assert len(made) == 1, f'{len(made)} makings: the next request made another: {made}'

    world(scenario)


LENGTH_HOLD = 20.0  # longer than the length question's own limit of 5 seconds


def test_5_a_length_question_cut_by_its_limit_while_its_making_is_held_does_not_lose_the_making(world):
    """Rule 2, test 5: a full view whose cached copy has its length asked waits for the configuration's making, which
    is held past the question's 5-second limit: the wait is cut and the copy is served, while the making is still
    held; let go, the making completes once, and the next request is served with that client, without another."""

    async def scenario(app):
        from backend.tests import cache_file_seams as seams

        key = spec.key_id()
        await app.config('limit-bucket', key=key)
        data, other = spec.whole_mib(), spec.jpeg()
        app.aws.s3.put('limit-bucket', 'big.jpg', data)
        app.aws.s3.put('limit-bucket', 'other.jpg', other)
        big, small = await app.samples(['s3://limit-bucket/big.jpg', 's3://limit-bucket/other.jpg'])
        await seams.plant(seams.RAW, big, {}, data)
        hold = app.aws.makings.hold(LENGTH_HOLD, key_id=key)
        first = await asyncio.wait_for(app.media(big), LIMIT)
        answered = time.perf_counter()
        hold.go.set()
        [making] = app.aws.makings.of(key_id=key)
        completed = await asyncio.to_thread(making.done.wait, LIMIT)
        second = await app.media(small)

        assert (first.status_code, first.headers.get('x-cache'), first.content == data) == (200, 'HIT', True)
        assert hold.reached.is_set(), 'no making was held'
        assert answered < hold.let_go_at, (
            'the full view was answered only after the making was let go: its wait was not cut while it was held'
        )
        assert completed and making.error is None and making.client is not None, making
        assert (second.status_code, second.content) == (200, other), second.text
        made = app.aws.makings.of(key_id=key)
        assert len(made) == 1, f'{len(made)} makings: the next request made another: {made}'

    world(scenario)
