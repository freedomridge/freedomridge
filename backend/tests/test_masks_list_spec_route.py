"""The file of one mask (contract g13, section 3): `GET /api/samples/{id}/media?field=<field>.maskPath&element=<id>`
answers the file of the element of that list whose `id` is `<id>`, for a masks list and a box field alike, tested
where a caller meets it: the HTTP API signed in with real API tokens, the files on a data root of the test's own (the
region tests' world: a database of its own per test). The server reads no picture's pixels: the files are compared
by their bytes. Written from the contract, not from the code; the helpers of the piece are test_masks_list_spec.py's.

What the contract settles (section 9.3), as these tests use it:
- `element` is read only with a path of exactly `<field>.maskPath`; any other path with it is a 400.
- A field holding JSON null is a field the sample has not (404); a value that is no list is a 400 (3.6).
- The 404 for no such element, two of them, or one with no `maskPath` begins `Sample <id> has no value for field
  '<field>.maskPath'` and then names the element: the element's text appears after those words.
- `element=7.0` finds an id stored as 7.0 by its text (and no id stored as 7).

Where the contract leaves a point open, these tests read it this way:
- "Everything else is the media route's as it is" (3.3) is asked by equivalence: the answer for an element (status,
  type, cache headers, bytes; or the refusal) is the answer for a single mask (`{"maskPath": ...}` a field) naming the
  same path.
- Whether the 400 for a path that is not `<field>.maskPath` comes before or after the access check is not settled:
  asked of a user who may open the dataset only.
- 3.5: the mirror and its primary are one server, through the real follower endpoints (test_follower_sync.py's way),
  the mirror unable to read the files itself (as when they are on the primary's disk); `element` arriving at the
  primary is seen by the primary answering the named element's file (dropped on the way, a primary answers 404).
  A primary from before this release is not run.
"""

import hashlib
import io
import os
from pathlib import Path
from typing import Any, Optional
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from backend import follower_sync, main
from backend.crypto import decrypt_secret, encrypt_secret
from backend.routers import followers
from backend.tests import test_regions_spec, test_upgrade_paths
from backend.tests.test_access_rule_spec import ADMIN, POWER
from backend.tests.test_follower_sync import sync
from backend.tests.test_kinds_for_speed_spec import the_mirror
from backend.tests.test_masks_list_spec import box, mask
from backend.tests.test_regions_spec import ADMIN_USER, Regions, post
from backend.tests.test_write_keeps_type_spec import make, patch

database = test_upgrade_paths.database
regions_world = test_regions_spec.regions_world
pytestmark = pytest.mark.skipif(
    not (os.getenv('FRIDGE_TEST_POSTGRES_DSN') and os.getenv('FRIDGE_TEST_POSTGRES_CONTAINER')),
    reason='Requires disposable PostgreSQL',
)

FIELD = 'masks.maskPath'


# --- Files on a data root of the test's own ---


def picture(size: int, value: int) -> bytes:
    """A small PNG whose bytes differ for each (size, value)."""
    buffer = io.BytesIO()
    Image.new('L', (size, size), value).save(buffer, format='PNG')
    return buffer.getvalue()


def data_root(r: Regions) -> Path:
    """The app's data root (and its media caches) in this test's own folder."""
    root = r.folder / 'data-root'
    (root / 'masks').mkdir(parents=True, exist_ok=True)
    for setting in ('CROP_CACHE_PATH', 'COMPOSITE_CACHE_PATH', 'S3_LOCAL_PATH'):
        r.monkeypatch.setattr(main, setting, str(r.folder / setting.lower()))
    r.monkeypatch.setattr(main, 'DATA_ROOT', str(root))
    return root


def files(root: Path, *names: str) -> dict[str, str]:
    """A file `masks/<name>.png` for each name, each different; their digests by name."""
    digests = {}
    for index, name in enumerate(names):
        body = picture(8 + index, 10 + index)
        (root / 'masks' / f'{name}.png').write_bytes(body)
        digests[name] = hashlib.sha256(body).hexdigest()
    return digests


