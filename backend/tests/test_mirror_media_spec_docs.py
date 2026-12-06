"""Rule 5 of the g16 contract (a mirror's media count as media at its primary), checked lightly in the docs' text.
Written from the contract, not from the change; the behaviour is test_mirror_media_spec_config.py and
test_mirror_media_spec_refusal.py.

How "lightly" is read. A paragraph is a run of lines with no blank line between them (a list without blank lines is
one paragraph), outside fenced code; each check asks that one paragraph name what the rule asks, each part by any of
a few words, case aside:
- docs/FOLLOWERS.md: a primary serves a mirror's images under the media limits (a paragraph names a mirror and the
  media limits, `media.conf` or "media limit"); one mirror's viewers and any other client at its address share one
  client's budget there (a paragraph names a mirror, sharing, the address and the budget or limit); an install with a
  proxy of its own gives that path its media limits too (a paragraph names the path,
  `/api/follower/datasets/.../samples/.../media` with any placeholders, and a proxy); a mirror sends at most 100
  forwards a worker, so up to 5 workers stay under the 512 connections (a paragraph names 100, 512, 5 and workers).
- docs/UPGRADING.md: rule 1 comes with the primary's release and its proxy rendered and loaded again (a paragraph names
  the primary, its proxy, rendering or loading it, a mirror, and its images or media); rule 2 comes with the mirror's
  own release (a paragraph names a mirror, the primary, and the refusal it passes on: 429 or 503).
- CHANGELOG.md, in the notes newer than 3.0.0 (above its heading, so they read the same before and after the release
  that carries them is cut): a paragraph names a mirror and the media limits or the primary's proxy (rule 1), and one
  names a mirror and 429 or 503 (rule 2).
- Pinned after the spec tests: the docs say the SDK asks again by itself after a 429 and not after a 503 (a paragraph
  of docs/FOLLOWERS.md, docs/UPGRADING.md or docs/SDK.md names a mirror, the SDK, 429, 503, and asking again or a
  retry).
Which words a sentence uses, where on the page it stands, and how much more it says are not checked.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MIRROR = r'mirror|follower'
MEDIA_LIMITS = r'media\.conf|media limit'
MIRROR_MEDIA_PATH = r'/api/follower/datasets/\S+/samples/\S+/media'


def paragraphs(name: str) -> list[str]:
    """The paragraphs of a file, outside fenced code."""
    found, current, fenced = [], [], False
    for line in (ROOT / name).read_text(encoding='utf-8').splitlines():
        if line.lstrip().startswith(('```', '~~~')):
            fenced = not fenced
            continue
        if fenced:
            continue
        if line.strip():
            current.append(line)
        elif current:
            found.append('\n'.join(current))
            current = []
    if current:
        found.append('\n'.join(current))
    return found


def newer_than_3_0_0() -> list[str]:
    """The paragraphs of CHANGELOG.md above the 3.0.0 release's heading."""
    text = (ROOT / 'CHANGELOG.md').read_text(encoding='utf-8')
    heading = re.search(r'^## 3\.0\.0 \(', text, re.MULTILINE)
    assert heading, 'CHANGELOG.md has no 3.0.0 heading'
    return [part.strip() for part in re.split(r'\n\s*\n', text[: heading.start()]) if part.strip()]


def one_names_all(found: list[str], *wanted: str) -> bool:
    return any(all(re.search(pattern, paragraph, re.IGNORECASE) for pattern in wanted) for paragraph in found)


def test_followers_says_a_primary_serves_a_mirror_s_images_under_the_media_limits():
    assert one_names_all(paragraphs('docs/FOLLOWERS.md'), MIRROR, MEDIA_LIMITS)


def test_followers_says_a_mirror_s_viewers_and_its_address_share_one_budget():
    assert one_names_all(paragraphs('docs/FOLLOWERS.md'), MIRROR, r'shar', r'address|\bIP\b', r'budget|limit')


def test_followers_says_a_proxy_of_one_s_own_gives_the_mirror_s_media_path_the_media_limits():
    assert one_names_all(paragraphs('docs/FOLLOWERS.md'), MIRROR_MEDIA_PATH, r'proxy|nginx')


def test_followers_says_up_to_5_workers_of_100_forwards_stay_under_512_connections():
    assert one_names_all(paragraphs('docs/FOLLOWERS.md'), r'\b100\b', r'\b512\b', r'\b5\b|\bfive\b', r'worker')


def test_upgrading_says_the_media_limits_come_with_the_primary_s_release_and_proxy():
    assert one_names_all(
        paragraphs('docs/UPGRADING.md'),
        r'primary',
        r'proxy|nginx',
        r'render|load',
        MIRROR,
        r'media|image|thumbnail',
    )


def test_upgrading_says_the_refusal_comes_with_the_mirror_s_own_release():
    assert one_names_all(paragraphs('docs/UPGRADING.md'), MIRROR, r'primary', r'\b429\b|\b503\b')


def test_the_changelog_names_both_rules():
    notes = newer_than_3_0_0()
    assert one_names_all(notes, MIRROR, MEDIA_LIMITS + r'|proxy|nginx'), 'rule 1: the media limits'
    assert one_names_all(notes, MIRROR, r'\b429\b|\b503\b'), 'rule 2: the refusal passed on'


def test_the_docs_say_the_sdk_asks_again_after_a_429_and_not_after_a_503():
    found = [part for name in ('docs/FOLLOWERS.md', 'docs/UPGRADING.md', 'docs/SDK.md') for part in paragraphs(name)]
    assert one_names_all(found, MIRROR, r'\bSDK\b', r'\b429\b', r'\b503\b', r'again|retr')
