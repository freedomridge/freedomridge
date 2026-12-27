"""The local CI (scripts/ci_local.sh) and the public one (.github/workflows/ci.yml) test what an installation has, a
database with its shared memory and a clone with its newest release, and on ports no other program is given."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILES = ('docker-compose.yml', 'docker-compose.prod.yml', 'docker-compose.try.yml')
SYSTEM_PORTS_FROM = 32768  # Linux's net.ipv4.ip_local_port_range, where it is not changed: 32768 to 60999


def database_starts(commands: str) -> list[str]:
    """The `docker run` commands that start a database (they name one), each on one line."""
    return [run for run in re.findall(r'docker run .*', re.sub(r'\\\n\s*', ' ', commands)) if 'POSTGRES_DB=' in run]


def test_the_tests_databases_have_an_installations_shared_memory():
    """A statement the planner runs as a parallel hash join fails with "could not resize shared memory segment" where
    /dev/shm is too small. Docker's own 64 MB is; the compose files give an installation's database more."""
    installed = {
        name: yaml.safe_load((ROOT / name).read_text())['services']['db'].get('shm_size') for name in COMPOSE_FILES
    }
    assert len(set(installed.values())) == 1 and None not in installed.values(), installed
    figure = installed[COMPOSE_FILES[0]]

    jobs = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())['jobs']
    assert not [name for name, job in jobs.items() if 'services' in job], (
        'a database started another way: check it here'
    )
    starts = {
        f'ci.yml, {name}': database_starts('\n'.join(step.get('run', '') for step in job['steps']))
        for name, job in jobs.items()
    }
    starts['scripts/ci_local.sh'] = database_starts((ROOT / 'scripts/ci_local.sh').read_text())
    starts['CONTRIBUTING.md'] = database_starts((ROOT / 'CONTRIBUTING.md').read_text())
    given = {
        where: [re.findall(r'--shm-size[= ](\S+)', command) for command in commands]
        for where, commands in starts.items()
        if commands
    }
    assert given == {
        where: [[figure]]
        for where in (
            'ci.yml, backend-tests',
            'ci.yml, e2e',
            'ci.yml, db-recovery',
            'scripts/ci_local.sh',
            'CONTRIBUTING.md',
        )
    }


# --- ports ---------------------------------------------------------------------------------------------------------


def local_run_ports() -> dict[str, list[int]]:
    """By its two digits, every port a run of scripts/ci_local.sh with nine shards listens on, its first shard's
    database first: the script's own lines, run for each pair of digits."""
    script = (ROOT / 'scripts/ci_local.sh').read_text()
    choosing = script[script.index('P=${CI_LOCAL_PORT') : script.index('for port in "$DBPORT"')]
    every = f'for CI_LOCAL_PORT in $(seq -w 0 99); do\n{choosing}\necho $P $DBPORT $SHARD_PORTS $APIPORT $FEPORT; done'
    printed = subprocess.run(
        ['bash', '-c', every],
        env={**os.environ, 'CI_LOCAL_SHARDS': '9'},
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return {digits: [int(port) for port in ports] for digits, *ports in map(str.split, printed.splitlines())}


def test_no_port_of_the_tests_is_one_the_system_hands_out():
    """Linux gives a port of that range to any program that asks for none in particular. One held the database's port
    on a runner of the public CI, and the job failed before any test."""
    runs = local_run_ports()
    every = [port for ports in runs.values() for port in ports]
    assert len(every) == len(set(every)) == 100 * 11  # two runs with other digits share none
    assert max(every) < SYSTEM_PORTS_FROM

    jobs = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())['jobs']
    used = {}
    for name, job in jobs.items():
        starts = database_starts('\n'.join(step.get('run', '') for step in job['steps']))
        if starts:
            published = re.findall(r' -p (?:[\d.]+:)?(\d+):5432 ', '\n'.join(starts))
            asked = re.findall(r'@(?:127\.0\.0\.1|localhost):(\d+)/', str(job))
            assert published and asked, name
            used[f'ci.yml, {name}'] = {int(port) for port in published + asked}
    by_hand = re.findall(r'^PORT=(\d+)$', (ROOT / 'CONTRIBUTING.md').read_text(), re.M)
    used['CONTRIBUTING.md'] = {int(port) for port in by_hand}
    assert {where: len(ports) for where, ports in used.items()} == dict.fromkeys(used, 1), used  # one port a job
    assert max(port for ports in used.values() for port in ports) < SYSTEM_PORTS_FROM, used
    # The suite's own database is the local run's first one, for the digits its port ends in.
    for where in ('ci.yml, backend-tests', 'CONTRIBUTING.md'):
        [port] = used[where]
        assert port == runs[f'{port % 100:02}'][0], where


