#!/usr/bin/env bash
# Runs the jobs of .github/workflows/ci.yml on this machine against one commit, in a fresh clone, and
# prints a summary. CONTRIBUTING.md ("Checks") describes the same steps by hand.
#
# Usage: scripts/ci_local.sh <commit> [jobs]
#   commit  anything `git rev-parse` resolves in this repository, such as origin/my-branch
#   jobs    a comma list of lint, example-tests, backend-tests, db-recovery, frontend, quality, e2e
#           (default: all of them)
# Run it in an ordinary shell, not under nohup: a launcher test fails when SIGHUP is ignored.
#
# Environment:
#   CI_LOCAL_DIR     where the clone and its logs go (default: ${TMPDIR:-/tmp}/freedomridge-ci). A clone
#                    with its environments and node_modules takes about 3 GB; delete it once you have
#                    read the logs.
#   CI_LOCAL_PORT    two digits NN: the run's database, API and frontend listen on loopback ports 115NN,
#                    80NN and 30NN, and backend-tests' shards from the second on their databases on 125NN,
#                    135NN and so on, 1K5NN for shard K (default 93). All lie below the ports Linux hands out by
#                    itself (net.ipv4.ip_local_port_range, from 32768): any program may hold one of those.
#                    Give runs at the same time different values.
#   NODE_BIN         a directory to put first on PATH, for the Node major version that ci.yml sets up.
#   MAPBOX_ENV_FILE  an .env file with NEXT_PUBLIC_MAPBOX_TOKEN, so the map e2e test runs instead of
#                    skipping itself. The token goes only into this run's frontend build. Its URL
#                    restrictions must allow localhost; an e2e run checks a map tile first.
#   BACKEND_TESTS    pytest arguments to run instead of the whole backend suite (skips the SDK suites). Without
#                    it, the suite runs in shards, side by side, each with its own database.
#   CI_LOCAL_SHARDS  how many shards that is, 1 to 9 (default 4, as ci.yml). The same test files run either
#                    way, in other groups (scripts/backend_test_shards.py); more shards finish sooner where
#                    there are cores to spare. Each shard leaves a JUnit report beside its log, which
#                    refreshes the timings the split balances by (CONTRIBUTING.md).
#   E2E_SPECS        Playwright spec files (a :line is fine) to run instead of the whole e2e suite: the ordinary ones
#                    named, then the *.fits.spec.ts ones named (playwright.config.ts), without the rest of the suite.
#
# Logs: the summary and one file per step go to a folder named after the clone with -logs added. e2e's include
# e2e.log (Playwright), e2e-backend.log and e2e-postgres.log, whose lines line up a slow moment, each timed in UTC to
# the millisecond like Playwright's traces. The backend (through scripts/ci_backend_watch.py) writes each request with
# how long it took, a line when its event loop ran more than 250 ms late (while held, with every thread's innermost
# frames) and when a database pool connection took more than 250 ms to come. The database logs statements of 500 ms
# or more (without their values), lock waits, its autovacuum work of 250 ms or more and checkpoints.
#
# Differences from GitHub Actions:
# - Every database is a new container on a loopback port, kept in memory. DATABASE_URL, FRIDGE_DATA_ROOT
#   and the e2e URLs point at this run's database, clone and servers, and the run refuses ports that are
#   already in use, so nothing reaches a database or server holding real data.
# - The database image is built once for each version of Dockerfile.db (its tag is the file's hash) and later runs
#   use it as it is; each ci.yml job builds its own.
# - The jobs run one after another, except that frontend, the build and quality run beside the backend suite's
#   shards (they need no database). The Python jobs share uv environments synced from uv.lock.
# - e2e serves the same production build as ci.yml's job, but starts `next start` itself (output in next.log) on
#   the build made beside the other jobs; Playwright reuses it instead of starting the one playwright.config.ts names.
# - e2e sets FRIDGE_E2E_QUIET_MACHINE=1, so the specs that time the page's main thread run; ci.yml's job, on a shared
#   runner, skips them.
# - With MAPBOX_ENV_FILE, e2e runs with a Mapbox token. ci.yml's public runs have none: theirs is the suite's run on
#   a server without one.
#
# The steps follow ci.yml. When ci.yml changes, update them to match and set CI_YML_SHA256 to its
# `sha256sum`; a run stops while the two disagree.
CI_YML_SHA256=f5c1d7941d94e4b012d39c9dd8594920fc8639b001a341c2a8f2be0879de4f9f
set -u

