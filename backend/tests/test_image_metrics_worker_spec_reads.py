"""A compute worker computes image metrics (contract g14b), part four: links and reads through the server (sections 8
and 9): tests T19, T20 and T34 (a worker that ignores the bound) of the contract's section 14. Written from the
contract, not from the code; the world is in image_metrics_worker_spec_helpers.py.

Every key here is made up and every host `.invalid` or never contacted: a link is checked by verifying its SigV4
signature with the configuration's made-up secret (helpers.sigv4), never by sending it anywhere. The server's own
reads of an object are answered by the stand-in behind its real S3 client.

On the code before the change no worker can register for `image_metrics` (400), so every test here fails there.
"""

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

import pytest

from backend import image_metrics
from backend.tests import test_image_metrics_spec as spec
from backend.tests.image_metrics_worker_spec_helpers import (
    KEY_ID,
    REGION,
    SECRET,
    LinkStore,
    ScriptedWorker,
    bucket_and_key,
    env_store,
    image_farm,
    job_row,
    logged,
    models_dir,
    noise_png,
    object_farm,
    offer_made,
    pinned,
    png_of,
    run_to_end,
    runner,
    scripted,
    shown,
    signing_store,
    sigv4,
    started,
    unit_path,
    until,
)
from backend.tests.test_access_rule_spec import ADMIN, POWER
from backend.tests.test_image_metrics_spec import Farm
from backend.tests.test_regions_spec import Regions

database = spec.database
regions_world = spec.regions_world
pytestmark = spec.pytestmark

KEYS = ['field/a b+c.png', 'field/two.png', 'three.png']


async def object_unit(
    r: Regions,
    bucket: str,
    keys: list[str] = KEYS,
    *,
    owner: int = ADMIN,
    **store_options: Any,
) -> tuple[Farm, Any, ScriptedWorker, Any, str, dict[str, Any], list[int]]:
    """Objects in a storage configuration that signs (`store_options` as signing_store takes them), a dataset of them,
    a free worker of `owner`, and the run's first unit offered and claimed: (farm, store, worker, slot, job id, job,
    unit ids)."""
    models_dir(r)
    objects = {key: noise_png(index + 1) for index, key in enumerate(keys)}
    store = await signing_store(r, bucket, objects, **store_options)
    f = await object_farm(r, bucket, keys)
    if owner != ADMIN:
        await r.share(f.dataset_id, owner, 'edit')
    worker = await scripted(r, owner)
    job_id = await started(r, f.dataset_id)
    slot = runner(r)
    content = await offer_made(r, slot, job_id, unit=1)
    job = await worker.claimed(job_id)
    return f, store, worker, slot, job_id, job, list(content['ids'])


async def links_of(worker: ScriptedWorker, job: dict[str, Any], ids: list[int]) -> dict[str, Any]:
    answered = await worker.links(job, ids)
    assert answered.status_code == 200, (answered.status_code, answered.text)
    body = answered.json()
    assert set(body) == {'links'} and set(body['links']) == {str(sample_id) for sample_id in ids}, body
    return body['links']


def test_t19_links_are_given_for_the_units_ids_only_and_at_most_1000_a_call(regions_world):
    """T19 (rules 8.1, 8.2, 16.3): an id that is not one the unit asks to read is refused, 422 naming it; more than
    1,000 ids in one call, 422; the unit's own ids each get a link."""

    async def scenario(r: Regions) -> None:
        f, _, worker, _, _, job, ids = await object_unit(r, 'g14b-only')
        outsider = max(ids) + 1000
        refused = await worker.links(job, [ids[0], outsider])
        assert refused.status_code == 422 and str(outsider) in refused.text, refused.text
        assert (await worker.links(job, list(range(1, 1002)))).status_code == 422
        assert set(await links_of(worker, job, ids)) == {str(sample_id) for sample_id in ids}

    regions_world(scenario)