def digest(response: httpx.Response) -> str:
    assert response.status_code == 200, (response.status_code, response.text)
    return hashlib.sha256(response.content).hexdigest()


async def media(r: Regions, sample_id: int, user: Optional[int] = ADMIN, **params: Any) -> httpx.Response:
    return await r.call(user, 'GET', f'/api/samples/{sample_id}/media', params=params)


async def element(r: Regions, sample_id: int, element_id: str, field: str = FIELD, **more: Any) -> httpx.Response:
    return await media(r, sample_id, field=field, element=element_id, **more)


def no_value(response: httpx.Response, sample_id: int, field: str = FIELD, named: Optional[str] = None) -> None:
    """The route's 404 for a field with no value (3.2); with `named`, the element it then names (9.3)."""
    assert response.status_code == 404, (response.status_code, response.text)
    detail = response.json().get('detail')
    words = f"Sample {sample_id} has no value for field '{field}'"
    assert isinstance(detail, str) and detail.startswith(words), detail
    if named is not None:
        assert named in detail[len(words) :], ('the 404 names the element after the route\'s words', named, detail)


def path_of(name: str) -> str:
    return f'masks/{name}.png'


# --- 3.1: named by its id ---


def test_the_route_answers_the_file_of_the_element_named_by_its_id_for_a_masks_list_and_a_box_field(regions_world):
    """3.1 and 3.3: `element` names an element by its `id`, in a masks list and in a box field's boxes with masks; the
    answer is the media route's for that file, the same as for a single mask naming it (status, type, cache headers,
    bytes)."""

    async def scenario(r: Regions) -> None:
        root = data_root(r)
        digests = files(root, 'm1', 'm2', 'm3', 'b1', 'b2')
        dataset_id, ids = await make(
            r,
            'route-by-id',
            {
                'a.jpg': {
                    'masks': [mask(name, path=path_of(name)) for name in ('m1', 'm2', 'm3')],
                    'boxes': [box('b1', maskPath=path_of('b1')), box('b2', maskPath=path_of('b2'))],
                    'single': {'maskPath': path_of('m2')},
                },
            },
        )
        sample_id = ids['a.jpg']
        for name in ('m1', 'm2', 'm3'):
            assert digest(await element(r, sample_id, name)) == digests[name], name
        for name in ('b1', 'b2'):
            assert digest(await element(r, sample_id, name, field='boxes.maskPath')) == digests[name], name
        one, same = await element(r, sample_id, 'm2'), await media(r, sample_id, field='single.maskPath')
        assert one.status_code == same.status_code == 200
        for header in ('content-type', 'cache-control'):
            assert one.headers.get(header) == same.headers.get(header), header
        assert one.content == same.content

    regions_world(scenario)


def test_the_element_is_found_by_its_id_wherever_it_stands_in_the_list(regions_world):
    """3.1: the place of an element in its list never names it: after the list is reordered and an element removed,
    each id still answers its own file, and the removed one answers 404."""

    async def scenario(r: Regions) -> None:
        root = data_root(r)
        digests = files(root, 'm1', 'm2', 'm3')
        dataset_id, ids = await make(
            r,
            'route-order',
            {'a.jpg': {'masks': [mask(name, path=path_of(name)) for name in ('m1', 'm2', 'm3')]}},
        )
        sample_id = ids['a.jpg']
        changed = await patch(
            r,
            dataset_id,
            sample_id,
            {'metadata': {'masks': [mask('m3', path=path_of('m3')), mask('m2', path=path_of('m2'))]}},
        )
        assert changed.status_code == 200, changed.text
        assert digest(await element(r, sample_id, 'm2')) == digests['m2']
        assert digest(await element(r, sample_id, 'm3')) == digests['m3']
        no_value(await element(r, sample_id, 'm1'), sample_id, named='m1')

    regions_world(scenario)