JOBS=${2:-lint,example-tests,backend-tests,db-recovery,frontend,quality,e2e}
P=${CI_LOCAL_PORT:-93}
[[ $P =~ ^[0-9][0-9]$ ]] || { echo "CI_LOCAL_PORT must be two digits" >&2; exit 2; }
db_port() { echo "1${1}5$P"; } # db_port <K>: the loopback port of backend-test shard K's database
# Shard 1 uses the run's database; the shards from the second on get their own.
DBPORT=$(db_port 1) APIPORT=80$P FEPORT=30$P
NSHARDS=${CI_LOCAL_SHARDS:-4}
[[ $NSHARDS =~ ^[1-9]$ ]] || { echo "CI_LOCAL_SHARDS must be 1 to 9" >&2; exit 2; }
SHARDS=$(seq -s ' ' 1 "$NSHARDS") SHARD_PORTS=
for k in $(seq 2 "$NSHARDS"); do SHARD_PORTS+="$(db_port "$k") "; done
for port in "$DBPORT" "$APIPORT" "$FEPORT" $SHARD_PORTS; do
  if (exec 3<> "/dev/tcp/127.0.0.1/$port") 2> /dev/null; then
    echo "Port $port is in use; choose another CI_LOCAL_PORT" >&2
    exit 2
  fi
done
for job in ${JOBS//,/ }; do
  case $job in
    lint | example-tests | backend-tests | db-recovery | frontend | quality | e2e) ;;
    *) echo "Unknown job: $job" >&2; exit 2 ;;
  esac
done

# Clone the commit, then run the copy of this script it contains, whose steps match its ci.yml.
if [ -z "${CI_LOCAL_CLONE:-}" ]; then
  [ $# -ge 1 ] || { echo "Usage: scripts/ci_local.sh <commit> [jobs]" >&2; exit 2; }
  src=$(cd "$(dirname "$0")/.." && pwd)
  commit=$(git -C "$src" rev-parse --verify --quiet "$1^{commit}") || { echo "Not a commit here: $1" >&2; exit 2; }
  root=${CI_LOCAL_DIR:-${TMPDIR:-/tmp}/freedomridge-ci}
  clone=$root/$(date +%Y%m%d-%H%M%S)-${commit:0:9}
  mkdir -p "$root" || exit 1
  git clone -q --no-hardlinks "$src" "$clone" && git -C "$clone" checkout -q --detach "$commit" || exit 1
  [ -f "$clone/scripts/ci_local.sh" ] || { echo "$1 has no scripts/ci_local.sh; rebase it onto main" >&2; exit 2; }
  CI_LOCAL_CLONE=$clone exec bash "$clone/scripts/ci_local.sh" "$@"
fi

W=$CI_LOCAL_CLONE
L=$W-logs
DB=fr-ci-${W##*/} SHARD_DBS=
for k in $(seq 2 "$NSHARDS"); do SHARD_DBS+="$DB-s$k "; done
cd "$W" || exit 1
mkdir -p "$L" "$W/data"
: > "$L/summary"

# Some tests read a release from git by its tag, and take the newest tag for the newest release: without that release's
# own tag they test against an older one, and pass. The clone's tags are those of the clone it was made from. The
# newest release is VERSION's, once CHANGELOG.md names it. While it is being cut it has no tag yet, in the very runs
# that decide on the tag; CHANGELOG.md has no Unreleased section then, and nothing is asked.
version=$(tr -d '[:space:]' < VERSION)
if grep -qE "^## ${version//./\\.} \([0-9]{4}-[0-9]{2}-[0-9]{2}\)[[:space:]]*$" CHANGELOG.md &&
  grep -qx '## Unreleased' CHANGELOG.md && ! git show-ref --verify --quiet "refs/tags/v$version"; then
  echo "CHANGELOG.md names release $version, but the clone this run was started from has no tag v$version, so the tests" >&2
  echo "that read the newest release from git would take an older one for it. Fetch its tags, then start again:" >&2
  echo "  git fetch origin --tags    (in a fork: git fetch upstream --tags)" >&2
  exit 2
fi

actual=$(sha256sum .github/workflows/ci.yml | cut -d' ' -f1)
if [ "$actual" != "$CI_YML_SHA256" ]; then
  echo "ci.yml changed after scripts/ci_local.sh last followed it. Update the steps here to match it," >&2
  echo "then set CI_YML_SHA256=$actual" >&2
  exit 2
fi

failed=0
result() { # result <step> <exit status> [detail]
  local outcome=ok
  [ "$2" = 0 ] || { outcome="FAILED ($2)"; failed=$((failed + 1)); }
  echo "$(date +%H:%M:%S) $1: $outcome${3:+ - $3}" | tee -a "$L/summary"
}
want() { case ",$JOBS," in *",$1,"*) return 0 ;; *) return 1 ;; esac; }