@pytest.mark.parametrize('storage_type', ['s3', 'minio'])
def test_t19_a_link_is_for_the_objects_own_bucket_and_key_signed_with_the_routes_keys_and_region(
    regions_world,
    storage_type,
):
    """T19 (rules 0.6, 8.3, 8.4, 16.3): a configuration whose bucket_name is another bucket and whose pattern covers
    the objects' bucket. Each link is for the object's own bucket and key (never the configuration's bucket), signed
    with the current scheme (SigV4) with the configuration's keys and region; its signature verifies with the made-up
    secret; it comes with whole seconds to live of 10 minutes at most, and its own expiry is no longer. With
    `LINK_SECONDS` set to 120, no link lives longer than that."""

    async def scenario(r: Regions) -> None:
        bucket = 'g14b-photos-2024'
        endpoint = None if storage_type == 's3' else 'http://objects.invalid:9000'
        _, _, worker, _, _, job, ids = await object_unit(
            r,
            bucket,
            storage_type=storage_type,
            endpoint=endpoint,
            bucket_name='g14b-main',
            patterns=['g14b-photos-*'],
        )
        links = await links_of(worker, job, ids)
        by_id = dict(zip(ids, KEYS))
        for sample_id in ids:
            link = links[str(sample_id)]
            assert set(link) == {'url', 'seconds'}, link
            assert isinstance(link['seconds'], int) and 0 < link['seconds'] <= 600, link
            signed = sigv4(link['url'], SECRET)
            assert (signed.key_id, signed.region, signed.service) == (KEY_ID, REGION, 's3'), signed
            assert signed.expires <= 600, signed
            assert bucket_and_key(link['url'], bucket) == (bucket, by_id[sample_id]), link['url']
            assert 'g14b-main' not in link['url'], link['url']
        r.monkeypatch.setattr(image_metrics, 'LINK_SECONDS', 120)
        for link in (await links_of(worker, job, ids)).values():
            assert 0 < link['seconds'] <= 120 and sigv4(link['url'], SECRET).expires <= 600, link

    regions_world(scenario)


def test_t19_a_link_never_lives_past_the_expiry_of_the_keys_that_signed_it(regions_world):
    """T19 (rule 8.4, review 1 S6): the environment's own route signs with keys that expire four minutes after they
    are fetched (a role's temporary keys, found by boto3's own chain): each link's seconds to live are no more than
    that, its signature verifies, and it carries the keys' session token."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        bucket = 'g14b-env-bucket'
        objects = {key: noise_png(index + 1) for index, key in enumerate(KEYS)}
        env_store(r, bucket, objects, expires_in=240)
        f = await object_farm(r, bucket, KEYS)
        worker = await scripted(r)
        job_id = await started(r, f.dataset_id)
        slot = runner(r)
        content = await offer_made(r, slot, job_id, unit=1)
        job = await worker.claimed(job_id)
        for link in (await links_of(worker, job, content['ids'])).values():
            assert 0 < link['seconds'] <= 240, link
            signed = sigv4(link['url'], SECRET)
            assert signed.token == 'g14b-spec-session-token-not-real' and signed.key_id == KEY_ID, signed

    regions_world(scenario)


@pytest.mark.parametrize('lost', ['the_lease', 'the_owners_edit'])
def test_t19_links_are_refused_without_the_live_lease_and_after_the_owner_loses_edit(regions_world, lost):
    """T19 (rules 8.2, 16.3, 17.19): links asked without the live lease (it ran out), or after the worker's owner lost
    edit on the dataset, are refused with 409; more than 1,000 ids asked then are still the request's own 422."""

    async def scenario(r: Regions) -> None:
        f, _, worker, _, job_id, job, ids = await object_unit(r, 'g14b-lost', owner=POWER)
        if lost == 'the_lease':
            await r.database.execute(
                "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1::uuid",
                job_id,
            )
        else:
            revoked = await r.call(ADMIN, 'DELETE', f'/api/datasets/{f.dataset_id}/access/{POWER}')
            assert revoked.status_code == 204, revoked.text
        assert (await worker.links(job, ids)).status_code == 409
        # 17.19: more than 1,000 ids is the request's own refusal (422), checked before the lease or access.
        assert (await worker.links(job, list(range(1, 1002)))).status_code == 422

    regions_world(scenario)


