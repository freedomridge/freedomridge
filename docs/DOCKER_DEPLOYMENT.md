# Docker deployment

Local development uses `docker-compose.yml` and `scripts/run_backend.sh` with plain
HTTP; see the [quick start](QUICK_START.md). **All commands here select
`docker-compose.prod.yml` explicitly.** Replace `YOUR_DOMAIN` below with the hostname
you will serve.
The complete AWS workflow is [Deploy to AWS](DEPLOY_TO_AWS.md), including demo
imports, patch embeddings, guest checks, backup recovery and teardown.

## Production prerequisites and environment

Use Docker with Compose v2, a public DNS hostname, inbound 80/443 and outbound
access for images, ACME and model weights. The release images run on Arm64 (AWS
Graviton, Ampere, Apple silicon) and x86_64 alike; on AWS, Arm is the cheaper choice
for the same speed ([moving an existing server](DEPLOY_TO_AWS.md#moving-an-x86_64-instance-to-arm)).
Plan for at least 8 GiB of RAM: the
backend alone uses about 3.4 GiB with search warm, so 16 GiB gives headroom. Larger
datasets need more; see [Sizing](#sizing). The full
four-dataset CPU import takes a day or more on a small host; see the import plan in
the AWS guide. The four-dataset demo needs about 40 GiB of OS/build space, 300 GiB
of data and 30 GiB of cache; see the AWS guide's assumptions. CPU-only torch and
transformers are installed in the backend image.

Deploy a commit you have reviewed. On AWS, user-data generates `.env`; **do not
overwrite it**. For a new non-AWS installation, create a production-only file (not
the HTTP development template):

```bash
umask 077
test ! -e .env && test ! -L .env || { echo "Preserve the existing .env"; exit 1; }
cat > .env <<ENV
COMPOSE_PROJECT_NAME=freedomridge-prod
FRIDGE_ENV=production
POSTGRES_PASSWORD=$(openssl rand -hex 24)
STORAGE_ENCRYPTION_KEY=$(openssl rand -hex 32)
FRIDGE_ADMIN_PASSWORD=$(openssl rand -hex 24)
DOMAIN_NAME=YOUR_DOMAIN
LETSENCRYPT_EMAIL=you@example.com
ALLOWED_ORIGINS=https://YOUR_DOMAIN
SESSION_COOKIE_SECURE=true
DEMO_MODE=true
NEXT_PUBLIC_MAPBOX_TOKEN=YOUR_PUBLIC_MAPBOX_TOKEN
DATA_VOLUME_PATH=/srv/freedomridge/datasets
FRIDGE_DATA_ROOT=/srv/freedomridge/datasets
ENV
chmod 600 .env
# Owned by you, so the downloader and importers can write archives, crops and caches.
sudo install -d -o "$USER" -g "$USER" /srv/freedomridge/datasets
```

Replace `YOUR_DOMAIN`, the email and the Mapbox token, and adjust the data path if
needed. In your Mapbox account, restrict the token's allowed URLs to
`https://YOUR_DOMAIN`: it is compiled into browser JavaScript. Keep DB/backups outside the media
root. Host imports store absolute paths: set `DATA_VOLUME_PATH` and
`FRIDGE_DATA_ROOT` to the same absolute directory; backend and job-runner mount it
at that identical path. `HOST_DATA_ROOT` does not translate sample paths. Defaults use project-scoped Docker volumes for PostgreSQL, cache and dumps.
AWS instead sets `POSTGRES_VOLUME_PATH`, `CACHE_VOLUME_PATH`, `BACKUP_VOLUME_PATH`
and `TLS_STATE_PATH` to the provisioned EBS directories. Do not change paths or
`COMPOSE_PROJECT_NAME` on an existing installation without migrating data first.
The backend runs as uid 1000; custom cache bind mounts need writable `s3`, `crop`,
`composite` and `huggingface` subdirectories owned by that uid. Never put backups
or secrets inside `DATA_VOLUME_PATH`.

## Sizing

The 8 GiB minimum covers the application and the four-dataset demo. Beyond that, the database
grows with samples, embedding vectors and their search (HNSW) indexes. These figures were measured
on a development database with 4.5 million samples and 9.7 million vectors (PostgreSQL 18,
pgvector 0.8):

| Per item | Disk |
|---|---|
| Sample, with its metadata and indexes | about 4–6 KB (more with large metadata) |
| Stored vector, 512 dimensions | about 2.2 KB |
| Stored vector, 1024 dimensions | about 4.2 KB |
| Search index entry, 512 dimensions | about 2.7 KB |
| Search index entry, 1024 dimensions | about 8.1 KB (one entry per 8 KB page) |

For example, 3.8 million samples with a 512-dimension CLIP field and a 1024-dimension DINOv3
field, both indexed, take about 22 GB of samples, 24 GB of vectors and 41 GB of indexes: roughly
90 GB of database before map coordinates, backups and the image cache.

**RAM** is the 8 GiB minimum plus room for the search indexes you use most. Search reads only a
small part of an index, so a single search works from SSD. Jobs that search once per sample, such
as `compute_uniqueness` and duplicate detection, are much faster when the field's index fits in
memory: about 10 GB for the CLIP field above and 31 GB for the DINOv3 one.

**The job runner** is one container that runs up to `JOB_WORKER_SLOTS` jobs at once (default 3),
sharing the host's memory with PostgreSQL and the backend. Bulk edits and deletions work in
chunks of 1,000 samples; each vector search-index (HNSW) build uses 256 MB of PostgreSQL
maintenance memory.
Server-side map re-fits run one at a time in a memory-capped process that leaves 20% of the
host's RAM free. A re-fit holds every vector of the field plus its fit sample: about
`vectors × dimensions × 4` bytes + `dimensions × 3.5 MB` + 1 GiB, or about 20 GiB for the
DINOv3 field above. There is no systemd in the job-runner container, so the fit runs within the
container's own memory limit, `JOB_RUNNER_MEMORY_LIMIT` in `.env` (for example `24g`), which every
job in that container shares. The fit is sized to what the limit leaves; if it still runs out, the
kernel stops only the fit, and the runner retries it with fewer points. Exports and fit outputs go to the
`umap_models` volume. Unset (the default), there is no limit and the runner skips re-fits with
"Memory containment is not available": build maps with the SDK instead (`compute_visualization`), or let a
compute worker fit them (below).

**Heavy computation runs where the SDK runs.** Embeddings and maps are computed by
the SDK on the machine that calls it, which only uploads the results (image metrics can be too, or by the job
runner: [below](#image-metrics)). Run those from a machine
with the RAM, CPU or GPU for them; the server does not need to be sized for that work. Map re-fits can
work the same way: set `JOB_RUNNER_PLACEMENTS=server` in `.env` and run `python -m fridge.worker` on a
machine with the memory ([SDK](SDK.md), "Compute workers"). `JOB_RUNNER_PLACEMENTS` governs map re-fits only: the job
runner computes image metrics whatever it says, and a worker can take that over too
([below](#image-metrics)). The server still exports the vectors and swaps
the new map in; only the fit moves, so the server needs no `JOB_RUNNER_MEMORY_LIMIT` for it. A dataset's jobs
start in the order they were asked, so while a compute worker is connected (or on-demand workers are on) a queued
re-fit holds that dataset's maintenance jobs (statistics, map placement of new samples, duplicate and concept upkeep)
until a worker that may take it starts it; the Jobs panel says they wait for an earlier job, and the re-fit "for a
compute worker". With no worker connected and on-demand workers off, nothing can start it: it holds nothing, those
jobs run as before, and the re-fit says that no worker is connected. A re-fit no worker starts, or a fit no worker
claims, within 12 hours is cancelled, and the old map stays. The dataset's Schedules tab (Jobs panel) says so too while
nothing can run a re-fit, to who can edit there, and so does Run now's answer. Without a machine of your own, the
server can start one on AWS for the waiting fits and let it power off afterwards ([On-demand compute
workers](ON_DEMAND_WORKERS.md)).

An administrator can also run one re-fit on the server itself: **Run on this server** on a map re-fit schedule's row
(it asks first). Every step of it, the fit too, runs in the job runner, beside its other work and within the memory
the job runner may use (`JOB_RUNNER_MEMORY_LIMIT` in Docker); a re-fit of that map waiting for a compute worker that
has not started is cancelled for it. It is offered where compute work is left to compute workers and the runner can
contain a fit, which in Docker needs that limit (above): without it, administrators see why it is not offered. A map
whose least need is above the most a fit can use within that memory is refused at the click, with both sizes; one that
finds too little memory free when it starts is skipped there, as any re-fit is. A schedule's own timed runs stay
compute work.

### Image metrics

The eight image metrics (Dataset Settings > Image metrics, or the SDK's `compute_metrics(on_server=True)`;
[DATASET_MANAGEMENT.md](DATASET_MANAGEMENT.md#image-metrics)) are computed by the job runner, which reads each image
and object file itself, as the backend does to serve it:

- **Files.** It mounts the data volume at `FRIDGE_DATA_ROOT`, as the backend does, and gets the backend's storage
  settings (`STORAGE_TYPE`, `S3_BUCKET`, `S3_REGION`: in `docker-compose.prod.yml` one list both services share, so add
  a storage setting there, not to one service) and `STORAGE_ENCRYPTION_KEY`, which decrypts the storage
  configurations' secrets. On AWS it reads S3 with the instance role, as the backend does. A deployment of its own
  that starts the job runner without these settings counts every `s3://` sample it can't route as not readable
  (`not_allowed`). It neither reads nor fills the backend's media cache.
- **Time.** One 8-megapixel photo takes about 0.17 s of one core of a desktop CPU, so 500,000 take about a day on one
  core, longer on the live server's slower shared cores, plus reading from S3. The run goes on in the background; no
  other job of the dataset waits for it (it has a job lane of its own), and the page stays usable.
- **A compute worker.** The job runner computes image metrics on every deployment, whatever
  `JOB_RUNNER_PLACEMENTS` says (that setting governs map re-fits only). A compute worker started with the kind named
  (`--kinds map_refit,image_metrics`), connected and free, whose owner may edit the dataset, takes the run's units
  over, one run a worker at a time: a run of days on a 2-CPU server takes about an hour on a machine with many cores.
  When no worker takes a unit within a minute, or one stops or is lost, the server computes it; after such a unit no
  worker is offered one for ten minutes. On-demand workers never take image metrics.
  - Objects in S3 or MinIO reach the worker by links signed for that object alone that live ten minutes at most; local
    files and `gcs` go through the server, one at a time, in a thread apart from the page's at the lowest CPU
    priority; a worker reading so without pause slows a thumbnail by about 6% (its p95 12%) on a 2-CPU server. A worker that cannot reach a storage
    endpoint the server reaches reads that endpoint's images through the server, after one try a unit; no setting is
    needed.
  - Data transfer: a worker outside the storage's network downloads every image once. AWS charges for data that leaves
    it (outside the free allowance), so for a large dataset in S3 a worker in the same region costs least.

#### CPU and memory

**CPU.** The images are computed in processes of their own at the lowest priority (`nice` 19), as many at once as the
runner has CPUs. That makes them yield to the runner's own work, but a priority inside one container doesn't yield to
another container, so `docker-compose.prod.yml` (and `docker-compose.try.yml`, which the launcher runs on one machine)
gives every service its CPU shares, 1024, and the job runner a quarter of the page's weight (`JOB_RUNNER_CPU_SHARES`,
default 170). A weight is felt only when the CPUs are fought over, and it is on the whole runner on purpose: most jobs
spend their CPU in the database, and what the runner computes itself (these metrics, map fits, parts of an import or a
backup) should yield to the page. It costs the run almost nothing, since a weight acts only while the page wants a
CPU. Without containers (the processes of one user) the priority alone does it.

Measured with the API, the job runner and the database each in a container of its own, all three on the same two
physical cores, with 3-megapixel images and a run going, against a baseline with no run and the cores kept at full
clock (an idle desktop core clocks down; a cloud server's does not):

| Runner's weight | A thumbnail alone | The grid's page request | 8 thumbnails at once (a grid page loading) | The run, samples a minute |
|---|---|---|---|---|
| 100 (the API's) | +19% (p95 +40%) | +12% | +44% | 1653 |
| 67 (two thirds; 640 shares give 70) | +11% (p95 +28%) | +11% | +35% | 1642 |
| 25 (a quarter, the default) | +5% (p95 +7%) | +11% | +17% | 1626 |

The figures for one request are good to about 3 points, the burst's to 10 to 15. So at a quarter, a thumbnail alone is
within about 5% of its usual time and the grid's page request within about 11%, and a grid page's burst of thumbnails
is about a sixth slower while a run computes. The page request's 11% is the same at every weight: it is not the CPU
share (most likely the computing's memory traffic), and no weight removes it.

cgroup v2 gives a container a weight (100 when it sets none), not shares, and docker turns shares into a weight in one
of two ways, by its runtime's version:

- The newer conversion (docker 29.1 with runc 1.3 on cgroup v2, as measured): 1024 shares are weight 100, the same as
  a container that sets none; 170 are 25; 640 are 70.
- The older, runc's linear one: 1024 shares are 39, 170 are 7, 640 are 25.

No one number on the runner alone gives a quarter under both (170 is 7 under the older, beside the 100 of a service
that sets none; 640 is 70 under the newer). With every service saying 1024, the runner is a quarter of the page's
weight under the newer conversion (25 against 100) and a little under a fifth under the older (7 against 39), and the
app's services keep one weight among themselves either way. Read the weights in the containers:

```bash
docker compose -f docker-compose.prod.yml exec job-runner cat /sys/fs/cgroup/cpu.weight  # 25 newer, 7 older
docker compose -f docker-compose.prod.yml exec backend cat /sys/fs/cgroup/cpu.weight     # 100 newer, 39 older
```

The weights are read on production itself at each release. Two cases a weight does not cover:

- **Two threads of one core.** The measurement's two physical cores are production's (an arm64 instance whose CPUs
  share no core). Other deployers' x86 instances with two virtual CPUs often have two threads of one core: there the
  computing slows the page whatever the weight, since the page's thread shares the core with it.
- **Burstable instances.** A run of hours uses every CPU the page leaves, and so spends CPU credits. Where the
  instance's credit setting holds it to its baseline once they are gone ("standard"), the whole server, the page too,
  runs at that baseline until the run ends; where it may go over ("unlimited", the usual default), it costs surplus
  credits instead, a few tens of cents for a run of five hours on two virtual CPUs. Check the setting before a long
  run.

**Memory.** Computing an image needs up to 26 bytes a pixel at its peak, beside the file while it is held, so one very
large image can need gigabytes. Each image is judged by what it needs by itself against two numbers:

- **The most** the runner can have: the machine's memory less a fifth, and never more than the runner's container
  limit where one is set. An image that needs more is not decoded and is counted as too large for this server, at
  once.
- **Free now**: the memory available less a fifth of the machine's, and never more than the runner's own container
  limit leaves (the map fit's rule), read when none of the run's images is held. The images computed at once are
  admitted by their pixel count against it, so a map fit in the same runner and a run each size themselves on what
  is free when they look. An image that needs more than is free now, but not more than the most, waits: the step
  ends just before it, the run gives its slot up and looks again later, and the job's message names the image by its
  id, with what it needs and what was free when it began to wait. (One whose header shows it is larger than the image
  reader takes is not waited for: it could not be read with any memory.) The wait is two minutes an image and does
  not run while a map fit runs on this server (a fit takes the free memory on purpose, and ends); at the run's first
  look after it (the queue's waits double from 5 seconds, so about 155 seconds after the wait began) the image is
  counted `short_of_memory`, and the run goes on with the next.

An `s3://` object's bytes count too, from before they are read: its length comes with storage's answer, twice it is
judged and taken from the budget before the body is read, and an object whose bytes alone are more than the most is not
read at all (too large for this server, by its length). A local file is opened by the computing process itself and
never held by the runner. With 4.33 GiB or more it refuses no image the image reader takes.

Set `JOB_RUNNER_MEMORY_LIMIT` on a deployment that computes metrics. It is the backstop: without it (the default) a
mistake meets the host's out-of-memory killer, which often picks the database. And it makes the most nearer the truth:
without a limit the most counts memory other services hold for good (the database's), so a server with no container
limit pays two minutes for each image between the two numbers (it waits, then is counted short of memory), where with
a limit such an image is judged too large at once. A run works without it.

## TLS, startup and admin login

Point the domain's A record at the host; remove incorrect AAAA records. The stack
serves only HTTPS, even for the first login.

```bash
docker compose -f docker-compose.prod.yml config -q
bash ops/tls/bootstrap.sh
docker compose -f docker-compose.prod.yml pull   # a release; any other revision: build --pull
docker compose -f docker-compose.prod.yml up -d
docker compose -f docker-compose.prod.yml ps
```

Building the images yourself (`build --pull`) needs BuildKit (`docker compose build`, or `docker build` with
the buildx plugin); the legacy builder stops at the step that adds the region boundaries.

Bootstrap runs a challenge-only nginx config with no certificates or upstreams,
then certbot uses the shared HTTP webroot to obtain the first certificate. The
normal stack serves HTTPS, redirects HTTP except ACME, rejects unknown Hosts with
444, and sends HSTS/security headers. CSP is Report-Only; follow the AWS guide
before enforcing it because Next.js uses inline scripts. All API/media access
goes through nginx; DB/backend/frontend have no published ports.

Log in as `admin` at the HTTPS domain with the generated `FRIDGE_ADMIN_PASSWORD`
from `.env`, then follow any password-change prompt. Do not use a default password.
Named regions (filters such as `location within "US-KS"`, [Regions](REGIONS.md)) are
ready a few minutes after the first start: the job-runner image carries the boundary
file and loads it by itself (Settings → System status → Region boundaries).
Read the AWS guide's public-demo checks: private guest views return 200; admin-only
writes and demo-account password changes return 403 before
sharing the URL (`bash ops/smoke/guest_gate.sh https://YOUR_DOMAIN DATASET_ID` checks
them). `DEMO_MODE=true` enables guest accounts for a public demo.

Install renewal on a systemd host (edit the service paths if the checkout is not
`/home/ubuntu/app`):

```bash
sudo install -m 644 ops/systemd/freedomridge-cert-renew.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now freedomridge-cert-renew.timer
docker compose -f docker-compose.prod.yml run --rm --no-deps certbot \
  renew --dry-run --no-random-sleep-on-renew --webroot -w /var/www/certbot
sudo systemctl start freedomridge-cert-renew.service
```

On a host without systemd, schedule `bash /ABSOLUTE/CHECKOUT/ops/tls/renew.sh` every
12 hours as an account allowed to use Docker, and monitor failures. The script
reloads nginx after a successful renewal check; never run two schedulers. The
whole Let's Encrypt state directory is mounted, so certificate symlinks survive.

## Organizations behind one IP

By default, guest admission allows 5 new accounts per IP per hour and 10 live
accounts per IP (`FRIDGE_DEMO_IP_HOURLY_LIMIT` / `FRIDGE_DEMO_IP_LIVE_CAP`). Set
`FRIDGE_DEMO_IP_ALLOWLIST` in `.env` to trusted IPv4/IPv6 addresses or CIDRs,
separated by commas or whitespace, for example `203.0.113.0/24,2001:db8::/32`
(documentation ranges; replace with actual trusted networks). Empty means no exemptions;
invalid entries, CIDRs with host bits set, and `/0` are rejected.

Listed networks skip both per-IP guest-account limits. nginx request and connection
budgets become per signed-in browser (IP plus `session_id` cookie); requests without
a session cookie still share the IP's budget. The global `FRIDGE_DEMO_ACCOUNT_CAP`
(default 2000) still applies to everyone. Anyone behind a listed IP gets the exemption,
so list only networks you trust.

Apply changes to both services:

```bash
docker compose -f docker-compose.prod.yml up -d --no-deps --force-recreate backend nginx
```

## Services and persistent state

| Service | Responsibility |
|---|---|
| nginx | TLS, request/connection limits, body limits, proxy timeouts |
| frontend | Next.js production server; reads the Mapbox token when it starts |
| backend | API, media access checks, lazy CPU CLIP text/image inference |
| db | PostgreSQL 18, PostGIS and pgvector |
| worker | Hourly pruning of media caches only |
| job-runner | Background jobs (index builds, statistics, placing new points on maps, map re-fits where supported, [image metrics](#image-metrics), schedules) and expired demo-account cleanup; see [Sizing](#sizing) |
| backup | Daily logical dumps, two local copies, optional S3 copy |
| certbot | On-demand certificate issuance/renewal; `tls` profile |

`HF_HOME=/cache/huggingface` keeps weights across backend recreation; the prune
worker excludes that directory. Media is authorized by the backend on each request
and uses its persistent render caches. nginx does not cache authorization responses.
The production PostgreSQL defaults are conservative for an 8 GiB host; monitor RAM
and adjust `POSTGRES_*` settings deliberately as load changes.

For a local **production TLS rehearsal**, use a separate project and data directory,
set `HTTP_BIND=127.0.0.1`, `HTTPS_BIND=127.0.0.1`, `HTTP_PORT=18080`,
`HTTPS_PORT=18443`, and put a self-signed certificate at
`$TLS_STATE_PATH/letsencrypt/live/$DOMAIN_NAME/fullchain.pem` and `privkey.pem`
in that same directory. Use curl with
`--resolve` and `-k` only for that rehearsal. Normal production always uses the CA
certificate. The HTTP redirect intentionally targets canonical HTTPS port 443.

### The free-space check and the database login

Before the writes that can be large (adding samples, embeddings, coordinates and hashes, bulk metadata edits,
version snapshots and reverts, restoring an index, syncing a mirror, importing patches, loading region boundaries,
re-fitting a map), the backend asks PostgreSQL how much room its data volume has left, and with too little it
refuses the write with HTTP 507 rather than let a full disk stop the database part-way through. PostgreSQL has no
SQL function for free space, so the check runs `df` on the database server, and only some logins may do that:

- **A superuser login: the check runs.** This stack's login is one: `POSTGRES_USER` is the database image's own
  superuser.
- **Any other login, such as the application login of a managed PostgreSQL service: the check is skipped.** Writes
  go on and none is refused for lack of room. Settings → System status shows it: the Database disk card reads
  UNKNOWN and says that free space can't be read.

A login that is not a superuser but holds `pg_read_all_settings` and `pg_execute_server_program` (and the TEMP right
on the database, which logins have by default) runs the check too. Do not grant `pg_execute_server_program` for
the check's sake: it lets the application's login run any program on the database host as the server's
operating-system user, which is close to a superuser. With a login for which the check is skipped, leave the login
as it is and watch the database's free disk with the host's own alarm or your provider's, because Freedom Ridge will
not refuse a write when that disk runs out of room.

## Your own web server in front

The bundled nginx sends `/api/` and `/mcp` to the backend and everything else to the frontend. If you keep your own
reverse proxy or load balancer instead, route the same two paths to the backend (port 8000): `/mcp` is exactly that
path, the MCP server AI clients connect to ([Assistant](ASSISTANT.md#behind-your-own-web-server)). Don't buffer its
answers (nginx: `proxy_buffering off`): a call that runs a while is answered as a stream that sends a keepalive every
15 seconds. Allow reads of up to 10 minutes, as for `/api/` (for `/mcp` two minutes are enough: a call stops at 60
seconds), and request bodies of at least 256 KB. Its requests carry their token in the `Authorization` header, and a
client's `Origin`, which the server checks: pass both through unchanged. The backend keeps nothing between requests,
so any of several backend processes may answer any of them.

## Demo data and indexes

To load the hosted-demo datasets, follow the hosted-demo path in
[examples/README.md](../examples/README.md#hosted-demo-path) on this host. Export
`FRIDGE_DATA_ROOT` with the same absolute path as in `.env` and
`FRIDGE_API_URL=https://YOUR_DOMAIN/api`. Run the KITTI GPS step before any KITTI
import. Afterwards build the search and map indexes as in
[Deploy to AWS, section 9](DEPLOY_TO_AWS.md#build-the-search-and-map-indexes).

## Backups, updates and troubleshooting

Set `BACKUP_S3_URI=s3://YOUR_PRIVATE_BUCKET/database` and provide an instance role
on AWS. The Terraform module creates it. The application Backups card is a separate
scheduler and is not wired to the sidecar; inspect sidecar logs and backup objects.
Dumps do not include media or `.env`; preserve both separately. Restore into an
empty DB with clients stopped, `psql -X -v ON_ERROR_STOP=1`, then ANALYZE and apply
migrations before starting clients. Use the exact commands in the
[AWS recovery procedure](DEPLOY_TO_AWS.md#12-backups-and-recovery) and the
[backup guide](BACKUP_AND_MIGRATION.md).

```bash
docker compose -f docker-compose.prod.yml logs --tail=100 backend nginx backup
docker compose -f docker-compose.prod.yml exec db pg_isready -U freedomridge
docker compose -f docker-compose.prod.yml exec nginx nginx -t
# After backing up and checking out a release (a revision that isn't one: build --pull instead, which needs
# BuildKit: `docker compose build`, or `docker build` with the buildx plugin);
# the migrations run with the app stopped (Upgrading, step 4):
docker compose -f docker-compose.prod.yml pull
docker compose -f docker-compose.prod.yml stop backend job-runner worker backup frontend
FRIDGE_DB_CONTAINER=$(docker compose -f docker-compose.prod.yml ps -q db) \
  bash scripts/apply_migrations.sh
docker compose -f docker-compose.prod.yml up -d
docker compose -f docker-compose.prod.yml exec nginx nginx -s reload
```

After changing the Mapbox token, recreate the frontend (`up -d frontend`). nginx uses Docker DNS with
a 10-second cache for recreated services; allow health checks and DNS expiry.
Editing `nginx.conf` requires `docker compose -f docker-compose.prod.yml up -d
--no-deps --force-recreate nginx` to render the template. Included `ops/nginx/*.conf`
files need `nginx -t` and a reload only. The renewal timer supplies jitter; certbot
random sleep is disabled so a manual renewal check does not appear hung. Check disk usage and cache
budgets before deleting anything; never use volume pruning to recover space.
For shutdown use `docker compose -f docker-compose.prod.yml down` without `-v`.
Existing volume/bind data survives container recreation. This single-host setup
does not provide automatic failover or a guaranteed user capacity; measure before
adding replicas or promising a traffic level.
