"""Rule 1 of the g16 contract (a mirror's media count as media at its primary), and the wait rule 3 keeps, held on
the repository's nginx configuration. Written from the contract, not from the change; the mirror's side (rule 2) is
test_mirror_media_spec_refusal.py.

A mirror that can't read an image asks its primary at `/api/follower/datasets/{id}/samples/{sid}/media`. Rule 1: the
primary's nginx gives that path the media route's limits and settings with one more location that includes the same
`ops/nginx/media.conf`, its pattern closed at both ends and taking digits only. nginx chooses it when (1) its pattern
matches the path, (2) no location of the kind that stops the search (`^~`) covers `/api/follower/`, and (3) no pattern
location before it in the file matches the path. Every other path under `/api/follower/` keeps the general limit of
`location /api/`, and `/api/samples/{id}/media` stays as it is. Pinned after the spec tests: the location stands at
the top level of the 443 server, directly after the samples' media location, written over several lines, and holds
exactly one directive, the same include.

The configuration is read here as nginx reads it: words, quoted strings, comments and blocks, so a location's body
ends at its own closing brace whether it is written on one line or several. `${DOMAIN_NAME}` is filled in as
ops/nginx/render.sh fills it, and an include under `/etc/nginx/fridge/` is the file of that name in ops/nginx/
(docker-compose.prod.yml mounts it there; test_nginx_config.py holds the mount). The location nginx picks for a path
follows nginx's order: an exact (`=`) match; else the longest matching prefix, final when it is `^~`; else the first
pattern location in the file that matches; else that longest prefix. A directive nginx inherits only into a level that
sets none of it (`limit_req`, `limit_conn`) is read from the location, else the server, else the http block.
"""

import ast
import re
from dataclasses import dataclass
from pathlib import Path

import pytest

from backend import follower_sync
from backend.crypto import encrypt_secret

ROOT = Path(__file__).resolve().parents[2]
MOUNTED = '/etc/nginx/fridge/'
MEDIA_CONF = MOUNTED + 'media.conf'
DOMAIN = 'demo.example'

# Rule 1's pattern, as the contract writes it.
MIRROR_MEDIA_PATTERN = r'^/api/follower/datasets/[0-9]+/samples/[0-9]+/media/?$'
MIRROR_MEDIA_PATHS = (
    '/api/follower/datasets/1/samples/2/media',
    '/api/follower/datasets/1/samples/2/media/',
    '/api/follower/datasets/123/samples/2147483647/media',
)
# Close to the mirror's media path and not it (the pattern is closed at both ends and takes digits only): each falls to
# `location /api/` as today.
NEAR_MISSES = (
    '/api/follower/datasets/1/samples/2/media/extra',
    '/api/follower/datasets/1/samples/2/mediax',
    '/api/follower/datasets/1/samples/2/media.jpg',
    '/api/follower/datasets/x/samples/2/media',
    '/api/follower/datasets/1/samples/two/media',
    '/api/follower/datasets/-1/samples/2/media',
    '/api/follower/datasets/1/samples/media',
    '/api/follower/datasets/1/samples/2',
    '/api/x/api/follower/datasets/1/samples/2/media',
)
# The media route of the primary's own images, as it is today (background 2).
SAMPLES_MEDIA_PATTERN = r'^/api/samples/[0-9]+/media/?$'
SAMPLES_MEDIA_PATHS = ('/api/samples/5/media', '/api/samples/5/media/', '/api/samples/2147483647/media')


@dataclass
class Directive:
    name: str
    args: list[str]
    block: list['Directive'] | None


@dataclass
class Location:
    modifier: str  # '' (a plain prefix), '=', '^~', '~' or '~*'
    pattern: str
    body: list[Directive]
    place: int  # its place among the server's locations, in the file's order


def tokens(text: str) -> list[tuple[str, str]]:
    """(kind, value) of each token as nginx reads a file: 'word' (quotes taken off), '{', '}' or ';'. A comment runs
    from a `#` that starts a token to the end of its line; `${name}` stays inside its word."""
    out: list[tuple[str, str]] = []
    i = 0
    while i < len(text):
        char = text[i]
        if char.isspace():
            i += 1
        elif char == '#':
            end = text.find('\n', i)
            i = len(text) if end == -1 else end
        elif char in '{};':
            out.append((char, char))
            i += 1
        elif char in '\'"':
            end = i + 1
            while text[end] != char:
                end += 2 if text[end] == '\\' else 1
            out.append(('word', text[i + 1 : end]))
            i = end + 1
        else:
            end = i
            while end < len(text) and not text[end].isspace() and text[end] not in ';{}':
                end += 1
            while end < len(text) and text[end] == '{' and text[end - 1] == '$':
                end = text.index('}', end) + 1
                while end < len(text) and not text[end].isspace() and text[end] not in ';{}':
                    end += 1
            out.append(('word', text[i:end]))
            i = end
    return out


