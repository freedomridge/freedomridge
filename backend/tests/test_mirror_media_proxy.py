"""A mirror's media count as media at its primary: the primary's nginx gives a follower's request for an image
(`/api/follower/datasets/{id}/samples/{sid}/media`) the location of its own media route's limits, `media.conf`, and
every other path under `/api/follower/` keeps the general limit of `location /api/`.

Read from nginx.conf as nginx reads it: each location's body ends at its own closing brace (a one-line location
included), and nginx's choice of a location is followed step by step. No nginx runs here; the deploy checks the file
with `nginx -t` before every load (docs/DEPLOY_TO_AWS.md). Also the bound the docs rest on: a mirror's worker sends
its primary at most 100 forwards at once, so up to 5 workers stay under the media limits' connections."""

import re
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from fastapi.routing import APIRoute

from backend import follower_sync
from backend.crypto import encrypt_secret
from backend.routers import followers

ROOT = Path(__file__).resolve().parents[2]
MIRROR_MEDIA = '^/api/follower/datasets/[0-9]+/samples/[0-9]+/media/?$'
OWN_MEDIA = '^/api/samples/[0-9]+/media/?$'
MEDIA_INCLUDE = [('include', ['/etc/nginx/fridge/media.conf'])]
GENERAL_LIMIT = ('limit_req', ['zone=api_limit', 'burst=150', 'nodelay'])
MIRROR_MEDIA_PATHS = ['/api/follower/datasets/1/samples/2/media', '/api/follower/datasets/12/samples/3456/media/']

# A quoted string or a comment may hold braces and semicolons; anything else is a word or one of them.
TOKEN = re.compile(r"""\s+|#[^\n]*|'[^']*'|"[^"]*"|[{};]|[^\s{};'"]+""")


@dataclass
class Location:
    modifier: str  # '', '=', '^~', '~' or '~*'
    pattern: str
    body: list  # [(name, [arguments])]: its own directives, up to its own closing brace
    order: int  # its place among the server's locations, in the file's order


def parse(text: str) -> list:
    """Directives as nginx reads them: [(name, [arguments], children)], children None for a simple directive and
    the block's own directives, likewise, for a block."""
    stack: list = [[]]
    words: list = []
    for token in TOKEN.findall(text):
        if token.isspace() or token.startswith('#'):
            continue
        if token == ';':
            stack[-1].append((words[0], words[1:], None))
            words = []
        elif token == '{':
            block: list = []
            stack[-1].append((words[0], words[1:], block))
            stack.append(block)
            words = []
        elif token == '}':
            stack.pop()
        else:
            words.append(token)
    assert len(stack) == 1 and not words, 'nginx.conf did not parse: an unclosed block or a directive without ;'
    return stack[0]


def site_locations() -> list[Location]:
    """The locations of the site's HTTPS server, in the file's order, as `ops/nginx/render.sh` renders the template
    for a domain."""
    text = (ROOT / 'nginx.conf').read_text().replace('${DOMAIN_NAME}', 'primary.example')
    [http] = [children for name, _, children in parse(text) if name == 'http']
    site = [('listen', ['443', 'ssl'], None), ('server_name', ['primary.example'], None)]
    [server] = [children for name, _, children in http if name == 'server' and all(line in children for line in site)]
    locations: list[Location] = []
    for name, arguments, children in server:
        if name != 'location' or arguments[0].startswith('@'):  # a named location only answers an error
            continue
        modifier, pattern = arguments if len(arguments) == 2 else ('', arguments[0])
        body = [(directive, words) for directive, words, _ in children]
        locations.append(Location(modifier, pattern, body, len(locations)))
    return locations


def matches(location: Location, path: str) -> bool:
    """Whether a pattern location's pattern matches the path (`~` minds case, `~*` doesn't)."""
    flags = re.IGNORECASE if location.modifier == '~*' else 0
    return location.modifier in ('~', '~*') and re.search(location.pattern, path, flags) is not None


def chosen(locations: list[Location], path: str) -> Location | None:
    """The location nginx gives a request for `path`: an exact match; else the longest matching prefix, when it is a
    `^~` one; else the first pattern location in the file's order that matches; else the longest matching prefix."""
    for location in locations:
        if location.modifier == '=' and location.pattern == path:
            return location
    longest = max(
        (location for location in locations if location.modifier in ('', '^~') and path.startswith(location.pattern)),
        key=lambda location: len(location.pattern),
        default=None,
    )
    if longest is not None and longest.modifier == '^~':
        return longest
    return next((location for location in locations if matches(location, path)), longest)


def pattern_location(locations: list[Location], pattern: str) -> Location:
    found = [location for location in locations if location.modifier == '~' and location.pattern == pattern]
    assert len(found) == 1, f'nginx.conf has {len(found)} locations `~ {pattern}` in the site server, not one'
    return found[0]