[ -n "${NODE_BIN:-}" ] && export PATH=$NODE_BIN:$PATH
if want frontend || want quality || want e2e; then
  node_wanted=$(sed -n 's/^ *node-version: *//p' .github/workflows/ci.yml | sort -u)
  node_found=$(node --version 2> /dev/null | sed 's/^v\([0-9]*\).*/\1/')
  if [ "$node_found" != "$node_wanted" ]; then
    echo "ci.yml uses Node $node_wanted but node here is ${node_found:-missing}; set NODE_BIN" >&2
    exit 2
  fi
fi
if [ -n "${MAPBOX_ENV_FILE:-}" ]; then
  NEXT_PUBLIC_MAPBOX_TOKEN=$(sed -n 's/^NEXT_PUBLIC_MAPBOX_TOKEN=//p' "$MAPBOX_ENV_FILE" | head -1 | tr -d "\"'")
  export NEXT_PUBLIC_MAPBOX_TOKEN
  # A token's URL restrictions apply to map tiles, not to the style. When every tile is refused, the map
  # often never asks for its points and the map e2e tests fail now and then (a quarter of the runs).
  if want e2e; then
    tile=$(curl -s -o /dev/null -w '%{http_code}' -H "Referer: http://localhost:$FEPORT/" \
      "https://api.mapbox.com/v4/mapbox.mapbox-streets-v8/0/0/0.vector.pbf?access_token=$NEXT_PUBLIC_MAPBOX_TOKEN")
    if [ "$tile" != 200 ]; then
      echo "Mapbox answers $tile for a map tile on http://localhost:$FEPORT with the token in $MAPBOX_ENV_FILE." >&2
      echo "Use a token whose URL restrictions allow localhost, or leave MAPBOX_ENV_FILE unset." >&2
      exit 2
    fi
  fi
fi

unset PYTHONPATH
export FRIDGE_DB_CONTAINER=$DB FRIDGE_DB_USER=freedomridge FRIDGE_DATA_ROOT=$W/data
export DATABASE_URL=postgres://freedomridge:password@127.0.0.1:$DBPORT/freedomridge
IMAGE=freedomridge-ci-db:$(sha256sum Dockerfile.db | cut -c1-12)

BACKEND= FRONTEND= SIDE= E2E_DB_LOG=
stop_group() { # stop_group <process group leader>
  [ -n "$1" ] || return 0
  kill -TERM -- "-$1" 2> /dev/null
  sleep 3
  kill -KILL -- "-$1" 2> /dev/null
}
cleanup() {
  # A stop often comes twice: `timeout` signals the script and then its whole process group. The second must not
  # end this function, or the commands it waits for, before the containers are removed.
  trap '' INT TERM HUP
  stop_group "$SIDE"
  stop_group "$BACKEND"
  stop_group "$FRONTEND"
  # The e2e database's own log, kept before its container goes.
  [ -z "$E2E_DB_LOG" ] || docker logs "$DB" > "$E2E_DB_LOG" 2>&1
  # shellcheck disable=SC2086  # the names are split on purpose
  docker rm -fv "$DB" $SHARD_DBS > /dev/null 2>&1
}
trap cleanup EXIT
trap 'exit 1' INT TERM HUP