def parse(text: str) -> list[Directive]:
    """The directives of a configuration text, each block's own directives inside it."""
    stack: list[list[Directive]] = [[]]
    words: list[str] = []
    for kind, value in tokens(text):
        if kind == 'word':
            words.append(value)
        elif kind == ';':
            assert words, 'an empty directive in the configuration'
            stack[-1].append(Directive(words[0], words[1:], None))
            words = []
        elif kind == '{':
            assert words, 'a block without a directive in the configuration'
            block: list[Directive] = []
            stack[-1].append(Directive(words[0], words[1:], block))
            stack.append(block)
            words = []
        else:
            assert len(stack) > 1 and not words, 'an unbalanced } in the configuration'
            stack.pop()
    assert len(stack) == 1 and not words, 'the configuration ends inside a block or a directive'
    return stack[0]


def read(path: Path) -> list[Directive]:
    return parse(path.read_text(encoding='utf-8').replace('${DOMAIN_NAME}', DOMAIN))


def expanded(directives: list[Directive]) -> list[Directive]:
    """The directives with each include of a file the repository ships (under /etc/nginx/fridge/) in its place."""
    out: list[Directive] = []
    for directive in directives:
        if directive.name == 'include' and directive.args[0].startswith(MOUNTED):
            out.extend(expanded(read(ROOT / 'ops' / 'nginx' / directive.args[0][len(MOUNTED) :])))
        else:
            out.append(directive)
    return out


def http_block() -> list[Directive]:
    [http] = [directive for directive in read(ROOT / 'nginx.conf') if directive.name == 'http']
    assert http.block is not None
    return http.block


def site() -> list[Directive]:
    """The body of the server that answers the site: it listens on 443 under the domain's name."""
    found = []
    for directive in http_block():
        if directive.name != 'server' or directive.block is None:
            continue
        listens = [d.args for d in directive.block if d.name == 'listen']
        names = [d.args for d in directive.block if d.name == 'server_name']
        if any(args[0] == '443' for args in listens) and any(DOMAIN in args for args in names):
            found.append(directive.block)
    assert len(found) == 1, f'expected one server on 443 named {DOMAIN}, found {len(found)}'
    return found[0]


def locations() -> list[Location]:
    """The site's locations in the file's order, named ones (`@name`) left out: nginx never chooses those for a path."""
    out: list[Location] = []
    for directive in site():
        if directive.name != 'location' or directive.args[0].startswith('@'):
            continue
        args = directive.args
        modifier, pattern = (args[0], args[1]) if len(args) == 2 else ('', args[0])
        out.append(Location(modifier, pattern, directive.block or [], len(out)))
    return out


def is_pattern(location: Location) -> bool:
    return location.modifier in ('~', '~*')


def pattern_matches(location: Location, path: str) -> bool:
    return bool(re.search(location.pattern, path, re.IGNORECASE if location.modifier == '~*' else 0))


def chosen(path: str) -> Location | None:
    """The location nginx picks for a request of this path."""
    every = locations()
    for location in every:
        if location.modifier == '=' and location.pattern == path:
            return location
    prefixes = [loc for loc in every if loc.modifier in ('', '^~') and path.startswith(loc.pattern)]
    longest = max(prefixes, key=lambda loc: len(loc.pattern), default=None)
    if longest is not None and longest.modifier == '^~':
        return longest
    return next((loc for loc in every if is_pattern(loc) and pattern_matches(loc, path)), longest)


def includes_media_conf(location: Location) -> bool:
    return any(d.name == 'include' and d.args == [MEDIA_CONF] for d in location.body)


def in_force(name: str, location: Location) -> list[list[str]]:
    """The arguments of each `name` directive in force in a location: its own, else the server's, else the http
    block's (nginx inherits `limit_req` and `limit_conn` only into a level that sets none)."""
    for level in (location.body, site(), http_block()):
        found = [d.args for d in expanded(level) if d.name == name]
        if found:
            return found
    return []


def zone(name: str) -> dict[str, str]:
    """The `key=value` arguments of the limit zone of this name, defined in the http block."""
    for directive in expanded(http_block()):
        if directive.name in ('limit_req_zone', 'limit_conn_zone'):
            options = dict(arg.split('=', 1) for arg in directive.args if '=' in arg)
            if options.get('zone', '').split(':')[0] == name:
                return options
    raise AssertionError(f'no limit zone {name} in nginx.conf')