# --- a clone without the newest release's tag ----------------------------------------------------------------------

RELEASED = '# Changelog\n\n## 1.2.0 (2026-01-02)\n\n- Notes.\n\n## 1.1.0 (2026-01-01)\n'
GOING_ON = RELEASED.replace('## 1.2.0', '## Unreleased\n\n- More.\n\n## 1.2.0', 1)


@pytest.mark.parametrize(
    ('version', 'changelog', 'tags', 'refused'),
    [
        pytest.param('1.2.0', GOING_ON, ['v1.1.0'], True, id='the newest release has no tag here'),
        pytest.param('1.2.0', GOING_ON, [], True, id='no release has a tag here'),
        pytest.param('1.2.0', GOING_ON, ['v1.1.0', 'v1.2.0'], False, id='the newest release has its tag'),
        pytest.param('1.2.0', RELEASED, ['v1.1.0'], False, id='the release is being cut'),
        pytest.param('1.3.0', GOING_ON, ['v1.1.0'], False, id='the changelog does not name the version yet'),
    ],
)
def test_a_local_run_refuses_a_clone_without_the_newest_releases_tag(tmp_path, version, changelog, tags, refused):
    """The real script, on a small repository whose ci.yml is not the one it follows. A run that is not refused for the
    tag so stops at the script's next check, before it installs, builds or starts anything."""
    source = tmp_path / 'source'
    (source / 'scripts').mkdir(parents=True)
    (source / '.github/workflows').mkdir(parents=True)
    shutil.copy(ROOT / 'scripts/ci_local.sh', source / 'scripts/ci_local.sh')
    (source / '.github/workflows/ci.yml').write_text('jobs: {}\n')
    (source / 'VERSION').write_text(f'{version}\n')
    (source / 'CHANGELOG.md').write_text(changelog)
    # This suite may itself run under the script: none of its settings, nor git's or the user's, reach the run below.
    env = {name: value for name, value in os.environ.items() if not name.startswith(('CI_LOCAL_', 'GIT_'))}
    env['GIT_CONFIG_GLOBAL'] = os.devnull
    identity = ['-c', 'user.name=ci', '-c', 'user.email=ci@example.invalid']
    for command in (
        ['init', '-q'],
        ['add', '.'],
        [*identity, 'commit', '-q', '-m', 'All of it'],
        *(['tag', tag] for tag in tags),
    ):
        subprocess.run(['git', '-C', str(source), *command], check=True, env=env, capture_output=True)

    # The script first refuses ports that something listens on, whatever that is: take the first pair of digits it does
    # not refuse for that.
    for digits in range(10, 96):
        run = subprocess.run(
            ['bash', str(source / 'scripts/ci_local.sh'), 'HEAD', 'lint'],
            env={**env, 'CI_LOCAL_DIR': str(tmp_path / 'runs'), 'CI_LOCAL_PORT': str(digits), 'CI_LOCAL_SHARDS': '1'},
            capture_output=True,
            text=True,
        )
        if 'is in use; choose another CI_LOCAL_PORT' not in run.stderr:
            break
    assert run.returncode == 2, run
    if refused:
        assert f'has no tag v{version}' in run.stderr and 'git fetch origin --tags' in run.stderr, run.stderr
    else:
        assert 'tag' not in run.stderr and 'ci.yml changed after' in run.stderr, run.stderr