start_db() { # start_db [container] [port] [server option ...]: a fresh database from schema.sql, as each ci.yml job starts one
  # --shm-size is what an installation's database has (shm_size in the compose files), not Docker's own 64 MB.
  local name=${1:-$DB} port=${2:-$DBPORT}
  shift $(($# < 2 ? $# : 2))
  docker rm -fv "$name" > /dev/null 2>&1
  docker run -d --name "$name" --shm-size=1g --tmpfs /var/lib/postgresql/data:rw,size=12g \
    -e POSTGRES_USER=freedomridge -e POSTGRES_PASSWORD=password -e POSTGRES_DB=freedomridge \
    -p "127.0.0.1:$port:5432" "$IMAGE" "$@" > /dev/null &&
    timeout 90 bash -c "until docker exec -e PGPASSWORD=password $name psql -h 127.0.0.1 -U freedomridge -d freedomridge -c 'SELECT 1' >/dev/null 2>&1; do sleep 1; done" &&
    docker exec -i "$name" psql -U freedomridge -d freedomridge -v ON_ERROR_STOP=1 -q < backend/db/schema.sql
}
# A server's readiness loop takes any answer on its port. A process that took the port after the run's own check
# (another run's server) answers in place of this run's server, which can't bind the port and exits, and the run
# would test a server of another commit. So a server starts only on a port nothing holds, and once its port answers,
# the server this run started must still be running.
port_free() { # port_free <port>
  if (exec 3<> "/dev/tcp/127.0.0.1/$1") 2> /dev/null; then
    echo "Port $1 is in use by another process, so this run's server can't listen on it" >&2
    return 1
  fi
}
still_running() { # still_running <pid> <port>
  kill -0 "$1" 2> /dev/null && return 0
  echo "This run's server for port $2 (pid $1) has exited: another process answered on the port" >&2
  return 1
}
start_backend() { # start_backend <log name> <environment bin directory> [VAR=value ...]
  local name=$1 bin=$2 app=(backend.main:app)
  shift 2
  # The e2e backend is the same app started through scripts/ci_backend_watch.py, which adds the timed lines described
  # at the top and writes the request lines itself, so uvicorn's own are off.
  # It keeps an idle connection for a day, longer than it lives in a run. The frontend's proxy (Next's rewrites, through
  # httpxy's http.Agent: keepAlive, no idle timeout) keeps one until the backend closes it, and uvicorn closes one after
  # 5 s by default: a request the proxy sent on it just then was reset, and the proxy answered 500 itself ("Failed to
  # proxy ... ECONNRESET" in next.log). ci.yml's e2e job passes the same.
  [ "$name" != e2e ] || app=(scripts.ci_backend_watch:create_app --factory --no-access-log --timeout-keep-alive 86400)
  port_free "$APIPORT" || return 1
  env "$@" SESSION_COOKIE_SECURE=false STORAGE_ENCRYPTION_KEY=ci-only-not-a-secret \
    ALLOWED_ORIGINS="http://localhost:$FEPORT,http://127.0.0.1:$FEPORT" \
    setsid "$bin/python" -m backend.launch -- "$bin/python" -m uvicorn "${app[@]}" \
    --host 127.0.0.1 --port "$APIPORT" > "$L/$name-backend.log" 2>&1 &
  BACKEND=$!
  timeout 60 bash -c "until curl -sf http://127.0.0.1:$APIPORT/api/datasets >/dev/null; do sleep 1; done" &&
    still_running "$BACKEND" "$APIPORT"
}
sync_env() { # sync_env <name> <uv sync arguments>
  local name=$1
  shift
  UV_PROJECT_ENVIRONMENT=$W/.venv-$name uv sync --frozen "$@" > "$L/uv-$name.log" 2>&1
  result "uv sync $name" $?
}
npm_installed=
npm_ci() {
  [ -n "$npm_installed" ] && return 0
  npm_installed=1
  (cd frontend && npm ci --no-audit --no-fund) > "$L/npm-ci.log" 2>&1
  result "npm ci" $?
}

CPU=$W/.venv-cpu/bin LEAN=$W/.venv-lean/bin E2EV=$W/.venv-e2e/bin
if want lint || want example-tests || want quality; then sync_env cpu --extra cpu; fi
if want backend-tests || want db-recovery; then sync_env lean --no-default-groups --group dev; fi
if want e2e; then sync_env e2e --no-default-groups; fi
if want backend-tests || want db-recovery || want e2e; then
  # Built only when its tag is missing. The tag is Dockerfile.db's hash and the file copies nothing in (a COPY or ADD
  # line stops the step), so an image with that tag is the one this run would build. A rebuild gave the tag a new image
  # id (with Docker's containerd image store, even from its cache), and the old id stopped resolving while another
  # run's database still ran from it. The check and the build hold a lock in the folder of the clones (CI_LOCAL_DIR),
  # so runs that start together build it once: the second waits for the first's build, then finds the tag.
  (
    if grep -qiE '^[[:space:]]*(COPY|ADD)([[:space:]]|$)' Dockerfile.db; then
      echo "Dockerfile.db copies a file into the image (COPY or ADD), but the image tag is the hash of Dockerfile.db" \
        "alone, so a change to a copied file would not change the tag"
      exit 1
    fi
    flock -n 4 || { echo "Waiting for another run's build of $IMAGE"; flock 4; } || exit 1
    if docker image inspect "$IMAGE" > /dev/null 2>&1; then
      how="already there"
    else
      docker build -q -f Dockerfile.db -t "$IMAGE" . || exit 1
      how=built
    fi
    echo "$IMAGE $how: $(docker image inspect --format '{{.Id}}' "$IMAGE")"
  ) 4>> "${W%/*}/ci-db-image.lock" > "$L/db-image.log" 2>&1
  status=$?
  result "database image" $status "$(tail -1 "$L/db-image.log")"
  [ $status = 0 ] || exit 1
fi

if want lint; then
  ("$CPU/ruff" check backend/ python/ scripts/ examples/ &&
    "$CPU/ruff" format --check backend/ python/ scripts/ examples/ &&
    "$CPU/flake8" backend/ python/ scripts/ examples/ &&
    uv build --out-dir "$L/sdk" python/ &&
    "$CPU/twine" check --strict "$L"/sdk/*) > "$L/lint.log" 2>&1
  result lint $?
fi

if want example-tests; then
  (env -u PYTHONPATH -u FRIDGE_DATA_ROOT "$CPU/python" -m pytest -p no:cacheprovider \
    examples/test_review_regressions.py -k script_help -q &&
    env -u FRIDGE_DATA_ROOT PYTHONPATH=python:. HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 OMP_NUM_THREADS=4 \
      "$CPU/python" -m pytest -p no:cacheprovider examples backend/tests/test_encoders.py backend/tests/test_patch_vectors.py \
      backend/tests/test_exact_neighbours.py -q) \
    > "$L/example-tests.log" 2>&1
  result example-tests $? "$(tail -1 "$L/example-tests.log")"
fi

# The steps that need no database and change no file another job reads: frontend, the build that e2e serves, and
# quality. With the whole backend suite in the run they go beside its shards; otherwise in their place after
# db-recovery, as in ci.yml's list.
side_jobs() {
  if want frontend; then
    npm_ci
    (cd frontend && npm audit --omit=dev --audit-level=high) > "$L/npm-audit.log" 2>&1
    result "frontend npm audit" $?
    (cd frontend && npx tsc --noEmit) > "$L/tsc.log" 2>&1
    result "frontend tsc" $?
    (cd frontend && node --test tests/*.test.cjs) > "$L/frontend-unit.log" 2>&1
    result "frontend unit tests" $?
    (cd launcher && node --test test/ && mkdir -p "$L/launcher-pack" && npm pack --pack-destination "$L/launcher-pack" \
      && { out=$(npm publish --dry-run "$L"/launcher-pack/freedomridge-*.tgz 2>&1) \
           || { echo "$out"; echo "$out" | grep -q 'cannot publish over the previously published versions'; }; }) \
      > "$L/launcher.log" 2>&1
    result "launcher tests and package" $?
  fi
  if want frontend || want e2e; then
    npm_ci
    # The e2e job serves this build, so it proxies the API to this run's backend.
    (cd frontend && FRIDGE_BACKEND_URL=http://127.0.0.1:$APIPORT npm run build) > "$L/build.log" 2>&1
    result "frontend build" $?
  fi

  if want quality; then
    "$CPU/mypy" backend/ python/ examples/ > "$L/mypy.log" 2>&1
    result "quality mypy" $? "$(tail -1 "$L/mypy.log")"
    uv export --frozen --extra cpu --all-groups --no-emit-workspace --no-hashes --format requirements-txt |
      sed 's/+cpu / /' > "$L/requirements-audit.txt"
    # shellcheck disable=SC2046 # one word per argument
    "$CPU/pip-audit" --strict --no-deps --disable-pip -r "$L/requirements-audit.txt" \
      $(grep -o -- '--ignore-vuln [A-Za-z0-9-]*' .github/workflows/ci.yml) > "$L/pip-audit.log" 2>&1
    result "quality pip-audit" $? "$(tail -1 "$L/pip-audit.log")"
    npm_ci
    (cd frontend && npm run lint) > "$L/eslint.log" 2>&1
    result "quality eslint" $?
  fi
}
if want backend-tests && [ -z "${BACKEND_TESTS:-}" ] && { want frontend || want quality || want e2e; }; then
  # Each step writes its line to the summary as it ends; how many failed comes back as the exit status.
  # Started as a process group of its own (set -m), so a run that is cut short stops the step the lane is in too
  # (cleanup): killing the subshell alone leaves npm, the build or mypy running, holding the run's locks.
  # With set -m a background command keeps the terminal as its input, and a step that read it would be stopped
  # there: the lane reads nothing.
  set -m
  (
    failed=0
    side_jobs
    exit "$failed"
  ) < /dev/null &
  SIDE=$!
  set +m
fi

if want backend-tests && [ -n "${BACKEND_TESTS:-}" ]; then
  start_db > "$L/backend-tests-db.log" 2>&1
  result "backend-tests database" $?
  # shellcheck disable=SC2086 # BACKEND_TESTS holds several arguments
  FRIDGE_TEST_POSTGRES_DSN=$DATABASE_URL FRIDGE_TEST_POSTGRES_CONTAINER=$DB \
    "$LEAN/python" -m pytest -q -p no:cacheprovider ${BACKEND_TESTS:-} > "$L/backend-tests.log" 2>&1
  result "backend-tests pytest" $? "$(tail -1 "$L/backend-tests.log")"
elif want backend-tests; then
  # The suite's shards (ci.yml's four, or CI_LOCAL_SHARDS of them), side by side: each its own database and data
  # folder. Shard 1 uses the run's database, and the SDK suites run on it afterwards, as in ci.yml.
  pids=()
  for k in $SHARDS; do
    name=$DB port=$DBPORT data=$W/data
    [ "$k" = 1 ] || { name=$DB-s$k port=$(db_port "$k") data=$W/data-s$k; }
    mkdir -p "$data"
    (
      start_db "$name" "$port" > "$L/backend-tests-db-s$k.log" 2>&1 || { echo "shard $k: its database didn't start"; exit 2; }
      dsn=postgres://freedomridge:password@127.0.0.1:$port/freedomridge
      FRIDGE_TEST_SHARD=$k/$NSHARDS FRIDGE_TEST_POSTGRES_DSN=$dsn FRIDGE_TEST_POSTGRES_CONTAINER=$name \
        FRIDGE_DB_CONTAINER=$name DATABASE_URL=$dsn FRIDGE_DATA_ROOT=$data \
        "$LEAN/python" -m pytest -q -p no:cacheprovider --junitxml="$L/backend-tests-s$k.xml"
    ) > "$L/backend-tests-s$k.log" 2>&1 &
    pids+=($!)
  done
  i=0
  for k in $SHARDS; do
    wait "${pids[$i]}"
    result "backend-tests pytest shard $k/$NSHARDS" $? "$(tail -1 "$L/backend-tests-s$k.log")"
    i=$((i + 1))
  done
  # shellcheck disable=SC2086  # the names are split on purpose
  [ -z "$SHARD_DBS" ] || docker rm -fv $SHARD_DBS > /dev/null 2>&1
  start_backend sdk "$LEAN"
  result "backend-tests backend start" $?
  docker exec "$DB" psql -U freedomridge -d freedomridge -qc \
    "UPDATE users SET must_change_password = false WHERE username = 'admin';"
  for suite in test_sdk test_integrity test_map_contract test_objects test_synth_integration; do
    FRIDGE_TEST_URL=http://127.0.0.1:$APIPORT/api "$LEAN/python" -m "fridge.$suite" > "$L/sdk-$suite.log" 2>&1
    result "backend-tests $suite" $? "$(grep -E 'passed|failed' "$L/sdk-$suite.log" | tail -1)"
  done
  stop_group "$BACKEND"
  BACKEND=
fi

if want db-recovery; then
  # The steps of ci.yml's db-recovery job, copied by hand: when a change to ci.yml touches that job,
  # diff this block against it as well.
  start_db > "$L/db-recovery-db.log" 2>&1
  result "db-recovery database" $?
  (
    set -eo pipefail
    python=$LEAN/python
    sql() { docker exec -i "$DB" psql -U freedomridge -d freedomridge -v ON_ERROR_STOP=1 -q -c "$1"; }
    value() { docker exec "$DB" psql -U freedomridge -d freedomridge -Atc "$1"; }

    echo "== A fresh install has nothing to apply and is current"
    ./scripts/apply_migrations.sh
    "$python" -m backend.schema_check "$DATABASE_URL"

    echo "== A new migration applies once, is skipped after, and the code without it refuses the database"
    printf 'ALTER TABLE samples ADD COLUMN ci_canary TEXT;\n' > backend/db/migrations/9001_ci_canary.sql
    ./scripts/apply_migrations.sh | tee "$L/db-first-run.log"
    grep -q "^Applying 9001_ci_canary.sql" "$L/db-first-run.log"
    test "$(value "SELECT count(*) FROM schema_migrations WHERE filename='9001_ci_canary.sql'")" = 1
    ./scripts/apply_migrations.sh | tee "$L/db-second-run.log"
    grep -q "Skipped $(ls backend/db/migrations/*.sql | wc -l) file(s) already recorded" "$L/db-second-run.log"
    if grep -qE "^Applying [^ ]+\.sql" "$L/db-second-run.log"; then echo "second run re-applied a file"; exit 1; fi
    rm backend/db/migrations/9001_ci_canary.sql
    if "$python" -m backend.schema_check "$DATABASE_URL"; then echo "a newer database must be reported"; exit 1; fi
    if ./scripts/apply_migrations.sh 2> "$L/db-refused.log"; then echo "runner must refuse a newer database"; exit 1; fi
    grep -q "does not have: 9001_ci_canary.sql" "$L/db-refused.log"
    sql "ALTER TABLE samples DROP COLUMN ci_canary; DELETE FROM schema_migrations WHERE filename='9001_ci_canary.sql'"
    "$python" -m backend.schema_check "$DATABASE_URL"

    echo "== A migration file that fails is NOT recorded as applied"
    printf 'CREATE INDEX idx_samples_dataset_id ON samples(dataset_id);\nALTER TABLE samples ADD COLUMN ci_canary TEXT;\n' \
      > backend/db/migrations/9002_ci_collision.sql
    if ./scripts/apply_migrations.sh; then echo "runner must fail on a rolled-back file"; exit 1; fi
    rm backend/db/migrations/9002_ci_collision.sql
    test "$(value "SELECT count(*) FROM schema_migrations WHERE filename='9002_ci_collision.sql'")" = 0
    test "$(value "SELECT count(*) FROM information_schema.columns WHERE table_name='samples' AND column_name='ci_canary'")" = 0

    echo "== A downgraded function body is reported by the schema check and healed by the next run"
    sql 'CREATE OR REPLACE FUNCTION mark_dataset_stats_stale() RETURNS TRIGGER AS $f$ BEGIN RETURN NEW; END; $f$ LANGUAGE plpgsql'
    if "$python" -m backend.schema_check "$DATABASE_URL"; then echo "stale body must be reported"; exit 1; fi
    ./scripts/apply_migrations.sh | tee "$L/db-heal.log"
    grep -q "Re-applying function definitions" "$L/db-heal.log"
    "$python" -m backend.schema_check "$DATABASE_URL"

    echo "== A database not created from schema.sql is refused"
    recorded=$(value "SELECT string_agg(quote_literal(filename), ',') FROM schema_migrations")
    sql "DELETE FROM schema_migrations"
    if "$python" -m backend.schema_check "$DATABASE_URL"; then echo "a database without the baseline must be reported"; exit 1; fi
    if ./scripts/apply_migrations.sh 2> "$L/db-refused2.log"; then echo "runner must refuse it"; exit 1; fi
    grep -q "not created from backend/db/schema.sql" "$L/db-refused2.log"
    sql "INSERT INTO schema_migrations (filename) SELECT unnest(ARRAY[$recorded])"
    "$python" -m backend.schema_check "$DATABASE_URL"

    echo "== Backup round-trip restores every row"
    ./scripts/test_backup_restore.sh
  ) > "$L/db-recovery.log" 2>&1
  result db-recovery $?
  # Each ci.yml job gets a fresh checkout. Remove what a failed run leaves behind: the e2e backend would
  # wait for a leftover migration to be applied and never run a job.
  rm -f backend/db/migrations/9001_ci_canary.sql backend/db/migrations/9002_ci_collision.sql
fi

if [ -n "$SIDE" ]; then
  wait "$SIDE"
  failed=$((failed + $?))
  SIDE=
else
  side_jobs
fi

if want e2e; then
  # Its log says when (UTC to the millisecond, the backend's clock), with lock waits, statements of 500 ms or more
  # without their values, its own autovacuum work of 250 ms or more and checkpoints. ci.yml's e2e job passes the same.
  start_db "$DB" "$DBPORT" -c 'log_line_prefix=%m [%p] %a: ' -c log_timezone=UTC -c log_lock_waits=on \
    -c log_min_duration_statement=500 -c log_parameter_max_length=0 -c log_parameter_max_length_on_error=0 \
    -c log_autovacuum_min_duration=250ms -c log_checkpoints=on > "$L/e2e-db.log" 2>&1
  result "e2e database" $?
  E2E_DB_LOG=$L/e2e-postgres.log
  start_backend e2e "$E2EV" DEMO_MODE=true
  result "e2e backend start" $?
  cd "$W/frontend" || exit 1
  npx playwright install chromium > "$L/playwright-install.log" 2>&1
  # The server playwright.config.ts starts, with its keep-alive (its comment says why), on this run's build.
  port_free "$FEPORT" && {
    FRIDGE_BACKEND_URL=http://127.0.0.1:$APIPORT setsid npx next start -p "$FEPORT" --keepAliveTimeout 600000 \
      > "$L/next.log" 2>&1 &
    FRONTEND=$!
    timeout 60 bash -c "until curl -sf -o /dev/null http://localhost:$FEPORT/login; do sleep 1; done" &&
      still_running "$FRONTEND" "$FEPORT"
  }
  result "e2e frontend start" $?
  # Playwright finds the server on E2E_BASE_URL and reuses it instead of building and starting its own. This run's
  # database is thrown away, so the region specs may load their boundary fixture into it (ci.yml sets the same).
  # FRIDGE_E2E_PRODUCTION_BUILD says the server is a production build (`next start`, not `next dev`; ci.yml sets the
  # same): the specs then drop what they allow for `next dev` (requests counted exactly). FRIDGE_E2E_QUIET_MACHINE says
  # the machine runs nothing else meanwhile (the fits project runs one test at a time): the specs that time the page
  # run only then.
  export E2E_BASE_URL=http://localhost:$FEPORT E2E_API_URL=http://localhost:$APIPORT/api FRIDGE_E2E_LOAD_REGIONS=1 \
    FRIDGE_E2E_PRODUCTION_BUILD=1 FRIDGE_E2E_QUIET_MACHINE=1
  # Two commands, the ordinary specs then the fits (playwright.config.ts), so the fits run even when an ordinary spec
  # failed: in one command Playwright skips a project whose dependency failed. With E2E_SPECS, only the specs named
  # (a fits spec named as a plain file would first run the whole default project, its dependency).
  ordinary=""
  fits=""
  run_ordinary=1
  run_fits=1
  if [ -n "${E2E_SPECS:-}" ]; then
    for spec in $E2E_SPECS; do
      case "$spec" in
        *.fits.spec.ts | *.fits.spec.ts:*) fits="$fits $spec" ;;
        *) ordinary="$ordinary $spec" ;;
      esac
    done
    [ -n "$ordinary" ] || run_ordinary=
    [ -n "$fits" ] || run_fits=
  fi
  status=0
  : > "$L/e2e.log"
  # shellcheck disable=SC2086 # several arguments each
  if [ -n "$run_ordinary" ]; then npx playwright test --project=default $ordinary >> "$L/e2e.log" 2>&1 || status=1; fi
  # Its own output folder: a run clears its projects' folder when it starts, which would delete the first run's traces.
  # shellcheck disable=SC2086
  if [ -n "$run_fits" ]; then
    npx playwright test --project=fits --no-deps --output=test-results/fits $fits >> "$L/e2e.log" 2>&1 || status=1
  fi
  unset E2E_BASE_URL E2E_API_URL FRIDGE_E2E_LOAD_REGIONS FRIDGE_E2E_PRODUCTION_BUILD FRIDGE_E2E_QUIET_MACHINE
  # A failed test's trace (its network requests too) and page snapshot, kept with the logs, so they outlive
  # the clone; ci.yml uploads the same folder.
  if [ "$status" != 0 ] && [ -d test-results ]; then cp -r test-results "$L/e2e-test-results"; fi
  counts=$(grep -E '^ *[0-9]+ (passed|failed|skipped|flaky|did not run)' "$L/e2e.log" | tr -s ' \n' ' ')
  result "e2e (next start)" $status "${counts:-$(tail -1 "$L/e2e.log")}"
  cd "$W" || exit 1
fi

echo "Logs: $L"
echo "When you are done with them, delete the clone: rm -rf $W"
if [ "$failed" = 0 ]; then
  echo "Every step passed."
else
  echo "$failed step(s) failed; see $L/summary."
  exit 1
fi