def request_limit(location: Location) -> tuple[dict[str, str], set[str]]:
    """The one `limit_req` in force in a location: its `key=value` options, and its bare flags (`nodelay`)."""
    [args] = in_force('limit_req', location)
    return dict(arg.split('=', 1) for arg in args if '=' in arg), {arg for arg in args if '=' not in arg}


def mirror_media_location() -> Location:
    """The pattern location written for the mirror's media path: it matches the path and includes media.conf."""
    found = [
        loc
        for loc in locations()
        if is_pattern(loc) and includes_media_conf(loc) and pattern_matches(loc, MIRROR_MEDIA_PATHS[0])
    ]
    assert len(found) == 1, (
        f'expected one pattern location that matches {MIRROR_MEDIA_PATHS[0]} and includes {MEDIA_CONF} (rule 1), '
        f'found {[loc.pattern for loc in found]}'
    )
    return found[0]


def samples_media_location() -> Location:
    [location] = [loc for loc in locations() if loc.modifier == '~' and loc.pattern == SAMPLES_MEDIA_PATTERN]
    return location


def follower_paths() -> list[str]:
    """A path for every route of the follower API (`/api/follower/...`) but the mirror's media route, ids as digits."""
    tree = ast.parse((ROOT / 'backend' / 'routers' / 'followers.py').read_text(encoding='utf-8'))
    routes: list[str] = []
    for node in ast.walk(tree):  # each `@router.<method>('<path>', ...)`
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.args):
            continue
        owner, first = node.func.value, node.args[0]
        if isinstance(owner, ast.Name) and owner.id == 'router' and isinstance(first, ast.Constant):
            if isinstance(first.value, str) and first.value.startswith('/follower/'):
                routes.append(first.value)
    media = '/follower/datasets/{dataset_id}/samples/{sample_id}/media'
    assert media in routes, 'the mirror media route moved: this test reads the follower routes from followers.py'
    others = sorted({'/api' + re.sub(r'\{[^}]*\}', '12', route) for route in routes if route != media})
    assert len(others) >= 10, others
    return others


def test_a_location_is_read_up_to_its_own_closing_brace():
    """The reading this file relies on: a location written on one line ends at its own brace, not the next block's."""
    text = """
    server {
        listen 443 ssl;
        location @named { return 429 '{"detail": "a } inside quotes"}'; }  # a comment with a } in it
        location ~ ^/one/?$ { include /etc/nginx/fridge/media.conf; }
        location ~ ^/two/?$ {
            limit_req zone=api_limit burst=150 nodelay;
            proxy_read_timeout 600s;
        }
        location ~ ^/three/?$ { include /etc/nginx/fridge/media.conf; }
    }
    """
    [server] = parse(text)
    assert server.block is not None
    bodies = {d.args[-1]: [(x.name, x.args) for x in d.block or []] for d in server.block if d.name == 'location'}
    assert bodies == {
        '@named': [('return', ['429', '{"detail": "a } inside quotes"}'])],
        '^/one/?$': [('include', [MEDIA_CONF])],
        '^/two/?$': [
            ('limit_req', ['zone=api_limit', 'burst=150', 'nodelay']),
            ('proxy_read_timeout', ['600s']),
        ],
        '^/three/?$': [('include', [MEDIA_CONF])],
    }
    assert [d.name for d in parse('server_name ${DOMAIN_NAME};')] == ['server_name']


def test_the_mirror_media_location_is_written_with_the_contract_pattern():
    """Rule 1: closed at both ends, digits only, case-sensitive: `location ~ <the contract's pattern>`."""
    location = mirror_media_location()
    assert (location.modifier, location.pattern) == ('~', MIRROR_MEDIA_PATTERN)


def test_its_pattern_matches_the_mirror_media_path_and_its_location_includes_media_conf():
    """Rule 1, the first thing the test holds."""
    location = mirror_media_location()
    assert includes_media_conf(location)
    assert [path for path in MIRROR_MEDIA_PATHS if not pattern_matches(location, path)] == []
    assert [path for path in NEAR_MISSES if pattern_matches(location, path)] == []


def test_no_location_that_stops_the_search_covers_api_follower():
    """Rule 1, the second thing: a `^~` prefix that covers the path would end nginx's search before the patterns."""
    follower = '/api/follower/'
    covering = [
        loc.pattern
        for loc in locations()
        if loc.modifier == '^~' and (follower.startswith(loc.pattern) or loc.pattern.startswith(follower))
    ]
    assert covering == []


