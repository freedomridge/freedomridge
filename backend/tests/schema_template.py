"""A test's database with this checkout's backend/db/schema.sql: a copy of a template, not a run of the text.

Copying a database takes a fraction of the time the text takes to run, and the suite makes thousands of them. So the
text is run once on a server, by the psql that runs any other text here, into a database that then closes: the
template. Nothing else is ever done to it, and each test gets a copy of its own (CREATE DATABASE ... TEMPLATE).

- A template is named by the hash of its text: a changed schema.sql never meets an older one's template. Whoever makes
  one drops the others, so a server that lives long has one, not one for every change.
- It is made under a name of the moment and gets its own when it is whole, so nobody copies a half-made one. One
  session at a time makes and drops them, holding an advisory lock that a copy holds shared. The lock ends with its
  session, and the session with the process that asked for it: after a maker that was killed the next one goes on at
  once, and drops what is left of the half-made one.
- CREATE DATABASE fails when somebody is connected to the template, so the template takes no connections. The server's
  own autovacuum still visits it, as any database: CREATE DATABASE sends it away by itself, and what it leaves (what
  the planner knows of the catalogs and of the few tables with rows) is no statement and no row.
- The copy is PostgreSQL's default one. STRATEGY FILE_COPY makes a checkpoint each time: on a server that keeps its data
  in memory it is a little faster, on one that keeps it on a disk three times slower.
- When the server refuses, the test fails with what psql said. Nothing falls back to running the text.

The rows schema.sql writes are in a copy as the template got them: the times in them are as old as the template, and
what is random in them is the same in every copy. test_schema_template.py names every such column.
"""

import contextlib
import subprocess
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

SCHEMA = Path(__file__).resolve().parents[1] / 'db' / 'schema.sql'
PREFIX = '_schema_template_'
# How long one waits for another's making of a template (under a second on an idle machine), to fail and not hang.
WAIT = '2min'

# \warn writes to stderr, which a test shows when psql fails. The settings schema.sql gives its database (ALTER DATABASE
# ... SET) belong to the database's name, not to its content: CREATE DATABASE leaves them out, so they are set again.
COPY = """
\\warn Copying {template} (backend/tests/schema_template.py), waiting at most {wait} for who makes it
SET lock_timeout = '{wait}';
SELECT {lock}(hashtextextended('{prefix}', 0));
SELECT count(*) AS made FROM pg_database WHERE datname = '{template}' \\gset
\\if :made
CREATE DATABASE {name} TEMPLATE {template};
SELECT format('ALTER DATABASE {name} SET %s TO %L', split_part(s, '=', 1), substr(s, strpos(s, '=') + 1))
FROM pg_db_role_setting, unnest(setconfig) s
WHERE setrole = 0 AND setdatabase = (SELECT oid FROM pg_database WHERE datname = '{template}') \\gexec
\\echo copied
\\endif
"""


class Server:
    """The tests' disposable server, reached by the psql in its container."""

    def __init__(self, container, user):
        self.container, self.user = container, user

    def command(self, name):
        psql = ['psql', '-X', '-U', self.user, '-d', name, '-v', 'ON_ERROR_STOP=1', '-Atq']
        return ['docker', 'exec', '-i', self.container, *psql]

    def psql(self, name, sql):
        result = subprocess.run(self.command(name), input=sql, capture_output=True, text=True)
        assert result.returncode == 0, f'psql on {name} failed: {result.stderr.strip()}'
        return result.stdout.strip()

    def copy(self, name, text):
        """Makes the database `name` a copy of the template of `text`, which is made first where there is none."""
        template = PREFIX + sha256(text.encode()).hexdigest()[:16]
        copy = {'name': name, 'template': template, 'prefix': PREFIX, 'wait': WAIT}
        if 'copied' in self.psql('postgres', COPY.format(lock='pg_advisory_lock_shared', **copy)):
            return
        making = f'{PREFIX}making_{uuid4().hex[:8]}'
        with Session(self) as session:
            if 'copied' in session.run(COPY.format(lock='pg_advisory_lock', **copy)):
                return  # made by another while this one waited
            session.run(
                "SELECT format('DROP DATABASE %I WITH (FORCE)', datname) FROM pg_database "
                f"WHERE starts_with(datname, '{PREFIX}') \\gexec\n"
                f'CREATE DATABASE {making};',
            )
            self.psql(making, text)
            session.run(
                f'ALTER DATABASE {making} ALLOW_CONNECTIONS false;\nALTER DATABASE {making} RENAME TO {template};',
            )
            assert 'copied' in session.run(COPY.format(lock='pg_advisory_lock', **copy)), f'{template} is gone again'


class Session:
    """One psql session on the database `postgres` for several texts, so that a lock is held from one to the next. It
    ends when its input does: at the end of the `with`, or with this process, however that ends."""

    def __init__(self, server):
        self.process: Any = subprocess.Popen(
            server.command('postgres'),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def __enter__(self):
        return self

    def __exit__(self, *_):
        with contextlib.suppress(BrokenPipeError):  # it has ended, and run() said why
            self.process.stdin.close()
        self.process.stdout.close()
        self.process.wait()

    def run(self, sql):
        said: list[str] = []
        with contextlib.suppress(BrokenPipeError):  # it has ended: what it said on the way out is read below
            self.process.stdin.write(f'{sql}\n\\echo end of text\n')
            self.process.stdin.flush()
        for line in self.process.stdout:
            if line == 'end of text\n':
                return ''.join(said)
            said.append(line)
        raise AssertionError(f'psql on postgres failed: {"".join(said).strip()}')