def test_t19_a_link_is_never_stored_logged_or_put_in_a_message(regions_world, caplog):
    """T19 (rules 2.3, 8.6): over a whole run whose worker reads by links, no link (its address or its signature) is in
    the unit's file, the job's checkpoint, arguments, result, message or error, nor in anything logged as 8.6 says it:
    every record at INFO or above, from any logger, and every record at any level from the server's own loggers (all
    are captured at DEBUG; the signing and HTTP libraries' own DEBUG records are left out)."""

    async def scenario(r: Regions) -> None:
        caplog.set_level(logging.DEBUG)
        bucket = 'g14b-quiet'
        f, store, worker, slot, job_id, job, ids = await object_unit(r, bucket)
        links = LinkStore(bucket, store.objects, SECRET)
        worker.fetch = links.answer
        given = await links_of(worker, job, ids)
        unit_text = unit_path(job_id).read_text()
        await worker.answers(job)
        async with spec.upkeep(r):
            assert await run_to_end(r, slot, job_id, worker=worker, on_offer=worker.answers) == 'succeeded'
        assert links.bad == [], links.bad
        urls = [link['url'] for link in given.values()]
        for url in urls:
            sigv4(url, SECRET)
        secrets_ = urls + [url.rsplit('X-Amz-Signature=', 1)[1] for url in urls]
        row = await job_row(r, job_id)
        kept = json.dumps({key: row[key] for key in ('checkpoint', 'args', 'result', 'message', 'error')}, default=str)
        kept += json.dumps(await shown(r, job_id), default=str) + unit_text + logged(caplog.records)
        for secret in secrets_:
            assert secret not in kept, secret
        assert 'X-Amz-Signature' not in kept

    regions_world(scenario)


@pytest.mark.parametrize('kind', ['a_public_bucket', 'gcs', 'local_files'])
def test_t19_a_public_bucket_gets_a_plain_address_and_gcs_and_local_files_go_through_the_server(regions_world, kind):
    """T19 (rules 0.6, 8.3, 16.3 with review 4): a public bucket's link is a plain address of the object's own bucket
    and key, unsigned, with seconds of LINK_SECONDS like any link; a `gcs` configuration's objects and local files
    are answered `{"via": "server"}`."""

    async def scenario(r: Regions) -> None:
        if kind == 'local_files':
            models_dir(r)
            f = await image_farm(r, ['l0.png', 'l1.png'])
            worker = await scripted(r)
            job_id = await started(r, f.dataset_id)
            content = await offer_made(r, runner(r), job_id, unit=1)
            job = await worker.claimed(job_id)
            ids = list(content['ids'])
        else:
            options: dict[str, Any] = {'public': True} if kind == 'a_public_bucket' else {'storage_type': 'gcs'}
            _, _, worker, _, _, job, ids = await object_unit(r, 'g14b-plain', **options)
        links = await links_of(worker, job, ids)
        for sample_id in ids:
            link = links[str(sample_id)]
            if kind != 'a_public_bucket':
                assert link == {'via': 'server'}, link
                continue
            assert set(link) == {'url', 'seconds'}, link
            assert link['seconds'] == pinned(image_metrics, 'LINK_SECONDS'), link
            assert 'X-Amz-Signature' not in link['url'] and 'X-Amz-Credential' not in link['url'], link
            assert bucket_and_key(link['url'], 'g14b-plain')[0] == 'g14b-plain', link

    regions_world(scenario)