def test_no_earlier_pattern_location_matches_the_mirror_media_path():
    """Rule 1, the third thing: nginx takes the first pattern location in the file that matches."""
    mirror = mirror_media_location()
    earlier = [
        (loc.pattern, path)
        for loc in locations()[: mirror.place]
        if is_pattern(loc)
        for path in MIRROR_MEDIA_PATHS
        if pattern_matches(loc, path)
    ]
    assert earlier == []


def test_nginx_gives_the_mirror_media_path_the_media_limits():
    """Rule 1 as nginx applies it: the path gets the media location, and both of background 3's refusals end for it
    (the general request limit refusing at once, and the 100 connections a client the http block sets)."""
    mirror = mirror_media_location()
    assert [path for path in MIRROR_MEDIA_PATHS if chosen(path) != mirror] == []
    options, flags = request_limit(mirror)
    assert (options.get('zone'), 'nodelay' in flags) == ('media_limit', False)
    assert in_force('limit_conn', mirror) == [['media_conn', '512']]


def test_the_mirror_media_location_stands_after_the_media_route_written_over_several_lines():
    """Pinned after the spec tests: the location stands directly after the samples' media location and is written over
    several lines (the helper of test_timeout_budgets.py reads a one-line location's body on into the next block). The
    rest of this file reads either layout alike; this test holds the layout itself."""
    mirror, samples = mirror_media_location(), samples_media_location()
    assert mirror.place == samples.place + 1
    text = (ROOT / 'nginx.conf').read_text(encoding='utf-8')
    opening = rf'\s*location\s+~\s+{re.escape(mirror.pattern)}\s*\{{'
    lines = [line for line in text.splitlines() if re.match(opening, line)]
    assert len(lines) == 1 and re.fullmatch(opening + r'\s*(#.*)?', lines[0]), lines


def test_the_mirror_media_location_holds_what_the_media_route_holds():
    """Rule 1: the media route's limits and settings, through the same include, so the two paths can't drift apart.
    Pinned after the spec tests: exactly one directive, that include."""
    mirror, samples = mirror_media_location(), samples_media_location()
    assert [(d.name, d.args) for d in mirror.body] == [('include', [MEDIA_CONF])]
    assert [(d.name, d.args) for d in mirror.body] == [(d.name, d.args) for d in samples.body]


def test_the_media_route_of_the_primary_s_own_images_is_as_today():
    """`/api/samples/{id}/media` still gets media.conf: 200 requests a second for one client, the first 400 at once, up
    to 3,000 waiting (delayed, not refused), 512 connections (background 2)."""
    samples = samples_media_location()
    assert [(d.name, d.args) for d in samples.body] == [('include', [MEDIA_CONF])]
    assert [path for path in SAMPLES_MEDIA_PATHS if chosen(path) != samples] == []
    options, flags = request_limit(samples)
    assert (options, flags) == ({'zone': 'media_limit', 'burst': '3000', 'delay': '400'}, set())
    assert zone('media_limit')['rate'] == '200r/s'
    assert in_force('limit_conn', samples) == [['media_conn', '512']]


@pytest.mark.parametrize('path', [*follower_paths(), *NEAR_MISSES])
def test_another_path_under_api_follower_keeps_the_general_limit(path):
    """Taken by no pattern location, it falls to `location /api/`: 50 requests a second, 150 at once, the rest refused
    at once, and 100 connections a client (background 3)."""
    assert [loc.pattern for loc in locations() if is_pattern(loc) and pattern_matches(loc, path)] == []
    location = chosen(path)
    assert location is not None and (location.modifier, location.pattern) == ('', '/api/')
    options, flags = request_limit(location)
    assert (options, flags) == ({'zone': 'api_limit', 'burst': '150'}, {'nodelay'})
    assert zone('api_limit')['rate'] == '50r/s'
    assert in_force('limit_conn', location) == [['per_ip', '100']]


async def test_the_mirror_waits_for_its_primary_longer_than_the_media_limits_delay():
    """Rule 3: with rule 1 a forward may wait at the primary, up to 3,000 at 200 a second (15 s). The mirror's client
    for its primary waits longer than that for an answer and for a free connection, so a wait is not an error."""
    options, _ = request_limit(samples_media_location())
    rate = zone(options['zone'])['rate']
    assert rate.endswith('r/s'), rate
    longest = int(options['burst']) / int(rate[: -len('r/s')])
    link = {'url': 'http://primary.invalid/api', 'token_encrypted': encrypt_secret('a follower token')}
    async with follower_sync.connect(link, 'an installation') as client:
        waits = {'read': client.timeout.read, 'pool': client.timeout.pool}
    assert {kind: wait for kind, wait in waits.items() if wait is not None and wait <= longest} == {}