# --- 3.2: ids as numbers and as text ---


def test_a_whole_number_id_is_found_and_one_stored_as_7_0_is_found_by_7(regions_world):
    """3.2: an id written as the number 7 is found by `7`; one stored as 7.0 is found by `7` too (the page writes 7.0
    as "7"); 7 and 7.0 in one list are two (404). And, as the rule is written, `element=7.0` names the one stored as
    7.0 by its own text."""

    async def scenario(r: Regions) -> None:
        root = data_root(r)
        digests = files(root, 'seven', 'seven-point-zero', 'other')
        dataset_id, ids = await make(
            r,
            'route-numbers',
            {
                'int.jpg': {'masks': [mask(7, path=path_of('seven')), mask('x', path=path_of('other'))]},
                'float.jpg': {'masks': [mask(1, path=path_of('seven-point-zero')), mask('x', path=path_of('other'))]},
                'both.jpg': {'masks': [mask(7, path=path_of('seven')), mask(1, path=path_of('seven-point-zero'))]},
            },
        )
        for name in ('float.jpg', 'both.jpg'):
            # The element whose id is 1 (found by its id, not its place) gets the id 7.0, as a writer that sent 7.0
            # stored it.
            await r.database.execute(
                """UPDATE samples SET metadata = jsonb_set(metadata, '{masks}', (
                       SELECT jsonb_agg(
                           CASE WHEN e -> 'id' = '1'::jsonb THEN jsonb_set(e, '{id}', '7.0'::jsonb) ELSE e END
                           ORDER BY n
                       )
                       FROM jsonb_array_elements(metadata -> 'masks') WITH ORDINALITY AS t(e, n)))
                   WHERE id = $1""",
                ids[name],
            )
            planted = await r.database.fetch(
                """SELECT e ->> 'maskPath' AS path FROM samples, jsonb_array_elements(metadata -> 'masks') AS e
                   WHERE id = $1 AND e ->> 'id' = '7.0'""",
                ids[name],
            )
            assert [row['path'] for row in planted] == [path_of('seven-point-zero')], (name, planted)
        assert digest(await element(r, ids['int.jpg'], '7')) == digests['seven']
        assert digest(await element(r, ids['float.jpg'], '7')) == digests['seven-point-zero']
        no_value(await element(r, ids['both.jpg'], '7'), ids['both.jpg'], named='7')
        assert digest(await element(r, ids['both.jpg'], '7.0')) == digests['seven-point-zero']

    regions_world(scenario)


def test_a_text_07_and_a_number_7_are_each_found_by_their_own_text(regions_world):
    """3.2 (review 4, its must): in one list, the text id "07" is found by `07` and the number id 7 by `7`; neither
    finds the other."""

    async def scenario(r: Regions) -> None:
        root = data_root(r)
        digests = files(root, 'text', 'number')
        dataset_id, ids = await make(
            r,
            'route-07',
            {'a.jpg': {'masks': [mask('07', path=path_of('text')), mask(7, path=path_of('number'))]}},
        )
        assert digest(await element(r, ids['a.jpg'], '07')) == digests['text']
        assert digest(await element(r, ids['a.jpg'], '7')) == digests['number']

    regions_world(scenario)