def test_a_one_line_location_is_read_up_to_its_own_brace():
    """The primary's own media location is written on one line: its body is its include, and nothing of the block
    after it."""
    assert pattern_location(site_locations(), OWN_MEDIA).body == MEDIA_INCLUDE


def test_the_mirror_media_location_includes_the_media_limits_and_nothing_else():
    """The same media.conf as the primary's own media route, so the two paths can't drift apart, in the location
    right after that route's. media.conf sets a request limit and a connection limit of its own, so neither of the
    general ones applies there."""
    locations = site_locations()
    mirror = pattern_location(locations, MIRROR_MEDIA)
    assert mirror.body == MEDIA_INCLUDE
    assert mirror.order == pattern_location(locations, OWN_MEDIA).order + 1
    media = [directive for directive, _, _ in parse((ROOT / 'ops/nginx/media.conf').read_text())]
    assert 'limit_req' in media and 'limit_conn' in media


@pytest.mark.parametrize('path', MIRROR_MEDIA_PATHS)
def test_nginx_chooses_the_media_limits_for_a_mirror_s_media_path(path):
    locations = site_locations()
    mirror = pattern_location(locations, MIRROR_MEDIA)
    # What makes nginx choose it: its pattern matches the path ...
    assert matches(mirror, path)
    # ... no prefix location of the kind that stops the search (`^~`) covers /api/follower/ or the path ...
    stopping = [location.pattern for location in locations if location.modifier == '^~']
    assert [prefix for prefix in stopping if '/api/follower/'.startswith(prefix) or path.startswith(prefix)] == []
    # ... and no pattern location before it in the file matches the path.
    assert [location.pattern for location in locations[: mirror.order] if matches(location, path)] == []
    assert chosen(locations, path) is mirror


@pytest.mark.parametrize('path', ['/api/samples/7/media', '/api/samples/7/media/'])
def test_the_primary_s_own_media_route_keeps_its_location(path):
    locations = site_locations()
    assert chosen(locations, path) is pattern_location(locations, OWN_MEDIA)


def other_follower_paths() -> list[str]:
    """Every other route of the follower endpoints, with a number for each id, and paths near the media one."""
    media = '/follower/datasets/{dataset_id}/samples/{sample_id}/media'
    routes = {route.path for route in followers.router.routes if isinstance(route, APIRoute)}
    assert media in routes and '/follower/datasets/{dataset_id}/blocks/samples' in routes
    near = [
        '/api/follower/datasets/1/samples/2',
        '/api/follower/datasets/1/samples/media',
        '/api/follower/datasets/1/samples/2/media/extra',
        '/api/follower/datasets/1/samples/2/media2',
        '/api/follower/datasets/one/samples/2/media',
        '/api/follower/datasets/1/samples/two/media',
        '/api/follower/x/datasets/1/samples/2/media',
    ]
    return sorted('/api' + re.sub(r'\{[a-z_]+\}', '1', route) for route in routes - {media}) + near


@pytest.mark.parametrize('path', other_follower_paths())
def test_every_other_follower_path_keeps_the_general_limit(path):
    """Taken by no pattern location, it falls to `location /api/`: 50 requests a second, and the server's 100
    connections a client (`limit_conn per_ip 100`, which that location doesn't replace)."""
    locations = site_locations()
    assert [location.pattern for location in locations if matches(location, path)] == []
    general = chosen(locations, path)
    assert general is not None and (general.modifier, general.pattern) == ('', '/api/')
    assert GENERAL_LIMIT in general.body
    assert 'limit_conn' not in [directive for directive, _ in general.body]


def test_a_mirror_s_forwards_stay_under_the_media_connections_with_up_to_5_workers(monkeypatch):
    """A mirror's media forwards share one client a primary in each worker (backend/main.py), and that client holds at
    most 100 connections, with 20 kept idle: httpx's defaults, named in follower_sync.connect. So up to 5 workers stay
    under the connections media.conf gives one client, and a sixth would pass them (docs/FOLLOWERS.md)."""
    made: list = []
    real = httpx.AsyncClient

    def recorded(**options):
        made.append(options)
        return real(**options)

    monkeypatch.setattr(httpx, 'AsyncClient', recorded)  # the module follower_sync makes its client with
    follower_sync.connect({'url': 'https://primary.example/api', 'token_encrypted': encrypt_secret('token')}, 'here')
    [options] = made
    limits = options['limits']
    assert (limits.max_connections, limits.max_keepalive_connections) == (100, 20)
    media = parse((ROOT / 'ops/nginx/media.conf').read_text())
    [connections] = [words for name, words, _ in media if name == 'limit_conn']
    assert connections[0] == 'media_conn'
    assert 5 * limits.max_connections <= int(connections[1]) < 6 * limits.max_connections