def test_t20_reading_through_the_server_serves_files_and_objects_and_says_storages_errors(regions_world):
    """T20 (rules 9.1, 9.2, 16.4): through the server, a local file with its length, and an object's body (3 MiB),
    streamed (storage's body never read whole in one read) with its length; an id that is not the unit's is refused
    with 422; storage's errors come back as their status and code: a missing local file (17.12: found when it is
    read) and a missing object 404 `missing`, a refused object 403 `refused` with storage's code, storage as a whole
    503 `storage`; a lost lease is refused with 409."""

    async def scenario(r: Regions) -> None:
        models_dir(r)
        large = noise_png(7) + b'\x00' * (3 * 1024 * 1024)
        objects = {'large.png': large, 'denied.png': png_of(), 'slow.png': png_of()}
        store = await signing_store(r, 'g14b-reads', objects, storage_type='gcs')
        store.server_refuses.update({'denied.png': 'AccessDenied', 'slow.png': 'SlowDown'})
        local = await image_farm(r, ['here.png', 'lost.png'], name='g14b-reads')
        keys = ('large.png', 'gone.png', 'denied.png', 'slow.png')
        objects_added = [{'filepath': f's3://g14b-reads/{key}', 'metadata': {}} for key in keys]
        more = await spec.add_samples(r, local.dataset_id, objects_added)
        ids = {**local.ids, **dict(zip(keys, more))}
        worker = await scripted(r)
        job_id = await started(r, local.dataset_id)
        content = await offer_made(r, runner(r), job_id, unit=1)
        assert sorted(content['ids']) == sorted(ids.values()), content
        job = await worker.claimed(job_id)

        here = await worker.read(job, ids['here.png'])
        data = Path(local.paths['here.png']).read_bytes()
        assert (here.status_code, here.content, here.headers.get('content-length')) == (200, data, str(len(data)))
        big = await worker.read(job, ids['large.png'])
        assert (big.status_code, big.headers.get('content-length')) == (200, str(len(large))), big.headers
        assert big.content == large
        assert store.read_sizes and max(store.read_sizes) < len(large), store.read_sizes

        def detail(response: Any, status: int) -> dict[str, Any]:
            assert response.status_code == status, (response.status_code, response.text)
            found = response.json()['detail']
            assert set(found) == {'code', 'storage_code'}, found
            return found

        for name, status, code, storage_code in (
            ('lost.png', 404, 'missing', None),
            ('gone.png', 404, 'missing', 'NoSuchKey'),
            ('denied.png', 403, 'refused', 'AccessDenied'),
            ('slow.png', 503, 'storage', 'SlowDown'),
        ):
            found = detail(await worker.read(job, ids[name]), status)
            assert found == {'code': code, 'storage_code': storage_code}, (name, found)
        assert (await worker.read(job, max(ids.values()) + 1000)).status_code == 422
        await r.database.execute(
            "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1::uuid",
            job_id,
        )
        assert (await worker.read(job, ids['here.png'])).status_code == 409

    regions_world(scenario)


def test_t34_reads_through_the_server_never_exceed_the_bound_and_the_pages_media_route_answers_meanwhile(regions_world):
    """T34 (rules 9.3, 16.7 with review 4): SERVER_READS set to 2. A worker that ignores the bound asks 40 reads through
    the server at once, of objects whose bodies the store holds until the test lets go. The store never has more than
    2 bodies being read at once; meanwhile the page's media route (a thumbnail of a local image) answers; let go, every
    read is answered with its bytes."""

    async def scenario(r: Regions) -> None:
        r.monkeypatch.setattr(image_metrics, 'SERVER_READS', 2)
        keys = [f'o{index}.png' for index in range(40)]
        _, store, worker, _, _, job, ids = await object_unit(r, 'g14b-bound', keys, storage_type='gcs')
        page = await image_farm(r, ['page.png'], name='g14b-page')
        release = store.hold_reads(60)
        reads = [asyncio.create_task(worker.read(job, sample_id)) for sample_id in ids]
        try:
            await until(lambda: store.in_flight >= 2, 'the reads to fill their pool', seconds=30)
            began = time.monotonic()
            thumbnail = await asyncio.wait_for(
                r.call(ADMIN, 'GET', f"/api/samples/{page.ids['page.png']}/media", params={'w': 64}),
                15,
            )
            assert thumbnail.status_code == 200, thumbnail.text
            assert time.monotonic() - began < 15
            assert store.most_in_flight <= 2, store.most_in_flight
        finally:
            release.set()
        answers = await asyncio.wait_for(asyncio.gather(*reads), 60)
        by_id = dict(zip(ids, keys))
        for sample_id, answer in zip(ids, answers):
            assert answer.status_code == 200 and answer.content == store.objects[by_id[sample_id]], answer.status_code
        assert store.most_in_flight <= 2, store.most_in_flight

    regions_world(scenario)