@pytest.mark.parametrize('asked', ['+7', '7_0', ' 7', '07', '٧', '-0', '7.', '1e1'])
def test_only_canonical_whole_number_text_is_read_as_a_number(regions_world, asked):
    """3.2 (review 4): `element` is read as a number only when it is the text the page writes for a whole number:
    `+7`, `7_0` (which the server's own number reading takes for 70), ` 7`, `07`, an Arabic-Indic seven, `-0`, `7.`
    and `1e1` find no number id (404), while the list's ids 7, 70, 0 and 10 are each found by their canonical text."""

    async def scenario(r: Regions) -> None:
        root = data_root(r)
        names = ('seven', 'seventy', 'zero', 'ten')
        digests = files(root, *names)
        numbers = (7, 70, 0, 10)
        dataset_id, ids = await make(
            r,
            'route-canonical',
            {'a.jpg': {'masks': [mask(number, path=path_of(name)) for number, name in zip(numbers, names)]}},
        )
        sample_id = ids['a.jpg']
        no_value(await element(r, sample_id, asked), sample_id, named=asked)
        for number, name in zip(numbers, names):
            assert digest(await element(r, sample_id, str(number))) == digests[name], number

    regions_world(scenario)


def test_an_id_holding_quotes_brackets_dollars_and_backslashes_is_found_as_data(regions_world):
    """3.2: `<id>` reaches the database as a parameter, never inside a statement or a path expression: ids holding
    `"`, `)`, `$`, `\\` and `'` are each found exactly, and a look-alike finds nothing."""

    async def scenario(r: Regions) -> None:
        root = data_root(r)
        digests = files(root, 'weird', 'quote', 'plain')
        weird, quote = 'we"ird)$\\\'x', "x' OR '1'='1"
        dataset_id, ids = await make(
            r,
            'route-weird',
            {
                'a.jpg': {
                    'masks': [
                        mask(weird, path=path_of('weird')),
                        mask(quote, path=path_of('quote')),
                        mask('plain', path=path_of('plain')),
                    ],
                },
            },
        )
        sample_id = ids['a.jpg']
        assert digest(await element(r, sample_id, weird)) == digests['weird']
        assert digest(await element(r, sample_id, quote)) == digests['quote']
        no_value(await element(r, sample_id, "x' OR '1'='2"), sample_id, named="x' OR '1'='2")
        no_value(await element(r, sample_id, '$1'), sample_id, named='$1')

    regions_world(scenario)


# --- 3.2 and 3.6: the 404s and the 400 ---


def test_no_such_element_two_of_them_or_one_without_a_mask_file_is_a_404_in_the_routes_words(regions_world):
    """3.2 and 9.3: no element with that id, two elements with it, or the element without `maskPath`: 404, in the
    words the route uses for a field with no value, then naming the element; a field the sample has not is 404 too
    (3.6)."""

    async def scenario(r: Regions) -> None:
        root = data_root(r)
        files(root, 'm1', 'dup-1', 'dup-2')
        dataset_id, ids = await make(
            r,
            'route-404',
            {
                'a.jpg': {
                    'masks': [
                        mask('m1', path=path_of('m1')),
                        mask('dup', path=path_of('dup-1')),
                        mask('dup', path=path_of('dup-2')),
                        {'id': 'no-file', 'label': 'cake'},
                    ],
                },
            },
        )
        sample_id = ids['a.jpg']
        for asked in ('nothing-here', 'dup', 'no-file'):
            no_value(await element(r, sample_id, asked), sample_id, named=asked)
        no_value(await element(r, sample_id, 'm1', field='absent.maskPath'), sample_id, 'absent.maskPath')

    regions_world(scenario)


def test_element_on_a_field_whose_value_is_no_list_is_a_400_after_the_access_check(regions_world):
    """3.6 and 9.3: `element` on a field holding a single mask, a text or a number is a 400 for someone who may open
    the dataset, and on a field holding null a 404 (a field the sample has not); someone who may not open it gets the
    missing sample's answer (as for a sample that does not exist), and not signed in is the route's 401, as without
    `element`."""

    async def scenario(r: Regions) -> None:
        root = data_root(r)
        files(root, 'single')
        dataset_id, ids = await make(
            r,
            'route-400',
            {'a.jpg': {'single': {'maskPath': path_of('single')}, 'note': 'a text', 'count': 3, 'nothing': None}},
        )
        sample_id = ids['a.jpg']
        for field in ('single.maskPath', 'note.maskPath', 'count.maskPath'):
            answer = await element(r, sample_id, 'm1', field=field)
            assert answer.status_code == 400, (field, answer.status_code, answer.text)
        no_value(await element(r, sample_id, 'm1', field='nothing.maskPath'), sample_id, 'nothing.maskPath')
        missing_sample = sample_id + 100_000
        stranger = await element(r, sample_id, 'm1', field='single.maskPath', user=POWER)
        nobody = await media(r, missing_sample, user=POWER, field='single.maskPath', element='m1')
        assert (stranger.status_code, stranger.json()) == (nobody.status_code, nobody.json())
        assert stranger.status_code == 404, stranger.text
        anonymous = await element(r, sample_id, 'm1', field='single.maskPath', user=None)
        assert anonymous.status_code == 401, anonymous.text

    regions_world(scenario)


@pytest.mark.parametrize(
    'field',
    ['masks.label', 'masks', 'filepath', 'outer.masks.maskPath', 'masks.maskPath.x', 'masks.id'],
)
def test_element_with_a_path_other_than_field_dot_maskpath_is_a_400(regions_world, field):
    """9.3: `element` is read only when the path is exactly `<field>.maskPath`: with the list's label, the list
    itself, the sample's own file, a list one level down, a step past `maskPath` or the id, it is a 400; the same
    element with `masks.maskPath` is that element's file."""

    async def scenario(r: Regions) -> None:
        root = data_root(r)
        digests = files(root, 'm1')
        dataset_id, ids = await make(
            r,
            'route-path',
            {
                'a.jpg': {
                    'masks': [mask('m1', path=path_of('m1'))],
                    'outer': {'masks': [mask('m1', path=path_of('m1'))]},
                },
            },
        )
        sample_id = ids['a.jpg']
        answer = await element(r, sample_id, 'm1', field=field)
        assert answer.status_code == 400, (field, answer.status_code, answer.text[:200])
        # 10.5: from the request's shape alone, before any row is read: the same for someone who may not open the
        # dataset, and for a sample that does not exist.
        stranger = await element(r, sample_id, 'm1', field=field, user=POWER)
        assert stranger.status_code == 400, ('a stranger', field, stranger.status_code, stranger.text[:200])
        missing = await element(r, sample_id + 100_000, 'm1', field=field)
        assert missing.status_code == 400, ('no such sample', field, missing.status_code, missing.text[:200])
        assert digest(await element(r, sample_id, 'm1')) == digests['m1']

    regions_world(scenario)


def test_an_element_whose_mask_path_is_no_text_has_none(regions_world):
    """10.16 (N1) and 10.10: the route answers an element's `maskPath` only when it is a text: one that is a number,
    an object, or an empty text is no file, the 404 of an element with no `maskPath` (the route's words, then the
    element); the element beside them with a text path is answered."""

    async def scenario(r: Regions) -> None:
        root = data_root(r)
        digests = files(root, 'm1')
        dataset_id, ids = await make(
            r,
            'route-path-kinds',
            {
                'a.jpg': {
                    'masks': [
                        mask('m1', path=path_of('m1')),
                        {'id': 'number-path', 'label': 'cake', 'maskPath': 7},
                        {'id': 'object-path', 'label': 'cake', 'maskPath': {'path': path_of('m1')}},
                        {'id': 'empty-path', 'label': 'cake', 'maskPath': ''},
                    ],
                },
            },
        )
        sample_id = ids['a.jpg']
        for asked in ('number-path', 'object-path', 'empty-path'):
            no_value(await element(r, sample_id, asked), sample_id, named=asked)
        assert digest(await element(r, sample_id, 'm1')) == digests['m1']

    regions_world(scenario)


def test_an_element_holding_a_nul_byte_is_a_400(regions_world):
    """10.16 (N2): an `element` holding a NUL byte is a 400 (not a 500), for a masks list as for a box field's
    masks."""

    async def scenario(r: Regions) -> None:
        root = data_root(r)
        files(root, 'm1', 'b1')
        dataset_id, ids = await make(
            r,
            'route-nul',
            {'a.jpg': {'masks': [mask('m1', path=path_of('m1'))], 'boxes': [box('b1', maskPath=path_of('b1'))]}},
        )
        for field, asked in ((FIELD, 'm\x001'), ('boxes.maskPath', '\x00')):
            answer = await element(r, ids['a.jpg'], asked, field=field)
            assert answer.status_code == 400, (field, repr(asked), answer.status_code, answer.text[:200])

    regions_world(scenario)


def test_the_access_rules_of_the_media_route_hold_for_element(regions_world):
    """3.3: who may ask is the media route's: a user who may not open the dataset gets, for an element that exists, the
    answer of a sample that does not exist; with a view share on the dataset the element's file is answered."""

    async def scenario(r: Regions) -> None:
        root = data_root(r)
        digests = files(root, 'm1')
        dataset_id, ids = await make(r, 'route-access', {'a.jpg': {'masks': [mask('m1', path=path_of('m1'))]}})
        sample_id = ids['a.jpg']
        refused = await element(r, sample_id, 'm1', user=POWER)
        nobody = await media(r, sample_id + 100_000, user=POWER, field=FIELD, element='m1')
        assert (refused.status_code, refused.json()) == (nobody.status_code, nobody.json())
        await r.share(dataset_id, POWER, 'view')
        assert digest(await element(r, sample_id, 'm1', user=POWER)) == digests['m1']

    regions_world(scenario)


def test_where_an_elements_path_may_point_is_the_media_routes_rule(regions_world):
    """3.3: an element whose path points outside the data root, or at a file that is not there, is answered as a single
    mask naming the same path is."""

    async def scenario(r: Regions) -> None:
        data_root(r)
        outside, missing = '../outside.png', 'masks/not-there.png'
        (r.folder / 'outside.png').write_bytes(picture(8, 1))
        dataset_id, ids = await make(
            r,
            'route-paths',
            {
                'a.jpg': {
                    'masks': [mask('out', path=outside), mask('gone', path=missing)],
                    'single_out': {'maskPath': outside},
                    'single_gone': {'maskPath': missing},
                },
            },
        )
        sample_id = ids['a.jpg']
        for element_id, single in (('out', 'single_out'), ('gone', 'single_gone')):
            answer = await element(r, sample_id, element_id)
            same = await media(r, sample_id, field=f'{single}.maskPath')
            assert answer.status_code == same.status_code != 200, (element_id, answer.text, same.text)
            assert answer.json() == same.json(), element_id

    regions_world(scenario)


# --- 3.4: a version ---


def test_with_a_version_the_route_reads_the_versions_list(regions_world):
    """3.4: with `version_id`, the element is looked up in the version's list: after the live list changes an
    element's file and drops another, the version still answers both as they were, and the live list answers its own."""

    async def scenario(r: Regions) -> None:
        root = data_root(r)
        digests = files(root, 'm1', 'm2', 'm2-new')
        dataset_id, ids = await make(
            r,
            'route-version',
            {'a.jpg': {'masks': [mask('m1', path=path_of('m1')), mask('m2', path=path_of('m2'))]}},
        )
        sample_id = ids['a.jpg']
        made = await post(r, f'/api/datasets/{dataset_id}/versions', {'name': 'v1'})
        assert made.status_code == 200, made.text
        version_id = made.json()['id']
        changed = await patch(r, dataset_id, sample_id, {'metadata': {'masks': [mask('m2', path=path_of('m2-new'))]}})
        assert changed.status_code == 200, changed.text

        assert digest(await element(r, sample_id, 'm1', version_id=version_id)) == digests['m1']
        assert digest(await element(r, sample_id, 'm2', version_id=version_id)) == digests['m2']
        assert digest(await element(r, sample_id, 'm2')) == digests['m2-new']
        no_value(await element(r, sample_id, 'm1'), sample_id)

    regions_world(scenario)


# --- 3.5: a mirror ---


async def follow_with_images(r: Regions, primary_id: int) -> tuple[int, dict[str, Any]]:
    """A follower of the primary dataset on this same server with its images option on, and this server's link to it
    (test_kinds_for_speed_spec.follow's way): its sync and its media reach the primary's real endpoints in process.
    Returns the link and the follower as created (its token)."""
    r.monkeypatch.setattr(follower_sync, 'require_free_space', AsyncMock())
    await r.database.execute("SELECT setval(pg_get_serial_sequence('users', 'id'), (SELECT max(id) FROM users))")
    created = await followers.create_follower(followers.FollowerCreate(name='lab'), user=ADMIN_USER)
    link_id = await r.database.fetchval(
        "INSERT INTO primary_links (url, token_encrypted, created_by) VALUES ('http://primary/api', $1, $2) "
        'RETURNING id',
        encrypt_secret(created['token']),
        ADMIN,
    )

    def connect(link: Any, instance: Optional[str] = None) -> httpx.AsyncClient:
        headers = {'Authorization': f"Bearer {decrypt_secret(link['token_encrypted'])}"}
        if instance:
            headers['X-Fridge-Instance'] = instance
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url=link['url'], headers=headers)

    r.monkeypatch.setattr(follower_sync, 'connect', connect)
    follower = await r.database.fetchval('SELECT id FROM followers')
    await followers.follow_dataset(follower, primary_id, followers.FollowOptions(images=True), user=ADMIN_USER)
    return link_id, created


def test_a_mirror_asks_its_primary_with_element_and_the_primary_answers_that_elements_file(regions_world):
    """3.5 and 6.3: the mirror's sync carries the list as it is; a mirror that cannot read the files asks its primary
    with `element` (the mirror's forward passes it, and the primary's route for followers takes it): each element's
    own file comes back through the mirror, and the primary's follower route answers it when asked directly."""

    async def scenario(r: Regions) -> None:
        root = data_root(r)
        digests = files(root, 'm1', 'm2', 'm3')
        masks = [
            mask(name, label, path=path_of(name)) for name, label in (('m1', 'cake'), ('m2', 'cup'), ('m3', 'tea'))
        ]
        primary_id, ids = await make(r, 'route-primary', {'a.jpg': {'masks': masks}})
        link_id, created = await follow_with_images(r, primary_id)
        await sync(r.database, link_id)
        mirror_id = await the_mirror(r, primary_id)
        assert await r.database.fetchval('SELECT images FROM mirrors WHERE dataset_id = $1', mirror_id) is True
        mirror_sample = await r.database.fetchval(
            'SELECT sample_id FROM mirror_samples WHERE dataset_id = $1 AND origin_id = $2',
            mirror_id,
            ids['a.jpg'],
        )
        carried = await r.database.fetchval("SELECT metadata -> 'masks' FROM samples WHERE id = $1", mirror_sample)
        assert carried == masks

        # The mirror cannot read the files itself (they are on the primary's disk).
        r.monkeypatch.setattr(main, '_readable_here', AsyncMock(return_value=False))
        r.monkeypatch.setattr(main, '_queue_media_cache', main._write_media_cache)
        main._primary_clients.clear()
        for name in ('m2', 'm3', 'm1'):
            assert digest(await element(r, mirror_sample, name)) == digests[name], name

        instance = await follower_sync.installation_id(r.database)
        direct = await r.client.get(
            f'/api/follower/datasets/{primary_id}/samples/{ids["a.jpg"]}/media',
            params={'field': FIELD, 'element': 'm2'},
            headers={'Authorization': f"Bearer {created['token']}", 'X-Fridge-Instance': instance},
        )
        assert digest(direct) == digests['m2']

    regions_world(scenario)
