# Freedom Ridge Python SDK

Complete API reference for the Freedom Ridge Python SDK.

## Installation

```bash
pip install freedomridge

# Compute helpers need extras; install only what you use, or everything with [all]:
pip install "freedomridge[all]"

# Or from a clone (the SDK lives in python/):
pip install -e "python/[all]"
```

| Extra | Needed for |
|-------|------------|
| `embeddings` | `compute_embeddings`, `compute_visualization`, `compute_all`, local text encoding |
| `huggingface-embeddings` | `compute_embeddings(model_source="huggingface")`: Transformers image models such as DINOv3 |
| `patch-embeddings` | `compute_patch_embeddings` |
| `hashes` | `compute_hashes` |
| `metrics` | nothing more: `compute_metrics` needs numpy and Pillow, both in the base install (the extra stays, so `pip install "freedomridge[metrics]"` keeps working) |
| `quality` | scikit-learn, for `compute_visualization(method="pca"` or `"tsne")` (`embeddings` already pulls it in) |
| `all` | all of the above |

`boto3` is in no extra: install it yourself if a compute helper must read `s3://` images.

## Connecting & Authenticating

Before using `Dataset`/`Sample`, point the SDK at your Freedom Ridge server and
authenticate. There are two ways to authenticate:

**API token (recommended for scripts / automation)** — tokens don't expire on
idle and never embed a password. Create one in the web UI (Settings → API Tokens)
or with `client.create_token(...)`, then:

```python
import fridge

# Pass the token explicitly...
fridge.connect("http://localhost:8000/api", api_token="<your-token>")

# ...or via the FRIDGE_API_URL / FRIDGE_API_TOKEN environment variables:
#   export FRIDGE_API_URL=http://localhost:8000/api
#   export FRIDGE_API_TOKEN=<your-token>
fridge.connect()
```

Requests time out after `(10, 300)` seconds by default (connect, read). Pass `timeout=` to change
it, for example for large uploads over a slow link or long statistics refreshes:
`fridge.connect(url, api_token=..., timeout=(120, 1800))`. It takes a number or a
`(connect, read)` tuple.

**Username/password (interactive use)** — logs in with a session cookie:

```python
import fridge

fridge.connect("http://localhost:8000/api")
fridge.get_client().login("username", "password")
```

Managing tokens programmatically (requires a power_user/admin login or token):

```python
client = fridge.get_client()
tok = client.create_token("ingest-job", expires_days=90)
print(tok["token"])      # shown ONCE — store it securely
client.list_tokens()      # values are never returned again
client.revoke_token(tok["id"])
```

> If you don't call `connect()`, the SDK defaults to `FRIDGE_API_URL` or
> `http://localhost:8000/api` (and `FRIDGE_API_TOKEN` if set).

**The SDK and the server must share a major version.** Within one major version, any SDK works with any server.

- **The server's version:** every answer says which release made it (the `X-Fridge-Version` header). The SDK
  raises `fridge.IncompatibleServerError` on the first answer from a server of another major version.
- **The SDK's version:** every request says which release it is (`X-Fridge-SDK-Version`). The server refuses an
  SDK of another major version with HTTP 426.

Either way, the message names both versions and the SDK to install, the server's release:
`pip install "freedomridge==2.0.0"`.
SDKs before 2.0 send no version, so a 2.x server can't refuse them. Upgrade the SDK when you upgrade the
server.

### Compute workers

A machine with the RAM or CPUs for heavy jobs can run them for a server as a compute worker. It
needs a worker token, which only the worker endpoints accept:

```python
token = client.create_token("my desktop", scope="worker")["token"]
```

```bash
FRIDGE_API_URL=https://YOUR_DOMAIN/api FRIDGE_API_TOKEN=<worker token> python -m fridge.worker
```

The worker registers with the server, then claims compute work again and again (each claim waits up to 25 s on
the server and keeps it online), so **Settings → Compute Workers** and `client.list_workers()` list it, and
System status counts it online. It keeps going while the server is down, restarting or slow to answer, and
registers again if the server dropped it. A refusal only a person can fix, such as a revoked token or an
unknown `--kinds`, stops it with the reason. `--name` sets how the server lists it (default: the host name).

The work it takes is a **map re-fit's fit**, on a server whose job runner leaves fits to workers
(`JOB_RUNNER_PLACEMENTS=server`; by default the server fits maps itself). The server exports the vectors; the
worker downloads them, runs `python -m fridge.map_fit` in a child process, uploads the new coordinates (never
a model) and the server checks them and swaps the map in. The worker needs the fit's packages: install the
SDK with the `embeddings` extra. The fit sizes itself to this machine's free memory, and an out-of-memory kill
stops only the child: it runs again on 75% of the points, down to the smallest useful fit. A thread renews the
job's lease meanwhile; if the lease is lost, or someone cancels the job, the fit stops at once. Ctrl-C (or
SIGTERM) gives the job back. Work files live in `FRIDGE_WORKER_DIR` (default `~/.fridge/worker`), one folder
per job, removed when it ends.

**Image metrics, too, with `--kinds map_refit,image_metrics`.** A worker takes map re-fits only unless it is started
with `image_metrics` named (`--kinds` takes `map_refit` and `image_metrics`). Then, while it is free and its owner may
edit the dataset, the server offers it a run's units ([DOCKER_DEPLOYMENT.md](DOCKER_DEPLOYMENT.md#image-metrics)):

```bash
FRIDGE_API_URL=https://YOUR_DOMAIN/api FRIDGE_API_TOKEN=<worker token> python -m fridge.worker \
  --kinds map_refit,image_metrics
```

- It computes a unit's images for about a minute, with the SDK's own `compute_image_metrics`, in processes of its
  own at the lowest priority, as many as the machine has CPUs, and sends the numbers back; the server checks them and
  writes them as its own. A picture that takes its process down is counted too large (or, for a crash, as one that could
  not be decoded) and the others go on. So is one that outlasts the server's limit for one image (110 seconds), tried a
  second time by itself, if its computing used the time: three quarters of it or more on a processor.
- A picture that ran out of that time without using it, because this machine was busy with other work, is not called
  too large. The worker's answer ends before it, and a unit that begins with it is given back: the server computes it,
  counts it short of time where it runs out there too, and offers the run's units to workers again after ten minutes.
  The worker's output has a line each time a picture reaches its limit, with the processor time it had used. If you see
  them often, give the worker a processor of its own, or stop it while the machine is busy. The processor time is read
  on Linux; on another platform a picture past its limit is too large at once. A worker of an earlier release calls
  such a picture too large whatever the server's release: upgrade the workers too.
- Memory is this machine's: a picture needing more than its memory less a fifth (or its container's limit) is too
  large for it; one needing more than is free now waits, the job's message saying so, then is counted short of memory.
- Images in S3 or MinIO are read by links the server signs for each object, living at most ten minutes, which the
  worker never prints or stores; local files and `gcs` are read through the server, one at a time. A link whose host
  the worker can't reach is read through the server instead. Reading through the server costs the server's page a
  little: measured on two CPUs with a worker reading back to back, a thumbnail took 6% longer (its p95 12%), the
  server's reads running at the lowest CPU priority. Outside the storage's network, the worker downloads every image once,
  which AWS charges for.
- Anything that stops a unit (storage failing as a whole, the worker stopping, a lost machine) gives the unit back to
  the server, which computes it.
- No extra package is needed: the base install has numpy and Pillow.
- Against a server that takes no image metrics from workers, the worker says `This server takes no image metrics from
  workers; taking map re-fits only.` and goes on with map re-fits.

`--exit-when-idle SECONDS` makes the worker exit once it has had no job for that long, an unreachable server
included, so a machine started for some jobs can power off when they're done.

With Docker, the server's own `backend` image has the worker and everything a fit needs. Use the server's
version, so the two match:

```bash
docker run --rm -e FRIDGE_API_URL=https://YOUR_DOMAIN/api -e FRIDGE_API_TOKEN=<worker token> \
  -e FRIDGE_WORKER_DIR=/tmp/fridge-worker ghcr.io/freedomridge/backend:<server version> \
  python -m fridge.worker --exit-when-idle 600
```

## Core Classes

### Dataset

The `Dataset` class is the main interface for creating and managing datasets.

#### Creating a Dataset

```python
from fridge import Dataset

# Create a new dataset (or load it if a dataset with this name already exists).
dataset = Dataset(
    "my_dataset",
    description="Optional description",
    media_fields=["filepath"],  # Optional, defaults to ["filepath"]
)
```

`Dataset(name)` is load-or-create: it returns the existing dataset if one with
that name exists, otherwise creates it. The `description`/`media_fields`
arguments are only applied when creating, as are `is_global` and `everyone_level`:
a new dataset is private unless `is_global=True`, and a global one gives every
signed-in user `everyone_level`, view unless given
([Sharing a dataset](#sharing-a-dataset)):

```python
Dataset("street_scenes", is_global=True)                         # everyone can view it
Dataset("street_scenes", is_global=True, everyone_level="edit")  # every power user can edit it
```

`everyone_level` given without `is_global=True` is kept for when the dataset is
made global. Opening an existing dataset changes neither (a `UserWarning` says so
when `is_global=True` or an `everyone_level` differs from the dataset's): use
`set_everyone_level` on it.

#### Loading an Existing Dataset

```python
# Load (or create) by name
dataset = Dataset("my_dataset")

# Load strictly by numeric id (does not create)
dataset = Dataset.from_id(1)
```

#### Dataset Properties

```python
dataset.id             # Dataset ID (int)
dataset.name           # Dataset name (str)
dataset.description    # Dataset description (str | None)
dataset.media_fields   # List of media field names (list[str])
dataset.created_at     # Creation timestamp (ISO-8601 string)
```

#### Dataset Methods

##### `add_samples(samples: list[Sample], on_duplicate="error", *, replace_tags=False, field_types=None) -> dict`

Add samples to the dataset. Always takes a **list** (there is no `add_sample`
singular — wrap a single sample in a list). Returns a dict including the created
sample `ids`. `on_duplicate` is one of `"error"` (default), `"skip"`, or
`"update"`. In `"update"` mode, `metadata` and `location` are **replaced**
(the uploader owns derived data), a list field the sample names is replaced and one it
leaves out is kept ([list fields](#list-fields-in-a-column-of-their-own)), and `tags` are
**merged** (union) — re-ingesting a sample never erases tags added in the app. Use a sample `save()` or bulk-set to
deliberately clear tags, or pass `replace_tags=True` with `on_duplicate="update"` to make
an existing sample's tags exactly the ones sent, removing any others (tags added in the app too).
Each value must fit its field's type, or convert to it without loss; a request holding one that doesn't writes
nothing and raises `fridge.FieldTypeError` ([A value must fit its field's type](#a-value-must-fit-its-fields-type)).
`field_types` names the type of fields, `{"plot_id": "number", "notes": "string"}`, one of `number`, `string`,
`boolean`, `datetime`, `list` and `object`: a field the dataset has no type for yet takes the one named, whatever the
batch holds (all null too), and its values are judged by it. So an importer whose first batch happens to hold only
texts in a CSV column still makes it a number field, and naming `number` stores the column's `"4"` as 4. A field that
has a type keeps it, a name that is no metadata field is passed over, and the same map can go with every batch.

```python
from fridge import Sample

# Add a single sample
sample = Sample(
    filepath="/path/to/image.jpg",
    metadata={"category": "cat"},
    tags=["training"],
)
result = dataset.add_samples([sample])
print(result["ids"])

# Bulk add (much more efficient than one call per sample)
samples = [
    Sample(filepath=f"/data/img_{i}.jpg", metadata={"idx": i})
    for i in range(1000)
]
dataset.add_samples(samples)
```

###### Retrying field ingest from a Step Function

Load the target with `Dataset.from_id(dataset_id)` or an explicit lookup of an
existing dataset. `Dataset(name)` creates it if absent, so a typo can redirect
ingest into a new dataset. Creating a dataset needs an `admin` token; adding samples
to an existing one needs edit in it ([Sharing a dataset](#sharing-a-dataset)).

Use `dataset.add_samples(batch, on_duplicate="skip")` on the **first attempt and
every retry**. Keep each sample's `filepath` stable (for S3, use the same
`s3://bucket/key`); uniqueness is per dataset and filepath, and a path can't be
changed once added ([Paths, and when media moves](#paths-and-when-media-moves)). Put metadata, labels
(in metadata), tags, registered array fields, named embeddings, and hashes on
each `Sample` before calling add. The SDK sends the entire list in one request:
`POST /api/datasets/{id}/samples` with
`{"samples": [...], "on_duplicate": "skip"}`.

Start with batches of 1,000 samples; reduce this for large metadata or many
embeddings. The shipped nginx configuration accepts bodies up to 100 MB on this
add-samples route, on sample lookup and bulk-set, and on the embedding,
patch-embedding, coordinate and hash upload routes. Sample queries
(`/samples/query`) accept 10 MB, reverse-image search 30 MB, and every other
`/api/` route 1 MB. HTTP 413 requires smaller batches, not a retry of the
unchanged request.

One add request is one transaction, including inline artifacts, field registration,
statistics cache updates, and pending statistics work. Any validation or database
failure rejects the request; a write failure rolls back the entire batch. There
is no post-commit best-effort artifact upload. A response lost after commit is
ambiguous to the caller, so resend the same batch with `"skip"`: existing samples
and their artifacts remain unchanged, only new filepaths are inserted. A replay
containing only existing filepaths returns 200 with `ids: []` and `skipped` equal
to the batch size, without adding statistics or concept work. A partially
overlapping batch inserts only its new samples; returned `ids` cover those
inserted samples, not every input position. Skipping does not backfill or correct
an existing sample's metadata or artifacts. If a later step needs IDs after a
skip resend, use `dataset.client.lookup_samples(dataset_id, "filepath", filepaths)`;
skipped samples have no entries in the add response's `ids`.

A client read timeout or proxy timeout (including nginx's 300-second sample
request timeout and HTTP 504) is ambiguous: the server may still commit after
the caller times out. Resend with `"skip"` even if the first attempt appears to
have written nothing.

In the default `"error"` mode, nonduplicate
samples and their inline artifacts commit, and duplicates are reported with HTTP
409 containing `ids` for the new samples and an `existing` filepath-to-ID map.
The SDK **returns that conflict dictionary**, without raising. This includes
duplicate filepaths within the request; each new filepath is inserted once.
An all-duplicate resend returns `ids: []` and the existing matches. This duplicate
report is not a failed write: validation, database errors, server-side database timeouts, and capacity
refusal still reject the whole request without committing new samples.
Use `"skip"` for retried batches so duplicates return HTTP 200.
`"update"` intentionally rewrites existing data and is not the replay contract.

Let SDK exceptions fail the Step Function task; do not catch and return a success
payload. Invalid local values can raise before any HTTP request (for example,
a malformed location); fix these inputs instead of retrying them unchanged.
Retry connection failures, connection/read timeouts, transient 5xx errors, and a
429 that outlasts the SDK's own retries, with bounded exponential backoff and
jitter. Database lock/statement timeouts surface as errors too. For 409, retry
only a busy response carrying `Retry-After`; the default-mode duplicate report is
returned as described above.

The SDK itself resends a busy 409 or an nginx 429 (rate or connection limit) when
it carries `Retry-After`, for up to 120 seconds, and then raises the error. Each
wait is at least the `Retry-After` value (nginx sends 10 seconds) plus up to 50%
jitter; when the server asks for less, waits double from 1 second up to 8. A busy
409 that reports a map swap (`X-Map-Swap-Seconds`) extends the window once by that
many seconds. Nginx refuses these 429 requests before proxying them, so resending
is safe. Streamed uploads are never resent; responses without `Retry-After`
(including 413), transport failures, and 5xx responses are not automatically
retried. A 507 means the
database free-space gate refused the write: alert and wait for space to be freed
or capacity increased before retrying. Fix invalid input (400/422), authentication
(401), permissions (403), or a missing dataset (404) before retrying.

Avoid an explicit statistics refresh or a `with dataset:` block in this continuous
ingest task: background upkeep consumes transactional pending work incrementally.
Separate `upload_embeddings` / `upload_patch_embeddings` calls reject invalid
sample IDs with 422 and `detail.unknown_sample_ids`. The SDK warns, drops exactly
those IDs, and resends the rest of that chunk once, allowing jobs to finish when
samples are deleted during computation. Upload and compute results report `dropped`
(embedding/patch rows) and `dropped_sample_ids` (unique IDs). Other failures,
including a second rejection, still raise. SDK chunks commit independently,
as do separate add calls.
Use inline artifacts to make the sample-add step atomic on write failure. Pre-create
any native array fields outside the retrying add step.

##### Querying Samples (DatasetView API)

Freedom Ridge provides three intuitive ways to query and filter samples:

###### Method 1: Direct Attribute Access (Most Pythonic)

```python
s = dataset.samples

# Simple comparisons
view = s[s.brightness > 0.5]
view = s[s.scene == "highway"]

# AND - use &
view = s[(s.brightness > 0.5) & (s.scene == "highway")]

# OR - use |
view = s[(s.weather == "rainy") | (s.weather == "foggy")]

# NOT - use ~
view = s[~(s.scene == "parking")]

# IN - use is_in()
view = s[s.scene.is_in(["highway", "city", "residential"])]

# An empty list - use is_empty() / is_not_empty()
view = s[s.detections.is_empty()]   # looked at, nothing found; `detections is null` finds no list at all

# Complex queries
view = s[
    ((s.scene == "highway") | (s.scene == "city")) &
    (s.brightness > 0.5) &
    ~(s.weather == "sunny")
]
```

###### Method 2: Filter Query Strings (Most Readable)

The same filter query language the app's filter cards take ([FILTER_QUERY.md](FILTER_QUERY.md)). The
server parses it and checks every field, operator and value against the dataset, so a misspelt field
raises `ValueError` with the line, the column and a suggestion instead of matching nothing.

```python
# Simple
view = dataset.query("brightness > 0.5")

# AND/OR (AND binds tighter than OR, as in SQL)
view = dataset.query("scene = 'highway' AND weather = 'rainy'")
view = dataset.query("scene = 'highway' OR scene = 'city'")

# Lists: commas or any whitespace between values, so a pasted column works as is
view = dataset.query("scene IN ('highway', 'city', 'residential')")
view = dataset.query("""serial in (
    103000752  103001025  103004080
    103004120  103004128
)""")

# Ranges
view = dataset.query("brightness BETWEEN 0.3 AND 0.8")

# Case-insensitive substring: CONTAINS (or LIKE '%...%')
view = dataset.query("filepath CONTAINS 'img_00'")

# Missing or empty: IS NULL / IS NOT NULL, EXISTS / NOT EXISTS
view = dataset.query("reviewed IS NULL")

# NOT and <> (same as !=): samples with another scene, not those with no scene
view = dataset.query("NOT scene = 'highway'")
view = dataset.query("scene <> 'highway'")
view = dataset.query("scene != 'highway' OR scene IS NULL")  # ... and those with no scene

# Complex
view = dataset.query("""
    (scene = 'highway' OR scene = 'city')
    AND brightness > 0.5
    AND weather != 'sunny'
""")

# A saved view from the same text: each top-level AND part is one chip in the app
dataset.create_view("Highway serials", query="scene = 'highway' AND serial in (103000752 103001025)")
```

###### Method 3: Django-style Keyword Args (Simplest)

```python
# Simple equality
view = dataset.filter(scene="highway")

# Multiple conditions (AND)
view = dataset.filter(scene="highway", timeofday="daytime")

# Using operators with double underscore
view = dataset.filter(brightness__gt=0.5)        # > 0.5
view = dataset.filter(brightness__gte=0.5)       # >= 0.5
view = dataset.filter(brightness__lt=0.5)        # < 0.5
view = dataset.filter(brightness__lte=0.5)       # <= 0.5
view = dataset.filter(scene__in=["highway", "city"])  # IN list
view = dataset.filter(tags__contains="validated")     # contains
```

| Suffix | Meaning |
|--------|---------|
| (none) | equals |
| `__gt`, `__gte`, `__lt`, `__lte` | numeric or date comparison |
| `__ne` | not equal: samples with another value (a sample with no value for the field matches neither `=` nor `!=`) |
| `__in`, `__nin` (or `__not_in`) | in / not in a list (`not in`, like `!=`, needs a value) |
| `__contains` | case-insensitive substring on text; membership on `tags` and other array fields |
| `__exists=True/False` | the metadata key is present / absent |
| `__is_null=True/False` | no value (the key is missing or null, a list field never set) / has a value; an empty list is a value, except in `tags` (and a mirror's `@local.tags`) |
| `__is_empty=True/False` | the value is an empty list / a value that isn't one (on `tags`: no tags / at least one) |

An unknown suffix (for example `brightness__between=[0.3, 0.8]`) raises
`ValueError` instead of being treated as a field name. Conditions can also be
passed positionally: `dataset.filter(dataset.samples.brightness > 0.5)`.

###### Chaining Operations

All views are chainable:

```python
view = (dataset
    .filter(scene="highway")
    .order_by("brightness", descending=True)
    .limit(100)
    .skip(50))

# Iterate over results
for sample in view:
    print(sample.filepath)

# Count every match: call count() (or len()) on the view before limit()/skip()
total = dataset.filter(scene="highway").count()
print(f"Found {total} samples")

# Get first match
first = view.first()

# Convert to list
all_samples = view.to_list()

# Get all IDs
ids = view.ids()
```

##### Iterating / paginating samples

Use the DatasetView API above, or `iter_samples()` to stream the whole dataset
efficiently (keyset pagination under the hood):

```python
# Stream every sample (optionally with a progress bar)
for sample in dataset.iter_samples(progress=True):
    process(sample)

# Page a view explicitly
page_1 = dataset.all().skip(0).limit(100).to_list()
page_2 = dataset.all().skip(100).limit(100).to_list()

# Low-level paginated fetch (raw dicts) is also available on the client:
data = dataset.client.get_samples(dataset.id, limit=100, offset=0)
```

##### `compute_embeddings(model_name="clip-ViT-B-32", field_name="clip", ...) -> dict`

Compute embeddings for all samples using the specified model (needs the
`embeddings` extra). Returns `{"total", "written", "dropped", "dropped_sample_ids"}`.

```python
# Compute CLIP embeddings
dataset.compute_embeddings(
    model_name="clip-ViT-B-32",
    field_name="clip"
)

# Compute with different model
dataset.compute_embeddings(
    model_name="clip-ViT-L-14",
    field_name="clip_large"
)
```

`model_name` is any sentence-transformers model id, for example:
- `clip-ViT-B-32` - CLIP ViT-B/32 (512-dim)
- `clip-ViT-B-16` - CLIP ViT-B/16 (512-dim)
- `clip-ViT-L-14` - CLIP ViT-L/14 (768-dim)

With `model_source="huggingface"` (needs the `huggingface-embeddings` extra), `model_name` is a
Transformers image model with a pooled output or `get_image_features`, run through its own processor:
DINOv2, DINOv3 (its CLS token), ViT, CLIP, SigLIP. These vectors are stored as the model outputs them,
not L2-normalized (Freedom Ridge compares by cosine either way), so they match what other tools running
the same checkpoint store.

```python
# DINOv3, only for samples that don't have it yet (1024-dim)
dataset.compute_embeddings(
    model_name="facebook/dinov3-vitl16-pretrain-sat493m",
    field_name="dinov3",
    model_source="huggingface",
    skip_existing=True,
)
```

An embedding field's dimension is fixed in a dataset by its first vectors. Name fields
after the model (`clip` for ViT-B/32, `clip_large` for ViT-L/14) and never reuse a name
for a different model: a field's text model (`embeddings/field-model`) is still recorded
per field name, for every dataset.

##### Deleting a dataset

```python
dataset.delete()   # needs manage; waits for the server deletion job
```

Deletion runs as a durable server job (the API answers 202). `delete()` waits for
it (`timeout=1800`); `wait=False` returns the `Job`. If the job stops part-way,
`dataset.resume_deletion()` finishes it.

**⚠️ Warning:** This permanently deletes all samples, embeddings, and metadata.

##### Counting samples

```python
count = dataset.count()   # or len(dataset)
print(f"Dataset has {count} samples")
```

---

### Sample

The `Sample` class represents a single data point in your dataset.

#### Creating a Sample

```python
from fridge import Sample

sample = Sample(
    filepath="/path/to/image.jpg",
    metadata={
        "filename": "image.jpg",
        "category": "dog",
        "brightness": 0.75,
        "size": [1920, 1080]
    },
    tags=["training", "validated"],
    location={"type": "Point", "coordinates": [-122.4194, 37.7749]},
    embeddings={"clip": [0.1, 0.2, ...]},  # Optional pre-computed vectors, by field name
)
```

The positional order is `Sample(filepath, tags, metadata, location, heading,
embedding, embeddings, hashes, array_fields)`, so pass everything after
`filepath` by keyword. `embedding=[...]` is shorthand for `embeddings={"clip": [...]}`.

Local `filepath`s must resolve inside the backend's `FRIDGE_DATA_ROOT`; anything
else is not served. Use `s3://bucket/key` for objects in S3.

**Names a metadata key can't have.** Seven names are a sample's own fields, set on the `Sample` itself: `id`,
`dataset_id`, `filepath`, `created_at`, `last_modified_at`, `tags` and `media_type`. The server refuses a metadata
key named like any of them wherever metadata is written, with an error that names it (`metadata key(s) ['tags'] name
sample columns`), and nothing of the request is written: when samples are added, by `sample.save()`, `set_values` and
other bulk edits, and as a field's new name in a rename or clone. A sample that already carries one (an older release
stored them) keeps it until it is removed: `sample.save()` may send it back with the value it has, while a changed
value is refused. Such a stored key is not a field: it is not listed, and a filter or a value search by its name reads
the sample's own field (for `dataset_id`, it answers as if no sample had the key), never the stored key. Removing such
a key is allowed, from one sample or from many with a bulk edit's `remove_metadata_keys`. A name that only contains one
(`source_tags`, `created_at_source`) is an ordinary key, and so is `heading`.

#### Paths, and when media moves

A sample's `filepath` is stored as you give it and **can't be changed afterwards**: it is how Freedom Ridge recognises
the sample (adding it again, `dataset[filepath]`, `merge_samples`, a copy and a mirror all match samples by it).
`sample.save()` after giving a sample another `filepath` raises a `ValueError` and sends nothing, and a `PATCH` of a
sample with a different `filepath` is refused (422).

The server reads three kinds of path:

| Path | Read from |
|------|-----------|
| relative: `photos/2026/a.jpg` | the server's data root, `FRIDGE_DATA_ROOT`, put in front of it |
| full local: `/data/photos/2026/a.jpg` | the server's disk, only inside `FRIDGE_DATA_ROOT` (anything else is refused, 403, a link that leads outside included) |
| cloud: `s3://bucket/photos/a.jpg` | S3, through a storage configuration that covers the bucket ([S3 permissions](S3_PERMISSIONS.md)) |

Other schemes (`gs://`, `file://`, ...) are not read. An `https://` address isn't read either: the full view sends the
browser to it, and it gets no thumbnail.

**For local media, prefer relative paths.** Then moving all of it is one setting: move the folder and point
`FRIDGE_DATA_ROOT` at its new place. The SDK, when it reads media on your machine (to compute embeddings or hashes),
puts its own `FRIDGE_DATA_ROOT` in front of a relative path. A full path names the old place in every sample.

When media has moved, do one of three things:

1. **Put it back where the paths say.** Mount the drive at the path it had, or, for relative paths, change
   `FRIDGE_DATA_ROOT`. Nothing in the database changes.
2. **Copy the samples into a new dataset with new paths.** `add_samples_from` with `path_prefixes` gives each copy
   a new path. Copy into a new, empty dataset: a sample the target already has at a new path is kept, and the
   source's is skipped as copied.

   ```python
   old = Dataset("field photos")
   moved = Dataset("field photos (moved)")
   moved.add_samples_from(old, path_prefixes={"/media/usb/field": "/data/field"})   # the drive copied to /data
   # {"seen": 120000, "added": 120000, "skipped": 0, "rewritten": 120000}
   ```

   To make the paths relative to the data root instead, name the folder under it:
   `path_prefixes={"/media/usb/field": "field"}` (with `FRIDGE_DATA_ROOT=/data`). Every old path contains `field`,
   so this check reads every path of the source once before copying (below).

   Open a few samples of the new dataset, and when it is right, delete the old one (`old.delete()`).
3. **Add the samples again** from where they came from (your import script) with the new paths. The samples under the
   old paths stay until you delete them.

How `path_prefixes={old: new}` works:

- A path that starts with `old` at a folder boundary (it is `old`, or `old` then `/`) has that start replaced by
  `new`, and keeps the rest exactly: `/media/old` touches `/media/old/a.jpg`, not `/media/older/a.jpg`. A trailing
  `/` makes no difference. When several `old`s fit, the longest wins. A path no `old` fits is copied unchanged.
- `new` (and `old`) may be a local folder, a path relative to the data root (`""` is the data root itself), or a cloud
  location: `{"/media/usb/field": "s3://bucket/field"}` gives S3 paths.
- The same replacement is made in every text value of the sample's metadata, at any depth: the other media paths
  (extra media fields, a heatmap's `map_path`, a mask's `maskPath`, a point cloud's `path`, an object's
  `parent_filepath`). Any text value that starts with `old` at a folder boundary is replaced, so choose an `old`
  that only paths start with. Nothing else changes.
- A sample is matched in the target by its new path, so a copy that stops part-way is resumed by running it again
  with the same arguments: what it copied is skipped. The answer's `rewritten` counts the samples added with a new
  `filepath`.
- **It never merges two samples.** When the rule would give two samples of the source the same path (a new path
  equal to another sample's path, new or unchanged), the copy is refused before anything is written, with a
  `ValueError` that names the two. Checking costs little in the usual case: the server looks for paths already
  under each `new` (one pass over the source's rows, which sends nothing back when the folder is new). A `new` that
  most paths contain (the data root `""`, `"/"`, a short relative folder), or two `old`s sent to the same folder,
  can make the client read every path of the source once before copying (about a minute per million samples at the
  default `batch_size`, half that at 5,000), keeping one page in memory. A source held in memory (below) is
  checked there.
- The source is only read. A copy into the dataset it comes from is refused.

**A copy keeps objects with their images.** An object (`media_type` `object`) names its image by sample id
(`metadata.parent_id`), and each server numbers its samples itself, so the copy writes the images before the objects
(also when it is run again) and gives each object the id, in the target, of the sample at its image's path (after
`path_prefixes`). An image the target already has at that path counts, whether an earlier copy brought it or it was
there before the copy. An object whose image isn't in the target (not in the copied view and not there already, or a
`parent_id` that names no image of the source) is copied with `parent_id` null, never pointing at another sample.
The answer's `objects_without_image` counts every object the copy added without an image there, for whatever
reason (one with no `parent_id`, or one that isn't a sample id, too); that key is there whenever the copied view
holds objects. Only
objects are touched: another sample's `parent_id` (a `to_patches` crop names its image in another dataset) and a
`parent_id` that isn't a sample id are copied as they are. A copy made with an earlier version of the SDK left its
objects without their images, and copying again skips them as already there: delete them in the copy
(`copy.filter(media_type="object").delete_samples()`) and copy again. A view with no objects costs one count more
than before. With objects, each batch of objects adds two small reads: about 15 seconds for 200,000 objects on a
test server, a fifth of the time that copy took without vectors, and less of a copy that carries vectors. A view
cut with `limit()` or `skip()` reads its ids and media types once first, and a similarity result is fetched again
by id (its rows lack the heading and the array fields).

What a copy carries: every sample with its metadata, tags, location, heading, array fields, vectors and hashes
(`embedding_fields` and `hash_fields` choose which), and objects with their images. What it doesn't: the dataset's
versions, saved views, field descriptions and private marks, access settings, promoted indexes, its id (links name
the old dataset) and its mirrors (a follower keeps following the old dataset). A large dataset sends every vector
again, through the machine running the copy, and the database needs room for both datasets until the old one is
deleted. **Mark private fields again on the copy before the assistant is used on it**, and write the descriptions
again: a field whose values were kept from the assistant in the old dataset isn't marked in the copy, so the
assistant can read it there until it is ([keeping a field's values back](ASSISTANT.md#keeping-a-fields-values-back)).
Sharing fails safe: a new dataset is private.

A copy reads a dataset, a view of one (a filter, a selection cut with `limit()` or `skip()`, a similarity result)
or a version's view (`dataset.version("v1")`): a version's samples are copied as the version holds them, with the
same path rule, check and objects; their vectors and hashes are the dataset's current ones (a version doesn't keep
them), none for a sample deleted since. Anything else is refused before anything is read.

A copy reads its source a page at a time, in bounded memory, except a source that filters would change: a view cut
with `limit()` or `skip()`, a similarity result, and a version's view cut with `limit()`. Such a source is held in
memory for the copy, as the id, path and media type of each of its samples: about 400 MB per million samples
(measured with paths of about 55 characters; shorter paths take less), a tenth more with `path_prefixes`.

#### Sample Properties

```python
sample.id                # Sample ID (int, set after adding to dataset)
sample.filepath          # Path to media file (str)
sample.media_type        # Media type: "image", "video", etc. (str)
sample.metadata          # Custom metadata (dict)
sample.tags              # List of tags (list[str])
sample.location          # GeoJSON point (dict | None)
sample.heading           # Compass heading in degrees (float | None)
sample.embeddings        # {field_name: vector} to upload (dict); empty on samples read back
sample.hashes            # Hashes to upload (dict[str, str], e.g. {"dhash_8": "abc123"}); empty on samples read back
sample.created_at        # Creation timestamp (ISO-8601 string)
sample.last_modified_at  # Last update timestamp (ISO-8601 string)
```

#### Working with Sample Fields

Freedom Ridge supports dynamic field assignment. You can add custom fields to samples using either attribute assignment or dictionary access:

```python
# Method 1: Direct attribute assignment
sample.weather = "sunny"
sample.temperature = 75.5
sample.scene = "highway"

# Method 2: Via metadata dictionary (also works!)
sample.metadata["speed"] = 65
sample.metadata["num_vehicles"] = 3

# Both methods are equivalent!
print(sample.weather)  # "sunny"
print(sample.metadata["weather"])  # "sunny"
print(sample.speed)  # 65
print(sample.metadata["speed"])  # 65
```

**How it works:**
- Custom fields are automatically stored in the `metadata` dictionary
- Both `sample.field` and `sample.metadata["field"]` access the same data
- No need to pre-declare fields - add them dynamically as needed
- Fields automatically persist when you add the sample to a dataset

**Examples:**

```python
# Add any type of field
sample.quality_score = 8.5  # float
sample.annotator_name = "Alice"  # string
sample.contains_errors = False  # boolean
sample.object_count = 42  # integer
sample.categories = ["person", "car"]  # list
sample.extra_data = {"key": "value"}  # dict

# All fields accessible via both methods
assert sample.quality_score == sample.metadata["quality_score"]
assert sample.categories == sample.metadata["categories"]
```

#### Iterating Through Samples

Use `iter_samples()` on any view for efficient iteration with optional progress bars:

```python
# Basic iteration
for sample in dataset.all():
    print(sample.filepath)

# With progress bar
for sample in dataset.all().iter_samples(progress=True):
    process(sample)

# Filtered iteration with progress
for sample in dataset.filter(scene="highway").iter_samples(progress=True):
    process(sample)
```

##### Efficient Field Selection

Use `select_fields()` to fetch only some columns. It saves work only when every
selected field is one of `id`, `filepath`, `media_type`, `tags`, `created_at`,
`last_modified_at`, `metadata` or a registered array field:

```python
# Only fetch id and filepath (skips the metadata JSON for every row)
for sample in dataset.all().select_fields(["id", "filepath"]).iter_samples(progress=True):
    print(sample.filepath)
```

Selecting a metadata key such as `scene`, or `location`/`heading`, falls back to
full rows: the call still works, but is no faster.

##### Auto-save Modifications

Use `autosave=True` to automatically save changes after each iteration:

```python
# Automatically save all modifications
for sample in dataset.filter(scene="highway").iter_samples(autosave=True):
    sample.tags.append("processed")
    # No need to call sample.save() - it's automatic!
```

The loop saves every sample the view reads, and a condition without a value narrows nothing there
([Bulk Edits by a View](#bulk-edits-by-a-view)).

##### Batch Size Tuning

A view's `iter_samples()` fetches pages of the view's `limit()` if one is set,
otherwise 1000 rows (`dataset.iter_samples()` always defaults to 1000):

```python
# Custom batch size for memory-constrained environments
for sample in view.iter_samples(batch_size=100):
    process(sample)

# Larger batches for faster processing (if you have memory)
for sample in view.iter_samples(batch_size=5000):
    process(sample)
```


#### Metadata Schema

Metadata is a flexible JSON object. Common patterns:

```python
metadata = {
    # File info
    "filename": "cat_001.jpg",
    "file_size": 1024000,
    "file_date": "2024-03-15",
    
    # Image properties
    "width": 1920,
    "height": 1080,
    "brightness": 0.75,
    "aspect_ratio": 1.778,
    
    # ML annotations
    "detections": [
        {"bbox": [10, 20, 100, 200], "label": "cat", "confidence": 0.95}
    ],
    "classification": {"label": "cat", "confidence": 0.98},
    
    # Custom fields
    "quality_score": 8.5,
    "annotator": "alice",
    "notes": "High quality sample"
}
```

#### Dates and times

A `datetime` or `date` can go straight into metadata, or be a filter value; the SDK sends it as ISO-8601 text:

- A `datetime` with a time zone is sent as it is: `datetime(2026, 6, 1, 17, 5, tzinfo=timezone.utc)` is
  `"2026-06-01T17:05:00+00:00"`.
- A `datetime` without a time zone (such as `datetime.now()`) is the local time of the machine running the script,
  so it is sent with that machine's offset: `datetime(2026, 6, 1, 17, 5)` on a machine in California (UTC-7 in June)
  is `"2026-06-01T17:05:00-07:00"`. Text without an offset would be read as UTC, seven hours off.
- A `date` is sent as `"2026-06-01"`.
- Text is never changed: `"2026-06-01T17:05:00"` is stored as written.

A filter value is sent the same way (`dataset.filter(captured_at__gte=datetime(2026, 6, 1))`, or a filter dict you
build), so it matches the data the same machine wrote; so is a `datetime` anywhere else in a request, such as
`lookup_samples` values. The server compares a datetime field's values as moments, whatever offset each was
written with, and sorts the samples without one last ([Dataset management](DATASET_MANAGEMENT.md#dates-and-times)).

#### A value must fit its field's type

A field (a top-level metadata key) takes its type from the first write that carries it: the kind its values share,
or `string` when they are of more than one kind. Every later write keeps that type. A value that fits it is stored
as sent; a value of another kind is converted where nothing is lost, and refused where something would be:

| field's type | fits | converted (and stored, counted and listed as) | refused, for example |
|---|---|---|---|
| `number` | a number (not true or false) | a text written as a plain decimal number: `"4"`, `"-3.5"`, `"4.0"`, `"4.50"`, `"-0"` become the number that same text sent as a JSON number is stored as (`4`, `-3.5`, `4.0`, `4.5`, `0`) | `"07"`, `" 4"`, `"+4"`, `"4."`, `".5"`, `"1e3"`, `"NaN"`, `""`, `true` |
| `boolean` | true, false | exactly the texts `"true"` and `"false"` | `"True"`, `"yes"`, `1` |
| `string` | any single value: a text, a number, true or false, each as sent | | a list, an object |
| `datetime` | a text in the [datetime form](#dates-and-times) | | `""`, `"soon"`, a number |
| `list` | a list | | anything else: no list is made from one value |
| `object` | an object | | anything else |

`null` is no value: it fits every type and unsets as before. Values inside a list or an object are not judged. A
field with no type yet never converts, and a first write that mixes a list or an object with other kinds is refused
(one that mixes single values makes a `string` field, each value as sent).

A refused write writes **nothing** of its request: no sample, no field, no tag, no vector. The SDK raises
`fridge.FieldTypeError`, a `requests.HTTPError` whose `fields` lists each field at fault, in name order: its
`field` (a mirror's own with its `@local.` prefix), `type`, `count` (how many of the request's values don't fit), one
`sample` (`{"filepath"}` when adding, `{"id"}` otherwise) and the `value` that sample sent (a longer one cut to the
first 200 characters of its JSON text, as a text, with `value_shortened`). A value set on samples a filter finds has
no `count` or `sample`; a first write's mix is `{"field", "type": None, "kinds"}`. Retrying won't pass: change the
field's type, or clear the field, or fix the data.

```python
try:
    dataset.add_samples(batch)
except fridge.FieldTypeError as error:
    for field in error.fields:
        print(field["field"], field["type"], field.get("count"), field.get("sample"), field.get("value"))
```

- `add_samples` sends one request per call: an importer that sends batches has written the batches before the
  refused one. A sample not written, being a duplicate (`"skip"`, `"error"`), is not judged.
- A value sent back as the sample stores it is not judged (`save()` sends the whole metadata, `"update"` sends the
  whole sample), so a sample holding a value from before this rule can still be saved with another field changed.
- `set_values`, `set_values_per_sample` and `set_values_per_sample_multi` are judged when asked for, before any
  sample is written; a value set on many samples counts once a sample named. Their request gives a new field its
  type, in the schema at once, and a write before the job's first unit is judged by it; one that no sample holds
  when the job ends, or when it is discarded, is forgotten again. Each unit judges what it writes by the field's type
  then: a field cleared, or forgotten, and given another type by another write meanwhile fails the job with the 422's
  answer in its error (that unit wrote nothing, those before it stay), and such a job can only be discarded. A
  rename's or a clone's job fails the same way when its target has lost the type it took.
- `add_samples_from` adds through `add_samples` and names, with each batch, the source's types of that batch's
  fields: a view's are its dataset's, a version's its own. They are read once, at the start: a source field whose
  type is changed while the copy runs is copied by the type read. So copied into a dataset that has none of its
  fields, a source whose values fit their types is never refused, in whatever order and batches it is written, and
  the copy's fields have the source's types. Into a dataset that has a field of another type, that type judges, and a
  value that doesn't fit refuses its batch (the batches before it are written). A source that still holds a value
  its own field doesn't take (one from before this rule, a mirror of an older primary, or a field the upgrade left) is
  refused the same way, naming the field: fix it in the source. `python -m fridge.sync_between_instances` names the source's types the
  same way.
- Two writes that first give one field a type at once: one wins, and the other gets a 409 that the SDK retries; the
  retry is judged by the type the field took.
- A rename or a clone with `overwrite` onto a field that has values is refused (422, `overwrite_does_not_fit`, with
  the count and one sample) when a value the target keeps does not fit the type it takes from the source; nothing
  is converted there: clear the target first, change its type first (which converts), or don't overwrite.
- A type change by hand (`set_field_type`, Dataset Settings > Fields) keeps the same rule for what is stored: a stored
  value that fits the new type stays, one that converts to it is converted (texts to numbers, `"true"` and `"false"`
  to yes/no), and if one does neither the change is refused (422 `type_change_refused`, with `field`, `from`, `to`,
  `count` and one `sample` `{id, filepath}`; no stored value is shown) and nothing changes. So text to number passes
  when every value is a number or a text that converts, and number to text, or list to text with no list stored,
  rewrites nothing. To `unknown` it is refused while the field holds a value: clear the field instead. It can't be
  done while a bulk job on the dataset is unfinished, a stopped one too (until it is discarded), nor on an indexed
  field. A change with values to convert on a dataset of more than 1,000 samples runs as a job (the SDK waits for
  it; `wait=False` returns the Job): until it ends the field takes no other write (a write of it gets a 409 the SDK retries until the job
  ends), and writes of the dataset's other fields go on. It converts first and changes the field's type last, so a
  job stopped half way leaves a text field holding the numbers it made; it is not resumed, but asked for again.
- When a database comes to this release, its stored values are made to fit once ([Upgrading](UPGRADING.md#stored-values-made-to-fit-their-types-migration-0046)):
  what converts is converted, a field whose values another type takes as they are takes that type, and a field no
  one type takes (a list among texts) is left and named; a copy of its dataset is refused until it is fixed. A version restore ends the same way: its answer lists the
  fields it `repaired` and the fields it `left`.
- The quality scores (`compute_uniqueness`, `compute_representativeness`, and normalizing them) are numbers: a
  `metadata_field` that exists and is not a number field, a text field too, is refused at the first chunk, with the
  field and its type only.

#### Location

Location is a GeoJSON Point or a `(longitude, latitude)` pair:

```python
location = {
    "type": "Point",
    "coordinates": [longitude, latitude]  # Note: longitude first!
}

# San Francisco, both forms
location = {"type": "Point", "coordinates": [-122.4194, 37.7749]}
location = (-122.4194, 37.7749)
```

Anything else raises `ValueError` before a request is sent. Samples read back
always carry the GeoJSON form.

---

## Sample Modification

Freedom Ridge supports modifying samples after they've been added to a dataset.

### Saving Individual Samples

```python
# Get a sample and modify it
sample = dataset.filter(scene="highway").first()

# Modify tags
sample.tags.append("reviewed")
sample.tags.remove("pending")

# Modify metadata
sample.metadata["quality_score"] = 9.5
sample.metadata["reviewed_by"] = "alice"

# Or use attribute access
sample.quality_score = 9.5

# Save changes
sample.save()
```

`save()` always sends the sample's metadata, so it needs edit in the dataset. With tag only, change
tags with `tag_samples` and `untag_samples` (below), which need tag.

### Bulk Tagging

```python
# Get sample IDs from a view
view = dataset.filter(scene="highway").limit(100)
ids = view.ids()

# Add tags to multiple samples
dataset.tag_samples(ids, ["processed", "batch_1"])

# Remove tags from multiple samples
dataset.untag_samples(ids, ["pending"])
```

### Bulk Metadata Updates

```python
# Set ONE field to the SAME value on many samples — a single bulk request
view = dataset.filter(scene="highway").limit(100)
dataset.set_values(view.ids(), "reviewed", True)

# Set a DIFFERENT value per sample (e.g. scores)
dataset.set_values_per_sample("priority", {12: 0.9, 15: 0.3, 21: 0.7})
```

### Bulk Edits by a View

```python
dataset.filter(scene="highway").tag_samples(["processed"])     # and untag_samples
dataset.filter(scene="highway").set_values("reviewed", True)
dataset.all().tag_samples(["seen"])                            # every sample of the dataset
```

A view with no filter means every sample. The filter of any other view must be complete, as
[a delete's must](#deleting-samples-by-a-view), where the values that count are listed: an edit by a filter with a
condition that has no value is refused (400, raised as the usual `requests.HTTPError`), the message names the condition,
and nothing is changed. It holds for `tag_samples`, `untag_samples`, `set_values`, `delete_samples` and
`delete_embeddings`, on a mirror too. Three calls that a script may hold:

```python
# An exclusion that came out empty. It leaves nothing out, so leave it out:
view = dataset.all()
if done:                                              # view.exclude(F("id").is_in([])) is refused
    view = view.exclude(F("id").is_in(done))
view.tag_samples(["todo"])

# "Has a value" is exists(), not a comparison with None:
dataset.filter(F("farm").exists()).tag_samples(["known"])    # F("farm") != None is refused

# A saved view with a card that is not filled in: on the page the card narrows nothing. Fill it in or take it out,
# and save the view again:
dataset.load_view("to review").tag_samples(["done"])
```

What the server is not told to write, it can't check: a view that is only read may have such a filter, and a condition
without a value then narrows nothing. A script that reads by it and writes what it read changes more than was meant,
without an error: a loop with `iter_samples(autosave=True)`, or `other.add_samples_from(view)`, which copies every
sample. Where a threshold or a list is computed, check that it is not empty first.

## Sharing a dataset

A dataset is shared with users and with groups, each at a level: `"view"`, `"tag"`, `"edit"` or
`"manage"`, each including the ones before it ([Access levels](AUTHENTICATION.md#access-levels)). These
calls need manage in the dataset. A refusal raises `requests.HTTPError` with the server's reason, such as
`This needs manage access to the dataset`.

```python
ds = Dataset.from_id(12)

ds.grant_access(group="team-2", level="view")   # a group, by name: browse and export, no changes
ds.grant_access(17, level="tag")                # a collaborator (user id 17): tags, nothing more
ds.grant_access(17)                             # no level: a new share is edit, an existing one keeps its level

ds.list_access()
# {"is_global": False, "everyone_level": "view",
#  "grants": [{"user_id": 17, "username": "ada", "level": "tag", ...}],
#  "group_grants": [{"group_id": 3, "name": "team-2", "level": "view", ...}]}

ds.revoke_access(17)
ds.revoke_access(group="team-2")                # a group with no share here: nothing to do

ds.set_everyone_level("view")                   # global: every signed-in user can view it
ds.set_everyone_level(None)                     # private again; the shares stay

ds.access_level                                 # your own level here, such as "manage"
```

- `grant_access(user_id=None, *, group=None, level=None)` takes exactly one of `user_id` and `group`
  (a group's name). Without `level`, a new share is edit and an existing share keeps its level, so
  `grant_access(user_id)` does what it did before levels. Granting again with a level sets that level,
  a lower one too. It returns the share: `dataset_id`, `user_id` (or `group_id` and `group`) and `level`.
- `list_access()` returns `is_global`, `everyone_level` (what the dataset gives every signed-in user
  while it is global), `grants` and `group_grants`. A user's share has `user_id`, `username`, `email`
  (in an administrator's answer only, otherwise `None`), `role`, `level`, `granted_by_user_id`,
  `granted_by_username` and `created_at`; a group's share has `group_id`, `name`, `level`,
  `granted_by_user_id`, `granted_by_username` and `created_at`.
- `revoke_access(user_id=None, *, group=None)` removes only that share: the user can still reach the
  dataset through a group's share or the everyone level.
- `set_everyone_level(level)`: `"view"`, `"tag"` or `"edit"` makes the dataset global at that level, and
  `None` makes it private. `Dataset(name, is_global=True)` creates a dataset that is global at view, and
  `Dataset(name, is_global=True, everyone_level="edit")` one that every power user can edit, as a global
  dataset was before levels (`client.create_dataset(..., everyone_level=...)` too). An everyone level
  other than view, tag or edit raises `ValueError` before anything is sent.
  `client.update_dataset(id, is_global=...)` still works, and keeps the dataset's everyone level: view
  unless a manager set another.
- `access_level` asks the server each time, so it counts a share changed since the dataset was loaded.
  An administrator has manage everywhere, a guest view at most.
- A wrong combination (both or neither of `user_id` and `group`) or an unknown level raises `ValueError`
  before anything is sent.
- Administrators create groups and choose their members in the app (Settings → User Management); the
  SDK doesn't manage users or groups.
- The client has the same calls: `client.grant_dataset_access(dataset_id, user_id=None, *, group=None,
  level=None)`, `client.revoke_dataset_access(dataset_id, user_id=None, *, group=None)`,
  `client.list_dataset_access(dataset_id)` and `client.set_dataset_everyone_level(dataset_id, level)`.
- A server older than access levels would ignore a level. A grant at view, tag or manage, and
  `set_everyone_level("view")` or `("tag")`, first read the dataset (`GET /api/datasets/{id}`): only a
  server with levels answers its `access_level`, and on another one the call raises `RuntimeError`
  before anything changes. A grant without a level or at edit, and `set_everyone_level("edit")` or
  `(None)`, send no extra request: an older server does the same with them. A dataset can't be read
  before it exists, so creating one global at view or tag takes two requests: it is created private at
  that level, then made global (`PATCH {"is_global": true}`) once the answer shows a server with levels
  (it names `everyone_level`). On an older server the call raises `RuntimeError` instead, and the new
  dataset stays, empty and private: it is never global there. Every other create is one request.

---

## Aggregations

Compute statistics on a view. All run **server-side** and respect the view's
filters, but not its `limit()`, `skip()` or `order_by()`: they always cover every
matching sample. `sum`, `mean` and `std` return `0.0` when nothing matches.
Multiple aggregations can be batched into one request with `aggregate()`.

### Count Values / Distinct (exact)

```python
# Exact, discrete per-value counts (uncapped by default; pass limit=N for top-N)
view = dataset.filter(weather="clear")
scene_counts = view.count_values("scene")
# {"highway": 1500, "city street": 800, "residential": 500}

# Distinct values (exact, uncapped)
weathers = dataset.all().distinct("weather")
# ["clear", "rainy", "foggy", "snowy", ...]
```

> `count_values`/`distinct` return **exact discrete** values (not bucketed or
> top-50-capped). For numeric binning use `histogram_values()`.

### Numeric statistics

```python
lo, hi = dataset.all().bounds("speed")           # exact min/max
avg    = dataset.filter(scene="highway").mean("speed")
total  = dataset.filter(scene="highway").sum("speed")
sd     = dataset.all().std("speed")
qs     = dataset.all().quantiles("speed", [0.1, 0.5, 0.9])
# {0.1: 12.0, 0.5: 47.5, 0.9: 88.0}
```

### Histogram

```python
hist = dataset.all().histogram_values("speed", bins=10)
# [{"key": 1, "count": 1000, "label": "0.00 - 5.00", "range": {"min": 0.0, "max": 5.0}}, ...]
```

### Batched aggregations (one request)

```python
results = dataset.filter(scene="highway").aggregate([
    {"field": "speed", "op": "mean"},
    {"field": "speed", "op": "std"},
    {"field": "speed", "op": "quantiles", "quantiles": [0.25, 0.5, 0.75]},
    {"field": "weather", "op": "count_values"},
])
# results is a list, one entry per aggregation (each {"op", "field", "value"})
```

Supported ops: `count`, `with_value` (how many samples have the field, as an
`exists` filter counts them), `sum`, `mean`, `std`, `min`, `max`, `bounds`,
`quantiles`, `histogram` (with `bins`: the buckets `histogram_values` gives, over
the values `bounds` counts) (numeric; a datetime field's instants as seconds since
1970 UTC); `count_values` (commonest first, ties by value), `distinct`, `values`
(categorical/any, with optional `limit`) and `distinct_count` (how many distinct
values). The operations on one field are answered from one read of the samples
where one read can give them, so batching them costs about what one does.
`view.schema()` returns the dataset field schema.

---

## Dataset Quality & Curation

Score and curate datasets from their embeddings (compute embeddings first). Each
`compute_*` writes a per-sample score into metadata you can then sort/filter on,
then refreshes field stats. `compute_uniqueness`, `compute_representativeness` and
`find_duplicates` run SERVER-SIDE over the per-field HNSW index (build it once with
`dataset.build_ann_index("clip")` or `scripts/build_ann_indexes.py`) — chunked,
bounded memory, resumable, and they score ALL samples (no cap). The index build is
a server job (Jobs panel: progress, cancel); `build_ann_index` waits for it
(`timeout=3700`) and returns `{"field", "dim", "index", "built", "seconds"}`, or
`{"built": False, "detail": "index already exists"}`; `wait=False` returns a `Job`. The server builds one index at
a time (field and vector indexes alike), so a build can first wait for another, for hours if that one is a large
vector index; `timeout` ends the SDK's wait, not the job, which still runs when its turn comes (a second call joins
it). `find_unique` (farthest-point) stays client-side and is
approximate-by-sample (`sample_size=`, default 200k; `-1` for all). `max_samples=`
is accepted but ignored on the server-side methods.

```python
# How unique/redundant each sample is (cosine k-NN distance, normalized 0..1)
dataset.compute_uniqueness(field_name="clip")          # -> metadata["uniqueness"]
most_unique = dataset.all().order_by("uniqueness", descending=True).limit(50)

# How representative (close to the data centroid) each sample is
dataset.compute_representativeness(field_name="clip")  # -> metadata["representativeness"]

# Prediction difficulty from a stored logits/probabilities field (normalized
# softmax entropy). You must have stored model outputs per sample.
dataset.compute_hardness("pred_logits")                # -> metadata["hardness"]

# Pick a diverse coreset of N samples (farthest-point sampling) to label first
ids = dataset.find_unique(500, field_name="clip")
dataset.tag_samples(ids, ["to_label"])
```

## Duplicate Detection

Freedom Ridge finds duplicates three ways — exact pixel, exact perceptual-hash, and
embedding (near-duplicate):

```python
# 1) Exact, pixel-identical duplicates (ignores file format / re-compression)
dataset.compute_content_hashes()                 # MD5 of decoded pixels -> "md5" hash field
res = dataset.find_exact_duplicates()            # one page (limit=50) of groups
# {"groups": [{"sample_ids": [...], "size": N, ...}, ...], "total_groups": T, "field_name": "md5"}
next_page = dataset.find_exact_duplicates(offset=50)

# 2) Exact perceptual-hash duplicates (run compute_hashes() first); same paged dict
res = dataset.find_duplicate_hashes("phash_8")

# 3) Embedding near-duplicates (semantic; needs embeddings)
groups = dataset.find_duplicates(field_name="clip", thresh=0.04)
# groups is a list of sample-ID lists (size >= 2)

# Exact duplicates of ONE sample (powers the UI "Show Duplicates" button)
dups = dataset.sample_duplicates(sample_id)            # {"sample_ids": [...]}; "_any" field by default
dups = dataset.sample_duplicates(sample_id, "_all")    # identical on every hash field
dups = dataset.sample_duplicates(sample_id, "phash_8") # identical on one specific field

# Browse / clean up the redundant copies (keeps one representative per group)
dups = dataset.duplicates_view(groups, keep_first=True)
for sample in dups:
    print(sample.id, sample.filepath)
```

---

## Structured Labels

Attach typed labels to samples. They render in the grid/modal (boxes, polygons,
keypoints, masks, heatmaps) and are filterable per-object. The classes are thin
wrappers over the metadata conventions — they serialize to plain JSON, so they
upload exactly like dicts with `add_samples`, no conversion needed.

```python
from fridge import (Sample, Detection, Detections, Classification, Classifications,
                    Polyline, Polygon, Polylines, Keypoint, Keypoints,
                    Segmentation, InstanceMask, InstanceMasks, Heatmap)

sample = Sample("/img.jpg")

# Object detections — bbox is [x, y, width, height], normalized (0-1) or pixels
sample.predictions = Detections([
    Detection("car", bbox=[0.1, 0.2, 0.3, 0.4], confidence=0.92),
    Detection("person", bbox=[0.5, 0.1, 0.1, 0.3], confidence=0.71, occluded=True),
])

# Classification (single) or Classifications (multi-label)
sample.ground_truth = Classification("highway", confidence=1.0)

# Polygons / polylines (points are [[x, y], ...]; Polygon = closed+filled)
sample.lanes = Polylines([Polyline("lane", points=[[0.1, 0.9], [0.4, 0.5]])])
sample.regions = [Polygon("field", points=[[0, 0], [1, 0], [1, 1], [0, 1]])]

# Keypoints (pose) and on-disk masks/heatmaps
sample.pose = Keypoints([Keypoint(points=[[0.5, 0.2], [0.5, 0.5]], label="spine")])
sample.seg = Segmentation("s3://bucket/mask.png", labels=["road", "car"])
sample.prob = Heatmap("s3://bucket/heat.png", range=(0, 255), colormap="viridis")

# Instance masks, each with its label, in one field (see "Lists of instance masks")
sample.instances = InstanceMasks([InstanceMask("s3://bucket/masks/1.png", "car", confidence=0.9)])

dataset.add_samples([sample])
```

Each object carries a stable-ish `id`, optional `confidence`, and arbitrary
`**attributes`. The same shapes can be hand-built as dicts if you prefer.

### Mask overlays and annotation colours

A mask is a metadata field whose value is `{"maskPath": "..."}`, which
`Segmentation` writes for you. A plain path string is not drawn as a mask. The mask
PNG follows the same rules as `filepath` (inside `FRIDGE_DATA_ROOT`, or `s3://`) and
may differ in size from the image; it is scaled to fit. Two kinds of mask are
drawn:

- **Index masks:** the red channel of each pixel is a class ID; 0 (or alpha 0)
  is background and is not drawn. Name the classes with integer-string keys.
- **RGB masks:** each pixel is painted in its own colour. Key the class names by
  `"#rrggbb"` colour to get a legend.

Class names and colours are dataset settings, stored in `segmentation_config`
(edit; the SDK call below is `PATCH /api/datasets/{id}`):

```python
sample = Sample("/data/images/img_001.jpg")
sample.segmentation = Segmentation("/data/masks/img_001.png")   # an index mask
dataset.add_samples([sample])

dataset.client.update_dataset(dataset.id, segmentation_config={
    # class names per mask field; default_mask_targets applies to every mask field
    "mask_targets": {"segmentation": {"1": "road", "2": "car", "3": "person"}},
    "default_mask_targets": {"1": "road", "2": "car"},
    "color_scheme": {
        "opacity": 0.5,                  # overlay opacity, 0-1
        "fields": {
            "segmentation": {            # mask colours by class ID
                "colorByAttribute": "label",
                "idColors": {"1": "#22c55e", "2": "#3b82f6", "3": "#ef4444"},
            },
            "predictions": {             # box or polygon colours by label
                "colorByAttribute": "label",
                "valueColors": {"car": "#3b82f6", "person": "#ef4444"},
            },
        },
    },
})
```

Each `fields` entry may also set its own `opacity`. Without colours, classes take
distinct colours from a built-in palette. Colours can also be edited in the
**Segmentation Settings** panel of the web app.

### Model predictions as mask overlays

Freedom Ridge never runs a model. Run it yourself, save its predictions as masks, and
add them as a mask field: each model version becomes an overlay you can switch on
next to the image's other masks.

- **Masks:** one index-mask PNG per image, at the model's output size; it is scaled
  to the image without blending classes. Put them where the server can read them:
  inside `FRIDGE_DATA_ROOT`, or in an S3 bucket that a storage configuration serving
  the dataset covers ([S3 permissions](S3_PERMISSIONS.md)). Give each model version
  a folder of its own and never overwrite a mask in place, since the server and
  browsers cache media by its path. Keep a record of the model (its source, commit,
  checksum, classes) in that folder too; Freedom Ridge does not store one.
- **The field name says which model it is.** The name is what the web app shows of
  a prediction, so make it complete, for example task, version and commit:
  `prediction_roads_v1_4_0_1a2b3c4`. Two models must never share a name. Field names
  are letters, digits and `_` (at most 128, starting with a letter or `_`). A `.`
  makes a nested field, so write a version's dots, and any `-`, as `_`.

```python
from pathlib import Path
from fridge import Segmentation

folder = "s3://my-predictions/roads/1a2b3c4"      # this model version's masks
field = "prediction_roads_v1_4_0_1a2b3c4"
dataset.set_values_per_sample_multi({          # the images the model ran on
    s.id: {field: Segmentation(f"{folder}/masks/{Path(s.filepath).stem}.png")}
    for s in view.iter_samples()
})

# Class names and colours: add this field's entries. update_dataset replaces the whole
# segmentation_config, so start from the current one.
config = dataset.client.get_dataset_by_id(dataset.id).get("segmentation_config") or {}
config.setdefault("mask_targets", {})[field] = {"1": "road", "2": "car"}
config.setdefault("color_scheme", {}).setdefault("fields", {})[field] = {
    "colorByAttribute": "label",
    "idColors": {"1": "#22c55e", "2": "#3b82f6"},
}
dataset.client.update_dataset(dataset.id, segmentation_config=config)
```

Each version is its own toggle under **Overlays** in the sample view, so versions are
compared by switching them on one at a time or together. To remove one, call
`dataset.clear_field(field)` and then delete its entries from `segmentation_config`
the same way: clearing a field leaves them, so a field that is cleared and written
again keeps its class names and colours. `rename_field` carries them to the new name
and `clone_field` copies them.

A prediction field is a value in each predicted sample's metadata. Predicting the
images you will review (a view of thousands) is cheap; writing a field for every
model version across millions of samples rewrites all those rows and grows the
metadata indexes each time.

### Lists of instance masks

When an image has many objects, each with its own mask, one field holds them all: a list of masks, each with its
label, as a box field holds boxes. Use it in place of a field per mask (`instance_mask_000`, `instance_mask_001`,
...). A mask that belongs to a box is written on the box itself (a *box with a mask*).

| Form | Value | Drawn in | Use it for |
|---|---|---|---|
| A single mask | `{"maskPath": ...}` (`Segmentation`) | the class colours of `segmentation_config` (above) | one picture of class numbers: semantic segmentation |
| A masks list | `[{"maskPath", "label", "id", ...}, ...]` (`InstanceMasks`) | the colour of each mask's label | instance masks without boxes |
| Boxes with masks | `[{"label", "bbox", "maskPath", ...}, ...]` (`Detection(..., mask_path=...)`) | each box's colour, under its box | detections with masks: still a box field in everything (objects, export, patches) |

```python
from fridge import InstanceMask, InstanceMasks, Detection, Detections

sample.instances = InstanceMasks([
    InstanceMask("s3://bucket/masks/a-1.png", "cake", id=1),
    InstanceMask("s3://bucket/masks/a-2.png", "strawberry", id=2, confidence=0.81, detection_id="box-7"),
])
sample.boxes = Detections([Detection("cake", bbox=[0.1, 0.2, 0.6, 0.5], id="box-7", mask_path="s3://bucket/masks/a-1.png")])
dataset.add_samples([sample])
```

A mask has a `maskPath` (one picture, addressed as any media path), a `label`, and an `id`, text or a whole number,
different for every element of the list (`InstanceMask` makes one when none is given); optionally `confidence`,
`detection_id` (the `id` of a box in a box field of the same sample), `pixel_value` (below) and other attributes. The
picture is of the whole image, at any size: it is stretched to the image, as a single mask is, also for a box with a
mask (a `bbox` never says what part of the image the picture covers). A list is a masks list when its first element
has a `maskPath` and no `bbox`; with a `bbox` it is a box field. `InstanceMask` refuses (`ValueError`) what the app
could not draw: an `id` that is neither text nor a whole number (`True`, `7.5`, a list), and a `pixel_value` that is
no whole number from 1 to 255 (`"3"`, `0`, `2.5`, `True`; `3.0` is 3). It does not check that the ids of a list
differ, nor that a number `id` is within 2^53, which the app marks.

- **Listed:** the field is one row under **Overlays**, with one eye. `<field>.label` is a field of the sidebar, of the
  filters and of the query language (`instances.label = "car"`), and its eye switches the masks too. The Overlays
  row's filter is "has the field" or "has not", where an empty list and a null count as having it, as for every
  overlay row; `instances is not empty` finds the samples with at least one mask.
- **Drawn in the sample view and in the grid's cells.** Every mask is drawn in its label's colour, which is the
  colour a box with that label gets: set in **Dataset Settings > Visualization**
  (`segmentation_config.color_scheme.fields.<field>.valueColors.<label>`), else the built-in colour of the label. The
  opacity is the field's Mask Overlays setting there (0.6 when none is set). A box's mask is drawn in its box's
  colour, under the boxes; **Hide Labels** hides the boxes and their text and leaves their masks. A masks list draws
  no text: hovering a mask in the sample view names its label and its confidence.
- **In the grid** a cell draws its image's masks once its image has loaded, the picture the sample view shows at the
  cell's size, laid on the image as a single mask is. It asks for each distinct file of its list once, under the same
  address as the sample view (so the browser's kept answer serves both), and nothing when its image has no mask of a
  field that is on. A page asks for at most 16 mask files at once across its cells, the cells on the screen first;
  a refused request (429 or 503) is asked for again after the wait it names, up to 3 times, and a network error
  once; any other answer counts as failed at once. A cell draws the masks it can and shows one small mark when any
  of its masks is not drawn: its file could not be loaded (after its last try), its element cannot be drawn (the
  reasons the properties panel gives, below), or it is packed and this browser cannot read packed pictures exactly.
  Hovering the mark counts them by kind, for example "2 masks not drawn: 1 could not be loaded, 1 cannot be drawn.
  Open the sample to see why."; the sample view marks each in its list. The files are decoded and painted in the
  page's background workers, and the page itself only puts each painted piece on its cell's canvas, so loading masks
  makes no long pause. Scrolling with masks on costs the browser more than with them off: each cell's masks are a
  canvas the browser composes as a layer of its own, and on a large screen full of cells some scroll steps take up
  to about a tenth of a second (against about a fortieth with masks off). A sample opened over a grid that is still
  loading goes first: the grid starts no further mask request until the sample's masks are drawn or have failed (or
  it is closed), then goes on where it was. A version's grid draws the version's lists.
- **The properties panel** lists the masks as a box field's boxes are listed, each with a dot that hides it (a box
  with a mask: the box and its mask together; what was under it shows). A mask that cannot be drawn is marked there
  with why, and the others are drawn: no `id`; an `id` another element of the list has; an `id` that is a number past
  2^53 (a browser cannot hold it exactly) or is neither text nor a whole number; a `pixel_value` that is no whole
  number from 1 to 255 (a text `"3"` is not one); a file that could not be loaded.
- **Where masks lie over each other, a view shows the one on top: the smaller.** A mask's size is counted on one grid
  of 256 by 256 over the image (each picture taken to it by the nearest pixel, never blended); of two masks with the
  same count, the one with the smaller share of its own picture inside is on top, and of two with the same share
  too, the later in the list. So a part is never hidden by its whole, whichever is listed first.
- **Inside**, for a mask without `pixel_value`: every pixel of its picture that is not fully transparent and has a
  colour channel that is not zero. The number does not matter, so a picture made for a numbered field (painted with
  its class number) is a mask as it is. A single index mask reads red only: the two differ only for a colour picture
  with pixels whose red is 0 and green or blue is not. Masks should use full or no transparency: a partly
  transparent pixel's colour is what the browser's canvas gives back.
- **A version's** sample view draws the version's list; a version saved without metadata has none.
- **A list stored before this release** reads as classifications in the dataset's fields until the first write that
  holds the field, or a full statistics refresh: its Overlays row is typed as a classification (its eye draws the
  masks, and `<field>.label` works with the values it had), and the opacity and colour editors don't list it yet.
  The sample view draws its masks from the start. A field that holds classification lists and masks lists, at once or
  one after the other, reads as a masks list until a full refresh, and `<field>.label` holds both lists' labels; each
  value is drawn by its own form.
- **A list named `segmentation`** is a masks list like any other (`segmentation.label`); the class settings of that
  name are a single mask's.
- **A mirror** shows these masks only when its primary runs this release too ([FOLLOWERS.md](FOLLOWERS.md)).

**The file of one mask** is `GET /api/samples/{id}/media?field=<field>.maskPath&element=<id>` (with `version_id` for
a version's list): the file of the element of that list whose `id` is `<id>`, for a masks list and a box field
alike. The element is found by its `id`, never by its place in the list. An `id` stored as a number is found by its
whole number's text (`7` finds `7` and `7.0`); any other `element` is matched as text only (`07` finds the text
`"07"`, never the number 7). No element with that `id`, two of them, or one whose `maskPath` is missing or no text
answers 404, as a field with no value does; `element` on any other path, on a field that holds no list, or holding a
NUL character, answers 400.

#### Two forms: a file a mask, or packed

- **One file a mask:** each element names a picture that is that mask alone, the form Open Images ships and every
  tool and model writes.
- **Packed:** several elements name one picture, and each says which number in it is its own, `pixel_value` (1 to
  255): the mask is the pixels of that number. A pixel holds one number, so masks that overlap go to different
  pictures. The page asks for each distinct picture once and reads all its masks from it, so packing is worth it with
  many masks an image: each file is a request, in each cell of the grid as in the sample view, and the media route
  paces a browser at 200 files a second (a page of 200 cells with 50 masks each, a file each, takes 49 seconds or
  more; packed, about 9). An element
  without `pixel_value` that names a packed picture takes all its pixels that are not zero. One list may hold both
  forms, element by element.

A packed picture must be one whose numbers a browser reads exactly: **a PNG of bit depth 8 exactly, in gray** (or an
RGB or RGBA PNG with the number in red and every pixel fully opaque or fully transparent). A fully transparent pixel
has no number, and a number no element names draws nothing. Pictures other tools make mostly are not packed pictures,
and are read so:

- a 1-bit picture (what PIL writes for a true/false array): its 1 reads as 255;
- a palette picture (Pascal VOC's): a pixel reads as its colour's red, never its index;
- a 16-bit picture (Cityscapes'): a pixel reads as its top byte;
- COCO panoptic's pictures spread a number over three colours: only the red is read.

The page checks once that the browser reads a picture's numbers exactly. Where it does not, packed masks are marked
"cannot be read exactly in this browser" and not drawn; masks that are a file of their own are drawn as ever.

#### Packing masks into shared pictures

`pack_masks` packs true/false masks of one image (arrays of one shape) into as few 8-bit gray pictures as their
overlaps allow: a mask goes to the first picture it does not overlap, and a picture holds at most 255 masks.

```python
import numpy as np
from PIL import Image


def pack_masks(masks):
    """Pack true/false masks of one shape into 8-bit pictures. Returns (pictures, placements):
    mask i is the pixels of pictures[placements[i][0]] equal to placements[i][1], its pixel_value."""
    pictures, used, placements = [], [], []
    for mask in masks:
        mask = np.asarray(mask, dtype=bool)
        index = next((i for i, picture in enumerate(pictures) if used[i] < 255 and not picture[mask].any()), None)
        if index is None:  # it overlaps every picture so far, or they are full: start another
            pictures.append(np.zeros(mask.shape, dtype=np.uint8))
            used.append(0)
            index = len(pictures) - 1
        used[index] += 1
        pictures[index][mask] = used[index]
        placements.append((index, used[index]))
    return pictures, placements


def save_picture(picture, path):
    """An 8-bit gray PNG (mode L). Never save a true/false array: PIL writes it with 1 bit, whose 1 reads as 255."""
    Image.fromarray(picture.astype(np.uint8)).save(path)
```

Then each picture is saved and each mask names its picture and number:

```python
pictures, placements = pack_masks([found["mask"] for found in objects])   # objects: your masks and labels
paths = [f"/data/masks/{stem}-{i}.png" for i in range(len(pictures))]
for picture, path in zip(pictures, paths):
    save_picture(picture, path)
sample.instances = InstanceMasks([
    InstanceMask(paths[index], found["label"], id=n, pixel_value=value)
    for n, (found, (index, value)) in enumerate(zip(objects, placements))
])
```

### Class probabilities

A segmentation model's class probabilities per pixel can be shown instead of, or beside, its index mask. The app
turns each pixel into one class with a **rule** you can change while looking at a sample, and draws the classes in
the field's colours.

- **The file:** one 8-bit grayscale PNG per image with the N classes side by side: N planes of w × h, class k in
  columns `k*w` to `(k+1)*w`, each value `round(probability * 255)`. It may be smaller than the image (scaled to
  fit, without blending classes) and follows the same path rules as masks. Keep N × w at most 16,384 pixels, a
  browser's canvas limit.
- **The field:** `ClassProbabilities(path, classes=N)`, stored as
  `{"type": "class_probabilities", "probPath": path, "classes": N}`. It's its own toggle under **Overlays**.
- **Class names and colours:** `dataset.set_field_classes(field, names, colors=None)`, the same
  `mask_targets` and `idColors` entries masks use. Class 0 is never drawn, as in index masks.
- **The rule:** argmax (the most probable class) unless the field has a default. `threshold_rule` gives
  per-class thresholds in order of precedence: a pixel takes the first class whose probability is at least its
  threshold, and `fallback` when none passes (None draws nothing). A threshold on a group of classes' summed
  probability is a dict entry with several `classes`.
- **The default rule** is a dataset setting, `segmentation_config.class_rules[field]`, set with
  `dataset.set_default_rule` or **Save as default** in the sample view (anyone who may edit the dataset). The
  grid draws it; the sample view opens with it, and changing the rule there redraws at once and saves nothing.
  The sample view can also show one class's probability as a heatmap.

```python
from pathlib import Path

import numpy as np
from PIL import Image
from fridge import ClassProbabilities, threshold_rule

def write_probabilities(probabilities: np.ndarray, path: str) -> None:
    """probabilities: (N, h, w) floats from 0 to 1, a softmax's output."""
    planes = (np.clip(probabilities, 0, 1) * 255).round().astype(np.uint8)
    Image.fromarray(np.hstack(list(planes))).save(path)   # N*w x h, mode L

folder = "s3://my-predictions/weeds/9f8e7d6"   # this model version's probabilities
field = "probabilities_weeds_v2_0_0_9f8e7d6"
dataset.set_values_per_sample_multi({
    s.id: {field: ClassProbabilities(f"{folder}/{Path(s.filepath).stem}.png", classes=3)}
    for s in view.iter_samples()
})
dataset.set_field_classes(field, ["soil", "crop", "weed"], colors={1: "#22c55e", 2: "#ef4444"})
dataset.set_default_rule(field, threshold_rule([(2, 0.3), (1, 0.6)], fallback=None))
# A group threshold, as a dict: crop or weed together above 0.8 is crop.
dataset.set_default_rule(field, {"type": "rules", "fallback": None, "rules": [
    {"classes": [2], "min": 0.3, "class": 2},
    {"classes": [1, 2], "min": 0.8, "class": 1},
]})
```

The argmax of the 8-bit values can differ from a float argmax on a few pixels where two classes are within 1/255
of each other. Like class names and colours, the default rule follows `rename_field` and `clone_field`, and
`clear_field` leaves it.

### Per-object filtering

Filter on label fields — by label, and by multiple per-object fields together:

```python
from fridge import F, match_elements

# Single per-object field (dotted) via Django-style kwargs
view = dataset.filter(**{"detections.label": "car"})
view = dataset.filter(**{"detections.confidence__gt": 0.9})

# Multiple conditions on the SAME object (label AND confidence)
s = dataset.samples
view = s[match_elements("detections", (F("label") == "car") & (F("confidence") > 0.9))]
```

## Evaluation

Compare a predictions label field against a ground-truth field. Per-sample results
are written to metadata (so you can sort/filter — e.g. find the false negatives),
and a summary report is returned.

```python
# Detections: greedy IoU matching → precision/recall, per-class AP, mAP
report = dataset.evaluate_detections("predictions", "ground_truth", iou=0.5)
print(report["mAP"], report["precision"], report["recall"])
# per sample: metadata["eval_tp"], ["eval_fp"], ["eval_fn"]
fn_samples = dataset.filter(eval_fn__gt=0)        # samples with missed objects

# Classifications: accuracy + confusion matrix (rows=GT, cols=pred)
report = dataset.evaluate_classifications("pred", "gt")
print(report["accuracy"], report["confusion_matrix"])
mistakes = dataset.filter(eval="incorrect")

# Segmentations: dataset-wide pixel accuracy + global mean IoU (index masks)
report = dataset.evaluate_segmentations("pred_mask", "gt_mask")
```

### Label analysis & patches

```python
# Likely label errors: confident predictions that disagree with ground truth
dataset.compute_mistakenness("predictions", "ground_truth")   # -> metadata["mistakenness"]
review = dataset.all().order_by("mistakenness", descending=True).limit(100)

# Train/test leakage: near-duplicate samples in different splits
leaks = dataset.compute_leaky_splits("split", field_name="clip")

# Explode detections into a new dataset of cropped per-object patches
patches = dataset.to_patches("predictions", dest_name="car_patches",
                             patches_dir="/data/patches")   # browsable in the grid
```

---

## Import & Export

Import standard CV formats into typed labels, and export any dataset or **view**
(a filtered subset) back out.

```python
ds = Dataset("coco_val")
ds.import_coco("/data/val2017", "/data/annotations/instances_val2017.json",
               label_field="ground_truth")
ds.import_yolo("/data/images", "/data/labels", classes=["car", "person"], label_field="gt")
ds.import_voc("/data/JPEGImages", "/data/Annotations", label_field="gt")
ds.import_classification_dir("/data/imagenet/train", label_field="gt")  # root/<class>/*.jpg

# Export detections (whole dataset, or a filtered view)
ds.export("/out/coco", format="coco", label_field="predictions")
ds.filter(scene="highway").export("/out/highway_yolo", format="yolo", label_field="predictions")
```

COCO/VOC use pixel bboxes; YOLO uses normalized — conversions are automatic.
To copy a dataset between two Freedom Ridge servers use
`python -m fridge.sync_between_instances`; `fridge.backup` dumps and restores the
whole database, not single datasets.

## Field Management & Merge

`dataset.promote_field("score")` indexes a field for fast filtering. The index
builds in a server job (`CREATE INDEX CONCURRENTLY`, so ingest continues); the
method waits for it and returns `{"message": ...}` (`timeout=3600`), or the `Job`
with `wait=False`. Another index operation on the dataset still answers 409.

```python
# Bulk metadata-key ops across every sample (one query each). A mask or label field's class
# names and colours (segmentation_config) move with a rename and are copied by a clone; a clear
# leaves them.
dataset.rename_field("conf", "confidence")
dataset.clone_field("predictions", "predictions_backup")
dataset.clear_field("scratch_field")

# Merge labels/metadata from another source, matched by key
preds = [Sample("/img1.jpg", metadata={"predictions": Detections([...])}), ...]
dataset.merge_samples(preds, key_field="filepath")   # source values win
dataset.merge_samples(preds, key_field="source_id", fields=["predictions"], skip_existing=True)

# merge_samples never ADDS samples. To copy samples between datasets (metadata, tags, location,
# heading, array fields, embeddings, hashes), adding the ones the target lacks:
target.add_samples_from(source.filter(split="eval"))          # a view, or a whole Dataset
target.add_samples_from(source.filter(source_id__in=ids), embedding_fields=["dinov3"], hash_fields=[])
# Matches by filepath; samples already in the target are left untouched. Streams in batches.
# The copies can get new paths (media moved; a sample's own path can't be changed):
target.add_samples_from(source, path_prefixes={"/media/usb/field": "/data/field"})
# -> {"seen", "added", "skipped", "rewritten"}; see "Paths, and when media moves"
# Objects are linked to the copies of their images; "objects_without_image" counts those whose image isn't there.
```

### Field descriptions

Say what a field means, and its unit, so the people filtering on it (and the assistant) know what
`digital_gain` is. It needs edit access to the dataset; the app has the same under Dataset Settings → Fields, and
the filter sidebar shows a field's description on its name.

```python
dataset.set_field_description("digital_gain", "Sensor gain applied before readout; higher in dark scenes.", unit="dB")
dataset.set_field_description("digital_gain", unit="")    # only the arguments given change; "" clears one
# {"field_name": "digital_gain", "description": "Sensor gain ...", "unit": None,
#  "values_private": False, "description_source": "set"}

for field in dataset.get_schema():
    print(field["name"], field["description"], field["unit"], field["description_source"])
```

- A description holds at most 1,000 characters and a unit 40, trimmed; a description may hold line breaks, and
  neither may hold other control characters (422).
- Every field in `get_schema()` carries `description`, `unit`, `description_source` and `values_private`.
  `description_source` is `"set"` when someone wrote the description, `"default"` when it is the server's own,
  and None when there is none. It speaks of the description only.
- **Defaults.** The server describes by name only the fields it makes itself, the ones every dataset has (`id`,
  `filepath`, `created_at`, `last_modified_at`, `tags`, `media_type`), while nobody has set a description: setting
  one replaces the default (`"set"`), clearing it brings the default back (`"default"`). None of them has a unit.
  Every other field has the description and unit someone wrote for it, or none: nobody describes a field by
  guessing from its name, so a field of your own called `brightness` has no description until you write one.
- **Computed fields.** `compute_metadata()` and `compute_metrics()` describe the fields they compute, when they
  compute them. After writing values, a run gives each field it wrote a value of its description and unit, where the
  field has none of its own, with `set_field_description`, as you. The description and the unit are each filled on
  their own, and what someone wrote is never replaced. A field the run wrote no value for is left alone, and a run
  that skipped any sample because it already had its values (`skip_existing=True`) describes nothing: those values
  may be your own, in another scale. Nor does a run describe a field that a sample it didn't write that field for
  already holds: the sample of an image that could not be read, or an `s3://` sample's `file_size_bytes` (written
  only for local files). So a dataset computed in several runs gets its descriptions from the first, if that run
  ran to its end: describing is a run's last step, so a run that stops partway describes nothing, and the run that
  resumes it skips the samples done. Otherwise apply them by hand with the lines below. If the server refuses (you
  have less than edit, or it is older than field descriptions), the values are stored all the same and the SDK warns
  once, naming the fields it could not describe and why. The units they give:

  | Unit | Fields |
  |---|---|
  | `px` | `width`, `height` |
  | `MP` | `megapixels` |
  | `bytes` | `file_size_bytes` |
  | `bits` | `entropy` |
  | `%` | `salt_and_pepper`, `pct_underexposed`, `pct_overexposed` |
  | none | `aspect_ratio`, `brightness`, `blurriness`, `contrast`, `saturation` |

  `fridge.COMPUTED_FIELD_DESCRIPTIONS` holds the descriptions and units, field name to `(description, unit)` (`unit`
  None where there is none). To describe a dataset computed before, apply them to the fields it has. Unlike a run,
  this replaces the description and the unit someone wrote (`""` clears a unit where the field has none here), and
  it fits only values these methods computed:

  ```python
  fields = {field["name"] for field in dataset.get_schema()}
  for name in fields & fridge.COMPUTED_FIELD_DESCRIPTIONS.keys():
      description, unit = fridge.COMPUTED_FIELD_DESCRIPTIONS[name]
      dataset.set_field_description(name, description, unit=unit or "")
  ```

- **Which fields.** A field the dataset's schema lists takes a description: its own fields, the built-in ones and
  label fields such as `detections.label`. Anything else is a 404, a key that exists only in some samples' metadata
  and that nothing registered (so neither the schema nor the field statistics list it) included.
- `rename_field` takes the description, unit and `values_private` to the new name, and `clone_field` copies them.
  `clear_field` removes the description and unit with the field. A field no sample holds any more stays listed
  while it has a description or a unit, as one with a display type does.
- `values_private` marks a field whose values aren't given to the
  [assistant](ASSISTANT.md#keeping-a-fields-values-back) (`PATCH .../description` with `{"values_private": true}`).
  It outlives the field: when a
  private field goes (`clear_field`, a bulk clear, its last sample deleted, a revert to a version without it), the
  flag stays behind, shown nowhere and costing nothing, and the field is private again when it comes back (written
  again, restored by a revert, or a field renamed or cloned onto its name). While it is gone, the name is no field
  of the dataset (404, as for a name it never had; clearing it again does nothing), so the mark can only be taken
  off once the field exists again. A flag whose field never comes back stays with the dataset and goes when the
  dataset is deleted. A rename takes the flag along: the old name keeps
  none.
- **Versions** save a field's description and unit with its type, and a revert restores them (from a version made
  before fields had descriptions, the current ones stay). Those of the built-in and label fields aren't versioned,
  like their types: a revert changes `width`'s description but never `created_at`'s. `values_private` never is, and
  a revert neither sets nor clears it.
- **On a mirror**, the primary's fields take their description and unit from the primary, with the rest of its field
  settings: changing them on the mirror is refused (409), as changing their type is, and a request that carries one
  of them changes nothing, its `values_private` included. The mirror's own `@local.` fields are described on the
  mirror. `values_private` belongs to each instance and isn't synced: a mirror sets it on any field of the dataset,
  the built-in ones included (`filepath`, say). The sync never resets it: a field the primary describes later keeps
  it, and a field the primary removes (cleared, or its last sample deleted) keeps its flag here, so it is private
  again if it comes back. The primary renaming a field reaches the mirror as one field going and another coming, so
  the flag stays with the old name and the new name starts unflagged: mark it again.

## Geospatial filtering

Filter by location using the PostGIS backend:

```python
from fridge import geo_near, geo_within
s = dataset.samples

near = s[geo_near([-122.42, 37.77], max_distance=5000)]   # within 5 km (metres)
region = s[geo_within([[-122.5, 37.7], [-122.35, 37.7], [-122.35, 37.82], [-122.5, 37.82]])]
fiji = s[geo_within([[176, -20], [183, -20], [183, -15], [176, -15]])]  # across the antimeridian
```

A polygon's points are in one frame, as the map draws them: longitudes past 180 or below -180 make a shape across the
antimeridian. A sample is inside when its location, moved east or west by whole turns of 360 degrees, lies inside the
shape, so 176 to 183 holds samples at 177.4 and at -178.2, and the same shape one turn on (536 to 543) holds the same
samples. A polygon whose longitudes all lie from -180 to 180 is read as before: points at 170 and -170 make the shape
through longitude 0. One wider than 10 turns of the globe (3,600 degrees) is refused. A coordinate may be text that
reads as a number. A value that is not a list of points is refused with a 400 that says what the filter takes, a
GeoJSON polygon object included (pass its ring, `polygon["coordinates"][0]`); `null`, fewer than three points, or
three points of which the last is the first again, are no polygon and keep every sample.

The samples outside a polygon are `~geo_within(polygon)`, or the condition `geo_polygon_exclude` (the map's excluded
region): those that have a location, outside it. A sample with no location is in neither the polygon nor its
exclusion, as for every negation ([FILTER_QUERY.md](FILTER_QUERY.md#operators)); ask for it with `location is null`:

```python
from fridge import Condition

outside = s[~geo_within(polygon)]                                    # located elsewhere
outside = s[Condition("location", "geo_polygon_exclude", polygon)]   # the same samples
unlocated = dataset.query("location is null")
```

---

## Similarity Search

Find visually similar samples using embedding vectors:

### Text (Natural-Language) Search

Describe what you want; the prompt is CLIP-text-encoded (server-side when the
server has transformers, otherwise locally via sentence-transformers) and ranked
against the field's image embeddings:

```python
rivers = dataset.all().sort_by_similarity(text="a river through farmland", limit=50)
```

The field must be CLIP-family. Fields embedded by text-less models (DINO etc.)
are refused — register each field's checkpoint once so the guard knows:

```python
dataset.client.register_field_model(dataset.id, "clip", "openai/clip-vit-base-patch32")
# compute_embeddings() registers its own checkpoint automatically
```

### Basic Similarity Search

```python
# Get a reference sample
ref_sample = dataset.filter(scene="highway").first()

# Find similar samples across the dataset
similar = dataset.all().sort_by_similarity(ref_sample, limit=20)

for sample in similar:
    print(f"ID: {sample.id}, distance: {sample.distance:.4f}")
```

The result is a chainable view: you can further `filter`/`order_by`/`limit` it
and call aggregations. A filter is read by the server, in one request for the
results' ids (one per 1,000 results), so it shows what the same filter shows
anywhere ([FILTER_QUERY.md](FILTER_QUERY.md#operators)); the results keep their
order and distances. Filtering a result needs the server, which answers on the
samples' values now, while the kept samples show the values they had at the
search: a sample edited since can be kept on its new value, and a deleted one
drops out. Sorting, `limit`/`skip` and the aggregations work in memory over the
results. `distance` is not a field of the dataset: a filter that names it raises
`NotImplementedError`; compare `sample.distance` in Python
(`[s for s in similar if s.distance < 0.3]`).

```python
similar = (dataset.all()
    .sort_by_similarity(ref_sample, limit=200)
    .filter(dataset.samples.weather == "rainy")
    .limit(20))
rainy_counts = similar.count_values("scene")
```

### Scoped Similarity Search

Search for similar samples within a filtered view:

```python
# Find highway-like images within city street scenes
ref_sample = dataset.filter(scene="highway").first()
city_view = dataset.filter(scene="city street")

# Find city street images most similar to highway
similar_in_city = city_view.sort_by_similarity(ref_sample, limit=20)

for sample in similar_in_city:
    print(f"{sample.id}: {sample.distance:.4f} - {sample.scene}")
```

### Using Sample ID or Vector

```python
# By sample ID
similar = dataset.all().sort_by_similarity(sample_id=12345, limit=20)

# By raw vector from your own model (same dimension as the field)
similar = dataset.all().sort_by_similarity(vector=my_vector, limit=20)

# By text (see Text Search above)
similar = dataset.all().sort_by_similarity(text="a sunny highway", limit=20)
```

Without `limit`, a similarity search returns the view's `limit()` if set,
otherwise 50 results.

### Different Embedding Fields

```python
# Use a specific embedding field
similar = dataset.all().sort_by_similarity(
    ref_sample, 
    field_name="clip_large",  # Use ViT-L/14 embeddings instead of default
    limit=20
)
```

---

## Concepts (Learned Scores)

A concept is a direction in an embedding field's space that scores every sample
0–1 by how much it matches. Teach it with example clicks, a learned boundary, or
a text prompt — then exclude / show-only / rank by it in the UI (Concepts panel)
or filter by it in the SDK.

```python
# From examples: average the selected samples into a prototype ('seed')
water = [s.id for s in ds.samples[ds.samples.label == "SeaLake"].limit(5)]
concept = ds.create_concept("open-water", seed_ids=water)

# Sharper: fit a boundary against hard negatives ('probe')
forest = [s.id for s in ds.samples[ds.samples.label == "Forest"].limit(3)]
concept = ds.create_concept("open-water", seed_ids=water, neg_ids=forest, kind="probe")

# Or describe it — no clicks needed ('text', CLIP-encoded)
concept = ds.create_concept("river-like", prompt="a river crossing the landscape")

ds.concept_preview(concept["id"], op=">", threshold=0.7)  # -> {"matched": N}
ds.concepts()                        # list saved concepts
ds.rescore_concept(concept["id"])    # full rescore (e.g. after new data)
ds.refine_concept(...)               # ± corrections from the boundary
ds.delete_concept(concept["id"])
```

New samples are scored automatically by the hourly worker when a concept has
auto-rescore enabled (the default — toggle per concept in the Concepts panel).

Creating, rebuilding (new seeds or weight), refining and rescoring a concept score
every sample, which takes minutes on millions of samples. Each runs as a server
job: the HTTP request answers within five seconds, and these methods wait for the
job and return the same result as before (the concept dict, or
`{"concept_id", "scored"}` for `rescore_concept`). `timeout=` bounds the wait
(default 1800 s) and never cancels the job; `wait=False` returns a `Job` at once
(`job.wait()`, `job.status()`, `job.cancel()`). A threshold-only
`rebuild_concept(concept_id, threshold=...)` stays synchronous.

```python
job = ds.rescore_concept(concept["id"], wait=False)   # -> Job
job.wait(timeout=3600)                                # -> {"concept_id": ..., "scored": N}
```

While a definition change is being scored, the concept is not ready: filters
using it answer 409 instead of mixing scores of two definitions, and
`ds.concepts()` reports `scores_ready=False` with its `score_job`. A cancelled or
failed scoring job keeps its checkpoint; resume it with
`client.resume_bulk_job(job_id)` (the generic `POST /api/jobs/{id}/resume`) or the
Resume button on the concept card. One explicit operation owns a concept at a time:
a second one while it runs answers 409.

## Derived-Field Coverage

Freedom Ridge's uploader-owns policy means embeddings/hashes/locations exist only if
something computed them. `coverage()` reports per-field present/missing counts;
`missing()` pages the samples still lacking an artifact (a resumable backfill
contract); `compute_all()` runs the whole first-run chain with skip-if-complete.

```python
ds.coverage()
# {"total_samples": 27000,
#  "embeddings": [{"field": "clip", "present": 27000, "missing": 0}],
#  "hashes": [...], "location": {"present": 27000, "missing": 0}}

while True:
    page = ds.missing("embedding", field="clip", limit=1000)  # {"items": [...], "total": N}
    if not page["items"]:
        break
    backfill(page["items"])  # compute + upload; filled rows drop out of the next page

ds.compute_all()  # metadata -> embeddings -> UMAP -> hashes -> metrics, skipping complete steps

# Individually:
ds.compute_metadata()  # width / height / aspect_ratio / megapixels / file_size_bytes (base deps)
ds.compute_metrics()   # brightness / blurriness / contrast / entropy / salt_and_pepper /
                       # saturation / pct_underexposed / pct_overexposed
```

Both also describe the fields they write, where nobody has, in a run that skipped no sample
([field descriptions](#field-descriptions)).

### Image metrics: here or on the server

`compute_metrics(image_loader=None, batch_size=100, skip_existing=True, on_server=False, wait=True)` writes the eight
numbers of `fridge.compute_image_metrics` (brightness, blurriness, contrast, entropy, salt_and_pepper, saturation,
pct_underexposed, pct_overexposed) to each sample's metadata. One rule holds both ways:

- **It fills in what is missing.** A sample none of whose eight keys is missing (absent or null) is skipped without
  its image being read, and for the others only the keys a sample lacks are written: a `brightness` someone typed
  stays, and the other seven are computed. `skip_existing=False` is "compute again for all": every sample gets all
  eight, whatever it holds, numbers someone typed included (nothing records where a stored number came from).
- **The eight fields are number fields.** Before anything is read, one of the eight that exists with another type
  (a text field, a list column) refuses the run: `fridge.FieldTypeError` (the server's 422 `value_does_not_fit`,
  naming each such field and its type), and nothing is written. Change the field's type to number, or rename or
  clear that field: the eight names are fixed.

**Here** (`on_server=False`, the default), the SDK reads each image with `image_loader` (by default: `s3://` with the
machine's own AWS credentials, anything else as a local path, a relative one under `FRIDGE_DATA_ROOT`), computes,
and writes the numbers in batches of `batch_size`.

**On the server** (`on_server=True`), the dataset's job runner computes, as a job with progress and Cancel in the
dataset's Jobs (Dataset Settings > Image metrics starts the same run). It reads each file as the app shows it, with
the dataset's storage configuration, so nothing is downloaded to the caller and no AWS credentials are needed there.
It computes the images and objects of the dataset (each object from its own file) and samples of unknown kind that
turn out to be images; videos and audio files are never read. `skip_existing=False` is the run's "compute again for
all"; `batch_size` has no meaning there, and an `image_loader` is a `ValueError`.

```python
result = ds.compute_metrics(on_server=True)               # waits for the run's end
job = ds.compute_metrics(on_server=True, wait=False)      # the Job: job.status(), job.wait(), job.cancel()
ds.client.image_metrics(ds.id)                            # {"samples", "with_numbers", "without_numbers",
                                                          #  "video_or_audio", "run": {"job_id", "recompute"} | None}
```

With `wait`, it returns the run's result: `computed`, `had_numbers`, `holds_something_else` (a key held a text or
other value that is no number: that key is left as it is, and the sample counted on every run until someone clears
it), `not_an_image`, `too_large` (more pixels than the most memory the server's job runner can have, or an image
whose computing, done alone, ran out of the server's memory, or used up the time an image has), `short_of_memory` (it
needed more memory than was free while the server was busy, and its wait for memory, at most two minutes an image, ran
out: a later run may take it when the server is less busy or the job runner has more memory), `short_of_time` (it
reached its time limit without its computing using the time: the machine was busy, or the file came slowly; run it
again when the machine is less busy, or give the job runner a processor of its own; missing, so 0, in the result of a
run that ended before it was counted; how the two are told apart is in
[DATASET_MANAGEMENT.md](DATASET_MANAGEMENT.md#image-metrics)), `could_not_be_read` (an object of counts by cause:
`missing`, `refused`, `remote_path` (an `http(s)://` path, which the server never fetches), `not_allowed` (a path the
media route refuses: outside the data root, or a bucket no storage configuration of the dataset covers),
`size_guard` (larger than the image reader takes), `undecodable`), `gone` (deleted while the run went on, net of
samples a version restore brought back), `video_or_audio`, `named` (the twenty lowest ids of each kind left alone,
with their `filepath` and `keys`; `pixels` or `bytes` (`null` where storage never gave an object's length), with a
`reason` (`memory` or `time`) for `too_large` and without for `short_of_time`; `needed` and `free` with `pixels` or
`bytes`, for `short_of_memory`; or `cause`) and `ranges`
(`"ready"`, or `"next_pass"` when the filters show the new ranges only after the next statistics pass). The samples it could not compute are the
ones that lack `brightness` afterwards.

One run a dataset at a time: asked for while one is unfinished, by anyone, with the same `skip_existing` it joins
that run (a run you didn't start returns None: its result is for its starter and administrators; you can follow and
cancel it), and with the other it is refused (409 `image_metrics_running`). It is also refused on a mirror (compute
on the primary: the numbers arrive with the next sync) and while a field job renames, clears or clones onto one of
the eight fields (409 `field_job_unfinished`). A cancelled run keeps what it wrote; started again, it goes on where it
stopped. Each field a run makes gets the same description and unit as the SDK gives it.

### Lassos drawn on an earlier map layout

A view or filter made in the app can hold a lasso: a polygon on one embeddings map (`embedding_polygon`), which
records the layout of the map it was drawn on (`layout_id`). Once the map is laid out again (a re-fit, a reduce, an
upload of coordinates that moves its points), the same polygon may select other samples. The SDK passes such filters
through unchanged, and:

- a query (`count()`, iterating a view, `query_samples`) and a bulk tag or metadata edit go ahead, and issue a
  `fridge.StaleLassoWarning` naming the map, once per call (the server's answer carries `stale_lassos`);
- a bulk delete of samples or of a field's vectors is refused: the server answers 409 (code `stale_lasso`) with a
  message naming the map, raised as the usual `requests.HTTPError`. It is checked again as the job runs: if the map
  is laid out again after the delete was submitted, the job fails (`JobFailed`) and deletes nothing more.

Redraw the lasso in the app (and save the view again), or remove it. To make the warning an error:
`warnings.simplefilter("error", fridge.StaleLassoWarning)`.

A region of a map's 3D layout, cut out by lassos drawn on the embeddings panel's 3D view (`embedding_region_3d`), is
the same with the map's other layout: it records `layout3_id`, the 3D layout it was drawn on, and is stale once
that layout was made again (`compute_visualization(field, dims=3)`, or an upload that moves 3D places). The two
layouts are made apart, so a new 2D layout leaves a 3D region as it was drawn, and a new 3D layout a lasso. Its
value is a list of cuts, each `{"matrix": [16 numbers], "polygon": [[x, y], ...]}`: a lasso's outline on a screen
from -1 to 1, with the matrix that takes a point's stored `x3, y3, z3` to that view's clip space. A sample is in the
region when every cut's view draws its point inside that cut's outline: inside is what the outline goes around,
however often, and an outline needs three different points (fewer is refused, 400). The app writes these; a server
older than 3D layouts answers 400 for the operator.

On a map that has no 3D layout a region selects no samples, whatever it records: no point there has a 3D place. That
is a map on a mirror (a mirror does not carry its primary's 3D layout) and a map whose field was deleted. The
server's answer then names the map under `maps_without_3d_layout` and the SDK issues a `fridge.StaleLassoWarning`
that says so; a bulk delete by such a filter is refused with the same 409. Remove the region from the view, or draw
it again in the app once the map has a 3D layout.

### Deleting samples by a view

```python
ds.filter(batch="b7").delete_samples()      # or ds.delete_samples(view); ds.delete_samples([1, 2, 3]) for ids
ds.delete_samples(ds.all())                 # every sample of the dataset
```

A view with no filter sends the filter `{}`, the only one that means every sample. Any other filter must be complete:
the server refuses (400, raised as the usual `requests.HTTPError`) a delete by a filter with a condition that has no
value, and its message names the condition. Two that a script meets when a variable came out empty:

```python
view.match(F("score") < threshold).delete_samples()     # threshold is None or ''
view.exclude(F("id").is_in(keep)).delete_samples()      # keep is []
```

- No value is `None`, also inside a list (use `exists()` or `~F("label").exists()` to ask whether a sample has a value),
  the empty text for `<`, `<=`, `>`, `>=` and `contains`, a threshold that is not a finite number (`NaN`, infinity), an
  empty group of conditions, an empty filter inside a condition on an image's objects or an object's image, a place or a
  lasso with no outline, and `geo_near` without its distance (a query by such a filter reads it as 1,000 km).
- `F("label") == ""` is a comparison like any other, and so is `""` inside a list.
- `is_in([])` by itself selects nothing: the delete goes ahead and deletes 0 samples. Turned around (`not_in([])`,
  `exclude(F("id").is_in([]))`) it leaves nothing out, so it is refused.
- A filter that is complete is never refused for what it selects, also when that is every sample.

A bulk delete, tag or metadata edit by a filter judges each sample when it comes to it, by the values the sample has
then; a filter that looks at other samples (an image's objects, an object's image, collapsed duplicates, objects with no
image) is decided once, when the job begins and before it changes anything
([Bulk view mutations](architecture/JOBS.md#bulk-view-mutations)).

A selection the filter names (`in_selection`, made in the app) is looked up when the delete is asked for, wherever it
stands in the filter: one that has expired is refused with 410, and one that is live is kept until the job is done with
it. The same holds for a bulk tag or metadata edit and for deleting a field's vectors.

### Deleting a field's vectors

`delete_embeddings(field, sample_ids, *, wait=True, timeout=1800)` removes one embedding field's
vectors and nothing else (needs edit). Use it to recompute a model's vectors for chosen samples: delete
them, list the cleared samples with `missing()`, upload new vectors.

```python
ds.delete_embeddings("dino", bad_ids)          # {"deleted": 1850000}; bad_ids is a list of sample ids
ds.filter(batch="b7").delete_embeddings("dino")  # a view, or ds.delete_embeddings("dino", view)
ds.delete_embedding_field("dino")              # every sample of the dataset (the whole field)

while True:                                    # fill-in: page the cleared samples by id
    page = ds.missing("embedding", field="dino", limit=1000, after_id=last_id)
    ...
    ds.client.upload_embeddings(ds.id, ...)    # same dimension; queued for map projection like new vectors
```

- It runs as a resumable runner job in chunks of 1,000 samples, with progress; cancelling keeps the
  chunks already deleted, and `client.resume_bulk_job(job_id)` runs the rest. It shares the dataset's
  bulk-job slot, so it waits for or is refused (409, retried by the SDK) behind another bulk job.
- A list of ids is sent 50,000 per request, each request a job that is waited for before the next;
  the result sums them (`{"deleted": n}`). `wait=False` returns the Job and is refused when the ids need
  more than one request. An empty list deletes nothing. `deleted` counts vectors, so ids that had none
  (or belong to another dataset) add nothing and deleting twice returns `{"deleted": 0}`.
- Sample metadata is never touched, including fields such as `uniqueness_<model>`; recompute those
  with `compute_uniqueness` after refilling.
- Deleting a vector removes its map position (`embedding_coordinates`), its queued projection and its
  scatter rank row, and the field's map point count follows. Vectors uploaded later are queued for projection
  like new ones and no stale position remains. The field's map state and model are kept, so with a scheduled
  re-fit the new vectors are placed with the field's current map model.
- The field's ANN index (`hnsw_emb_d<dataset>_<field>`, hashed when the name is long) is maintained by the delete and the later uploads: similarity
  search and `compute_uniqueness` see only the current vectors, with no rebuild.
- Concept scores of the field are rescored by the background upkeep (the delete queues it): a sample
  without a vector loses its score there, not in the delete.
- `field` is the stored field name, as in `upload_embeddings`. A patch field's tiles are separate names
  (`<field>_patch_<scale>_r<row>c<col>`); a name that has no vectors in the dataset deletes nothing
  (`{"deleted": 0}`).

- Don't upload new vectors for the targeted samples until the delete job has succeeded or been
  discarded. A unit that hasn't run yet deletes whatever vector its samples have when it runs, a new one
  included; that applies to a stopped job resumed later too.
- Deleted vectors and index entries free their disk only after PostgreSQL vacuums the table and the
  index, so refilling a field needs room for it about twice over for a while.

**Whole field.** Only `delete_embedding_field(field, *, wait=True, timeout=1800)` deletes every sample's
vectors. Everything else that would select every sample is refused: `sample_ids=None` raises `TypeError`,
a view without a filter raises `ValueError` (so does a view of another dataset), and the server answers
400 to a filter whose conditions have no value (`score__lt=None`), which would otherwise match every
sample. A list of ids together with a filter is refused too.

Deleting every vector of a field removes the vectors only, exactly like a partial
delete: the dataset's map state, map point count, the field's model record (`embeddings/field-model`,
shared by every dataset using the field name), any scheduled re-fit and the ANN index all stay. The map gets a new
layout id, so a lasso drawn on it before warns once it is filled again. If the
field is refilled by a different model under the same name, re-fit the map or use a new field name.

**Dimension.** A field's dimension is fixed per field name within a dataset, and the dataset's ANN index
of the field is built for one dimension. While the dataset still holds vectors of the field the dimension
is known from them. Once none remain, a new dimension is refused with 422 if the field's ANN index exists,
because the index would reject the vectors on insert; the message names the index. Remove the index
(Indexes panel, admin) first, or use a new field name. With no index, any dimension is accepted again.

To compute the same metrics for one PIL image yourself (for example before upload), use
`fridge.compute_image_metrics(img)`. It returns the dict of eight floats that `compute_metrics()`
stores per sample, and needs numpy and Pillow only, both in the base install. Its numbers are, bit for bit, those of
its earlier OpenCV version (no OpenCV is needed any more), and the server's run computes with it too.

## List Fields in a Column of Their Own

Freedom Ridge supports creating any number of list fields beyond the built-in `tags`. Each is stored as a native PostgreSQL `TEXT[]` column of the samples table with a GIN index: the same performance as tags. (They are also called array fields: `create_array_field`, `array_fields`.)

### Creating a list field

```python
# Create a new filterable list field
dataset.create_array_field("inferred_tags")
dataset.create_array_field("categories")

# List all list fields
fields = dataset.list_array_fields()
# ['tags', 'inferred_tags', 'categories']
```

The column is shared by every dataset that adds a field of that name. When another dataset made it first, the
dataset's samples from before hold an empty list there from an older version (which stored `[]` for a sample written
without the field); those empty lists become never set before the field is the dataset's, so every sample it had is
never set. A dataset of at most 1,000 samples is done within the call. A larger one is done by a job of the server
(`list_field_registration`, shown under Background jobs): `create_array_field` waits for it (up to `timeout`, an hour
by default). Until the job ends the field isn't the dataset's: `list_array_fields` doesn't list it, and a write that
names it (adding or updating a sample with it, a bulk edit of it) is refused with a 409 that names the job, with
`Retry-After` and `X-Job-End-Seconds` (when the job is expected to end); the SDK keeps retrying that long. Samples can be
added meanwhile without the field, and a version can't be restored meanwhile. Measured on a table of 2.1 million rows,
a million samples took about 4 minutes; a dataset whose samples were all written by this version takes seconds.

A dataset that had the field under an older version, lost it (a version restored that knew the name as a metadata
field, or a mirror whose primary stopped listing it) and adds it again gets the same: its empty lists from before
become never set, and its lists with elements come back.

### Never set, empty, and a list

A list field holds one of three things for a sample: **never set** (no value: the sample was never given a list), an
**empty list** (`[]`: a value, looked at and nothing found), or a list with elements.

```python
sample = Sample(filepath="/path/to/a.jpg", array_fields={"inferred_tags": ["OBJECT:CAR"]})  # a list
sample = Sample(filepath="/path/to/b.jpg", array_fields={"inferred_tags": []})              # the empty list
sample = Sample(filepath="/path/to/c.jpg")                                                 # never set
sample = Sample(filepath="/path/to/d.jpg", array_fields={"inferred_tags": None})           # never set too
dataset.add_samples([...])

# Or via attribute assignment (after the field is created), then save()
sample.inferred_tags = ["OBJECT:CAR", "OBJECT:SIGN"]
sample.inferred_tags = None   # unset: never set again
sample.save()
```

Reading a sample's field gives the list, `[]`, or `None` when it was never set. A script that treats the two alike
writes `sample.inferred_tags or []`. (`sample["inferred_tags"]` reads metadata keys only, not list fields.) `save()`
writes back the list fields it holds, but never a `None` it read: a field never set stays as the server has it, so a
list written meanwhile isn't erased.

On the API, `array_fields` on a sample (adding, `PATCH`) takes a list, or `null` for never set (on an update, `null`
unsets the field). A field left out is never set on a new sample and left as it is on an update. Added again with
`on_duplicate="update"`, a sample keeps each list field it doesn't name, whatever the other samples of the request
name; one it names takes the list sent, and `null` unsets it (never set afterwards), as on an update. The SDK's
`add_samples` leaves a field that is `None` out (an older server refuses `null` there), so a sample added again
through it keeps its list: to unset one, set it to `None` on the loaded sample and `save()`. The samples query gives
each list field of the dataset back under its name: the list, `[]`, or `null` when never set; so do a version's rows
(as the version had the field: [versions](#list-fields-in-a-version)), a mirror's sync and the assistant's samples.
The app's sample view leaves a field never set out, and its CSV export writes it as an empty cell and an empty list as
`[]`.

#### List fields in a version

A version holds a dataset's list fields as the dataset had them when it was made: a field the dataset had then holds
the version's list (or never set), also when the dataset has dropped the field since; a field the dataset added since
is never set in the version; a list column the dataset neither had then nor has now is no field of the version. The
version's rows read this way wherever a version is read: browsed, queried (`dataset.version()`), filtered and
counted, compared with the live samples (`diff()`, the status of which version the dataset is at, the lists of
changed samples), compared with another version (each by what it had), and restored (`revert()`). So after a revert
the diff against the version reverted to is empty, and after a dataset adds a field another dataset made first (its
empty lists from before becoming never set) no version from before reports its samples modified, and their rows give
the field as `null` where they gave `[]`. A version made before versions recorded the dataset's fields counts a field
as the dataset's when the dataset added it before the version.

Against an older server (one where a sample written without a list field held `[]`), the SDK leaves a field that is
`None` out when it adds a sample, and that server stores `[]`; an update that sends `None` gets its 422. An older SDK
reads `null` as `[]`, and its `save()` writes back every list field it read: a script on an older SDK that loads and
saves samples turns never set into `[]`. Upgrade the SDK with the server.

### Bulk Updating List Fields

The bulk-tag call works for any list field:

```python
# Add values to inferred_tags for specific samples
dataset.client.bulk_tag_samples(
    dataset.id,
    sample_ids=[1, 2, 3],
    add_tags=["NEW_TAG"],
    field_name="inferred_tags",  # defaults to "tags" if omitted
)
```

Adding a value to a sample never set makes a list of it; taking the last value out leaves `[]`, a value.

### Filtering

List fields appear in the UI filter sidebar automatically with multi-select checkboxes, and a "(no value)" tick for
the samples never set. In the SDK:

```python
# Filter by list field values
view = dataset.filter(inferred_tags__contains="OBJECT:CAR")
view = dataset.filter(inferred_tags__is_null=True)    # never set
view = dataset.filter(inferred_tags__is_empty=True)   # []
```

A list field is read as a list in a field ([FILTER_QUERY.md](FILTER_QUERY.md#operators)): a `NOT` (`not in`, `!=`)
shows a sample whose list is there, empty or not, and not one never set.

---

## Image Hashes

Perceptual hashes enable exact-duplicate detection (samples that share an identical hash). Hashes are stored in a separate optimized table.

### Adding Hashes at Creation

```python
sample = Sample(
    filepath="/path/to/image.jpg",
    hashes={
        "dhash_8": "a1b2c3d4e5f6a7b8",
        "phash_8": "1234567890abcdef",
    }
)
dataset.add_samples([sample])  # hashes uploaded automatically
```

### Setting Hashes on Existing Samples

```python
# Set the same hashes on multiple samples
dataset.set_hashes([id1, id2, id3], {"dhash_8": "abc123"})

# Or from a view
view = dataset.filter(tags__contains="needs_hashing")
dataset.set_hashes(view.ids(), {"dhash_8": "abc123", "phash_8": "def456"})
```

### Auto-Computing Hashes from Images

Computes missing perceptual hashes (dhash_8 + phash_8 by default) for image rows. Object rows are skipped,
images that already have every requested hash are never opened, and partly hashed images compute only the
missing ones; `overwrite=True` recomputes. Returns counts of computed, skipped, object-skipped and failed
images. Requires `imagehash` and either S3 credentials or local file access. The demo importers attach the
same hashes during import (`--no-hashes` turns that off), so this is for datasets imported without them.

```python
# Default: dhash_8 + phash_8
dataset.compute_hashes()

# Other standard hashes: dhash_N, phash_N, ahash_N, whash_N (custom hash functions are not accepted)
dataset.compute_hashes(algorithms=["dhash_8", "phash_16"])

# Custom image loader
from PIL import Image
dataset.compute_hashes(image_loader=lambda fp: Image.open(fp))
```

---

## Dataset Versioning

Create snapshots explicitly on the datasets that need them. Ordinary datasets incur no
per-edit history writes. Full snapshots preserve sample membership, annotation metadata,
tags, filepaths, media types, geography, dynamic arrays, and sample timestamps. They also
capture dataset media settings, segmentation class mappings, registered field types
and display settings, and the dataset's public saved views. Image hashes are compared but
their values and embeddings are not restored.

Snapshots made by older versions remain readable, but fields they never recorded
are unknown; current values are never substituted into historical reads.

Snapshots reference external media and masks. Keep those objects immutable and retained;
replacing the bytes at an existing path changes what any version can display.

### Create a Version

```python
dataset.create_version("v1.0", description="Initial annotated dataset")
```

Creation captures one consistent database state, from when it starts: samples and fields
changed while it copies are left out. If the dataset's settings (such as its name or media
fields) change during the copy, the server takes the snapshot again, up to twice. If every
attempt conflicts, it returns HTTP 409 with `Retry-After` and saves no partial version; retry
after the writer finishes.

A version records when it was made and who made it (`created_at`, `created_by`): now, and the
user creating it. For history brought in from another system, pass the date and the author it
had there:

```python
from datetime import datetime, timezone

dataset.create_version(
    "v0.9",
    created_at=datetime(2024, 9, 7, 16, 21, tzinfo=timezone.utc),
    created_by="ada",
)
```

The version is listed, and is the latest or not, by that date. It needs a timezone and can't be
in the future. `created_by` is a name, stored as given. A version given a date and no
`created_by` has no recorded maker: whoever made it then is unknown, and it isn't whoever brings
it in. A stated date or author is a claim about another system, so the version also records who
made the request, as `imported_by`; the app shows "by ada, imported by richard". The snapshot is
still of the dataset as it is now: bring the dataset to the state the version had before creating
it.

### List Versions

```python
versions = dataset.list_versions()
for v in versions:
    print(f"{v['name']} - {v['sample_count']} samples - {v['created_at']} - {v['created_by']}")
```

`created_by` is `None` when it isn't known who made the version: one made before versions
recorded it, or history brought in without an author. The app shows such a version as made by
unknown. `imported_by` is the user who brought a version in with a stated date or author, and
`None` for every other version.

### Compare a Version Against Current State

`diff()` compares one version against the **current** dataset state:

```python
d = dataset.diff(version_name="v1.0")   # or diff(version_id=...)
print(f"Added: {d['added']}, Removed: {d['removed']}, Modified: {d['modified']}")
```

To diff two versions against each other, use the client:

```python
d = dataset.client.get_version_diff(dataset.id, version_a_id, version_b_id)
```

### Inspect a Version's Samples (checkout)

`checkout()` is a generator that yields each sample **as it was** at a given
version. It does not modify the dataset. Samples returned by checkout are read-only:
`sample.save()` raises `ValueError`. Load the live sample explicitly to edit it.
Iteration uses a sample-ID cursor and includes samples deleted from the live dataset.
Hash-only versions cannot be checked out or browsed.

```python
for sample in dataset.checkout(version_name="v1.0"):
    print(sample.filepath, sample.metadata.get("reviewed"))
```

### Query a Version (`dataset.version()`)

`dataset.version(name)` (no argument: the newest version) returns a **read-only**
`VersionView` that is queried like a `DatasetView`, but always against the version's
stored data. Every query runs in the database, so a multi-million-sample version is
never pulled to the client.

```python
from fridge import F

v = dataset.version("v1.8")
v.count()                       # samples in the version
v.distinct("source_id")         # distinct metadata values
v.count_values("split")         # {"train": ..., "val": ...}
split = v.filter(F("split").is_in(["train", "val"]))   # same filter DSL; chainable
for sample in split.select_fields(["source_id", "category"]):
    print(sample.id, sample.metadata)  # only those fields are read
```

Supported: `filter`/`match`/`exclude`, `select_fields`, `limit`, `iter_samples`, `first`,
`count`, `distinct`, `count_values`, `aggregate` (same specs as `DatasetView.aggregate`).
Samples come back in id order. Writes (`tag_samples`, `set_values`, ...) raise
`VersionReadOnlyError`; sorting, `skip`, histograms and similarity are not supported on a version
(`NotImplementedError`). Filters that read live data a version does not store (embedding or hash
presence, concept scores, duplicate collapsing, parent/object links) are rejected with a 400.

In Dataset Settings → Versions, choose **Browse snapshot** to inspect saved samples,
search their paths/tags/metadata, and view their annotations. Images, masks, heatmaps,
and display settings come from the selected version. Diff links open the saved state
for removed/modified samples, including samples that no longer exist in the live dataset.

The snapshot page's address is a link to what it shows: `search=` (the search), `view=` (a saved
view the version recorded, by name), `page=` and `sample=` (the open sample, one of that page's).
A bookmark or a reload opens the same samples, and since a version doesn't change, so does the
link for as long as the version exists. Back and Forward step through searches, views, pages and
opening a sample; Previous and Next in a sample's view stay on one history entry. With
[`FRIDGE_LIVE_ADDRESS=off`](DATASET_MANAGEMENT.md#switching-the-live-address-off) the address stays
the page's path, and Back, Forward and a reload still restore each step.

To inspect the saved dataset schema and display configuration through the SDK:

```python
info = dataset.client.get_version(dataset.id, version_id)
settings = info["dataset_snapshot"]
```

Diff responses include `dataset_changed` separately from sample counts; `None` means
an older or hash-only version did not record dataset settings.

### A Version's Saved Views

A full version records the dataset's **public** saved views when it is made: each one's name,
description and filters. A private view is its owner's and isn't recorded.

```python
v = dataset.version("v1.8")
[view["name"] for view in v.list_views()]     # the views v1.8 recorded
subset = v.load_view("evaluation subset")     # that view, on v1.8's stored samples
subset.count()
```

`load_view` returns a `VersionView`, so it chains with `filter`, `select_fields` and the rest.
It is the view as the version recorded it, applied to the samples as the version stored them:
what the view showed then, whatever has changed since. A view whose filters read live data a
version does not store is rejected like any such filter (above). A version made before versions
recorded views has none to list, and `list_views` raises `ValueError` rather than report an
empty list.

In the app, **Browse snapshot** lists the version's views under **Saved view**; choosing one
shows the samples it held at that version, and the search then works within it.

Diff responses include `view_changes`: the names of the public saved views `added`, `removed`
and with `filters_changed` between the two sides. A view is the same view while it keeps its
name. `None` means one side recorded no views.

### Revert to a Version

`revert()` restores saved sample fields and the public saved views the version recorded,
atomically saving an undo snapshot first. By default it preserves current sample membership
and leaves the dataset's settings as they are. It never restores embeddings or image-hash
values. Use checkout or the snapshot browser for the exact historical dataset view.

Reverting needs edit in the dataset (HTTP 403 `This needs edit access to the dataset`
otherwise): it can delete the samples added since a version, rewrite or remove public saved
views whoever made them, and restore the dataset's settings, each of which needs edit on its
own. Deleting a version needs manage: it can't be brought back. Everyone with access to the
dataset, guests included, can list, browse and compare its versions, and making one needs edit.

A recorded view comes back under its name with its filters: a public view of that name is
given them, and one deleted since is made again, with the link it had when that is still free.
Public views added since the version stay, unless `exact_membership=True`. Private views are
never touched; one that now has a recorded view's name stops the revert with HTTP 409, and
nothing is changed. A version that recorded no views leaves the views as they are. The result
counts `views_restored` and `views_removed`.

```python
result = dataset.revert(version_name="v1.0")   # or revert(version_id=...)

result = dataset.revert(version_name="v1.0", restore_deleted=True)

result = dataset.revert(version_name="v1.0", exact_membership=True)

result = dataset.revert(version_name="v1.0", exact_membership=True, restore_settings=True)
```

`restore_settings=True` also puts the dataset's settings back as the version recorded them:
its description, its media fields and which one the grid and a sample's view show, the
segmentation classes and colours, and the view it opens on (its default view, found again by
name; none if the version had none). Not its name. A version that recorded no settings refuses
it (HTTP 400) before anything is changed.

Without it, the default view stays as it is, unless the revert removes that view
(`exact_membership=True`, and the view was added since the version): the dataset then opens on
no view.

A revert first waits for the writes to the dataset that are under way: uploads, edits, tags. What they wrote is a part
of the dataset it finds, so it is in the undo snapshot, and `exact_membership=True` removes samples uploaded so with
the other later additions. An upload begun after the revert waits until the revert has ended, and its samples are then new ones. Two
things refuse a revert (HTTP 409) instead of keeping it waiting: a bulk job that hasn't finished, at once, and a map
re-fit that is storing its new map, after two seconds and with the time it needs.

In the app, **Dataset Settings → Versions → Revert to this snapshot** is the exact revert:
the dataset is that version again. Before it runs, it asks with the numbers counted at that
moment: how many samples and public saved views it deletes and restores, and whether one of the
deleted views is the one the dataset opens on. Two checkboxes above the list change what it
does: one keeps what was added since (the button then reads **Restore sample data**), the
other also restores the settings. For anyone without edit in the dataset the button is disabled and says why.

`exact_membership=True` also restores deleted samples and removes later additions, samples
and public saved views alike; it is an explicit destructive operation. An image added since the version goes with its
object samples, which were added since too: the result's `samples_removed` counts them all. It supports empty
snapshots. The returned `auto_snapshot_id` can be restored with
`exact_membership=True` to undo membership changes; deleted embeddings/hashes still
require backfilling.

A revert writes the samples that differ from the version and leaves the others as they are, and only what it changes
gets a new modified date. After a small change in a large dataset most of its time is the automatic snapshot, which is
of the whole dataset. `samples_reverted` counts all of the version's samples that were still there, changed or not.

Restores run in a serializable transaction and return HTTP 409 on a concurrent-write or filepath conflict, with all
changes rolled back. A concurrent write is one to something the revert writes itself: a sample that differs from the
version, a setting, or a saved view, one made meanwhile under a name the version brings back included. The server tries
again by itself, twice, before it answers so; retry after the other writer finishes. The server's own writes to samples
wait for a revert, so only a script or `psql` can write one beside it. A change of that kind to a sample the revert
leaves as it is doesn't stop it: it ends as if it had been made right after the revert, and the undo snapshot doesn't
have it.

A revert ends with the dataset's stored values fitting their types, as the upgrade leaves a database
([Upgrading](UPGRADING.md#stored-values-made-to-fit-their-types-migration-0046)): a version saved before a value had
to fit brings back its own values, and samples added since may hold another type than a restored field's. What
converts is converted, a field whose values another type takes as they are takes that type, and a field no one type
takes is left. The result says so: `repaired`, a list of `{"field", "type_before", "type_after", "converted"}`, and
`left`, a list of `{"field", "type", "kinds"}`. A revert that would change an indexed field's type, or bring back a
value its index can't hold, is refused (HTTP 409, `restore_needs_index_removed`, with `field` and `count`) before
anything changes: remove the field's index first.

### Check Current Status

```python
# See if the current state has uncommitted changes vs the latest version
status = dataset.version_status()
if status.get("has_changes"):
    print("Uncommitted changes detected")
    print(status["view_changes"])   # {"added": [...], "removed": [...], "filters_changed": [...]}
```

A public saved view added, removed or given other filters since a version is a change, like a
changed sample. `view_changes` names those views against the latest version; it is `None` when
that version recorded no views.

---

## Embeddings Visualization

Compute UMAP reductions for the embeddings panel in the UI.

### Compute Visualization

```python
# Reduce embeddings to 2D coordinates for the scatter plot
dataset.compute_visualization(field_name="clip")

# The default fit_sample_size="auto" fits UMAP on as many samples as 75% of this
# machine's free RAM allows (all of them when they fit; at least 50,000), then places
# every sample. Pass an int to fit on fewer for speed, or -1 to require all.
dataset.compute_visualization(
    field_name="clip",
    fit_sample_size=500000,   # fit on 500k, place every sample
)

# Method: "umap" (default), "pca" (cheap/deterministic), or "tsne"
dataset.compute_visualization(field_name="clip", method="pca")

# The map's 3D layout alone, for the panel's 3D view: a second layout of the same points
# (on a dataset whose layouts setting is "both", see below)
dataset.compute_visualization(field_name="clip", dims=3)
```

Which layouts a call stores is the dataset's **layouts setting**, `map_dims`:

```python
dataset.map_dims                                    # "2d", "3d" or "both"
client.update_dataset(dataset.id, map_dims="both")  # needs the manage level; changes what the NEXT fit stores
dataset.compute_visualization("clip")               # fits what the setting says
```

- `"2d"`: the 2D map, as before. A 3D layout the map still has from an earlier setting is removed when the fit ends.
- `"3d"`: only the 3D layout is fitted. The map is then a flat map: each point's 2D place is its 3D place seen from
  the layout's widest side, so the 2D view shows the same layout from one side. No 2D fit is made.
- `"both"`: two fits, the 2D first, each a layout of its own. A script that ran `compute_visualization` nightly on a
  dataset that has a 3D layout now makes both fits and takes about twice as long; pass `dims=2` or `dims=3` to make
  one.

`dims=` makes that one layout and is refused with `ValueError`, before any vector is read, where it names a layout
the setting lacks. The answer of `update_dataset` lists, under `will_remove`, the maps whose next fit removes a
layout under the new value; nothing is removed by the change itself, and `client.get_dataset_by_id` goes on giving
that list until those fits are made. A fit reads the setting once, before it reads
a vector, and the server refuses its uploads (409, "the setting changed") if the setting is changed while it runs:
run it again. The fit ends with one call in which the server removes what the setting does not keep and ranks the
map (`client.layout_complete`); if that call fails the places are stored, and the error names the call to make
again without fitting. The result has `layouts`, what was stored (`["2d"]`, `["3d"]` or both).

`"3d"` cannot be chosen for a dataset with a map that has scheduled re-fits (a re-fit makes a 2D layout). The refusal
names the map and why: a re-fit that is scheduled (delete the schedule) or queued (let it finish, or cancel it), or
a map that a re-fit has laid out before, which nothing lifts yet. A patch scale is not touched by the setting and
keeps both layouts. Against
a server without the setting, and on a mirror, `compute_visualization` is as it was: `dims` alone decides.
`fridge.flat_view.flat_projection(places)` gives the nine numbers of a flat map's view for places computed
elsewhere; `client.upload_coordinates3(..., map_dims="3d", flat_projection=numbers)` stores them with the places, and
without them the server keeps the map's own view or computes one from the first places it is sent.

A fit on a sample projects the points it left out through the fitted model, and for each of them it first finds
the nearest fitted points. On a machine with a CUDA graphics card and PyTorch (the `cuda` extra) that search is an
exact comparison with every fitted vector, made on the card: on a large fit the index that otherwise answers is the
slowest part of the run by far (measured with 2.2 million fitted vectors of 512 numbers: 29 to 258 ms a point by the
index, 0.57 ms on the card). It takes half of the card's free memory, at most 6 GB, and passes the fitted vectors
over it in parts, so a card that is shared with a training will do. If the card has no memory to give, at the start
or part way, the run prints why once (and warns) and goes on with the index: it does not fail. Without a card
nothing changes, and neither does a scheduled re-fit, whose fit runs under a memory allowance of its own.

On a dataset set to `"both"`, `dims=3` fits a layout of its own in three dimensions, with the same settings and the
same choices of `fit_sample_size` and `method`. It is independent of the 2D map: it does not move the map's points,
and laying the map out again does not move it. A point is on a map by its 2D place, so the field needs its 2D map first
(`compute_visualization(field)`, or it raises `ValueError` before reading any vector), and a sample that is not on
the map gets no 3D place and is counted in the result's `not_on_map`.
`client.upload_coordinates3(dataset_id, field, [{"sample_id", "x3", "y3", "z3"}, ...])` stores 3D places
computed elsewhere, under the same rules.

A patch scale has a 3D layout the same way: `dataset.compute_visualization("clip_patch_4x4", dims=3)` fits all its
tiles together, as its 2D map is fitted, and stores each tile's places under that tile's field name, so the counts
in its result are of points, one a sample and tile. To store places computed elsewhere, give
`upload_coordinates3` a tile's name (`clip_patch_4x4_r0c0`): the scale's own name has no points and is refused. An
upload that fails part way leaves the scale with some tiles in the new layout and some in the old, and the error
says so (how many tiles were stored) and to run it again. Against a server of 3.4.0 the call raises before any
vector is read: that server has 3D layouts of whole images only.
`client.query_embeddings(dataset_id, field, include_3d=True)` reads a map's points back with their 3D places
(`x3`, `y3`, `z3`, each `None` for a point that has none); its `layout3_id` names the 3D layout and changes when the
layout is made again.
The server places a new sample in the map's 3D layout as it places it on the 2D map, from its nearest mapped
neighbours that have a 3D place. While a 3D layout is being fitted, placement on the map is held, as for a 2D fit:
samples arriving meanwhile reach neither the 2D map nor the 3D layout until it is stored, and are then placed in
both. A sample none of whose neighbours has a 3D place gets none until the layout is made again. A sample whose vector changes while the fit runs gets its place from the
vector the fit read. Before it reads any vector, `dims=3` asks the server whether
it may store a 3D layout, so a missing edit level or a server older than 3D layouts is said at once. For a map of up to 200,000 points the
server can fit the 3D layout itself (`POST /embeddings/reduce` with `"dims": 3`).

Managed maps change layout only through a re-fit. `compute_visualization` checks map state before
fetching vectors or fitting and skips managed fields with a clear message; `compute_all` continues
with hashes and metrics. Server-side `reduce_embeddings` and manual coordinate uploads refuse managed
replacements with HTTP 409. The server places new samples on every map, managed or not, from their nearest
mapped neighbours (the job runner's `map_place` jobs, within seconds of ingest), so no model is kept and no
projection step is needed after an ingest. A field with no map yet (`dataset.map_state(field)["current_points"]`
is 0) needs a first `compute_visualization` or re-fit. While `compute_visualization` lays out a map that
already has points, it holds the server's placement on it (renewed while it works, released when it is done),
so samples ingested meanwhile are placed on the new layout, not the old one.
Incremental writers pause only while a re-fit is active; full replacements also refuse queued re-fits.
Managed and stale-model refusals have distinct error codes and no retry headers. Existing unmanaged maps, such
as those written by external importers, retain their full-fit workflow.

### Refresh Stats

After modifying metadata or adding new fields, refresh stats so they appear in the UI filters:

```python
dataset.refresh_stats()
```

---

## Advanced Usage

### Batch Ingestion

For large datasets, use batch processing:

```python
from fridge import Dataset, Sample
from pathlib import Path

dataset = Dataset("large_dataset")

# Process in batches
batch_size = 1000
samples = []

for image_path in Path("/data/images").glob("*.jpg"):
    sample = Sample(
        filepath=str(image_path),
        metadata={"filename": image_path.name}
    )
    samples.append(sample)
    
    if len(samples) >= batch_size:
        dataset.add_samples(samples)
        print(f"Added {len(samples)} samples")
        samples = []

# Add remaining samples
if samples:
    dataset.add_samples(samples)

print(f"Total samples: {dataset.all().count()}")
```

### Complex Filtering

The filter system supports nested logic. Name metadata fields **without** a
`metadata.` prefix (`"brightness"`, not `"metadata.brightness"`): a prefixed name
is looked up as a key literally called `metadata.brightness`, so it matches
nothing (with `!=` too) and no error is raised.

```python
# AND: All conditions must match
filters = {
    "logic": "AND",
    "filters": [
        {"field": "brightness", "operator": ">=", "value": 0.3},
        {"field": "brightness", "operator": "<=", "value": 0.7},
        {"field": "tags", "operator": "in", "value": ["validated"]}
    ]
}

# OR: Any condition can match
filters = {
    "logic": "OR",
    "filters": [
        {"field": "category", "operator": "=", "value": "cat"},
        {"field": "category", "operator": "=", "value": "dog"}
    ]
}

# Nested: Combine AND/OR
filters = {
    "logic": "AND",
    "filters": [
        {
            "logic": "OR",
            "filters": [
                {"field": "tags", "operator": "in", "value": ["cat"]},
                {"field": "tags", "operator": "in", "value": ["dog"]}
            ]
        },
        {"field": "brightness", "operator": ">", "value": 0.5}
    ]
}

result = dataset.client.query_samples(dataset.id, filters=filters)
samples = result["items"]
```

The same dicts can be built for you: `dataset.filter(...)`, `dataset.query(...)`
and `dataset.samples[...]` all produce them.

#### Supported Operators

| Operator | Description | Example |
|----------|-------------|---------|
| `=` | Equals | `{"field": "category", "operator": "=", "value": "cat"}` |
| `!=` | Not equals: samples that have the field with another value (one with no value matches neither `=` nor `!=`; add `OR category is null` for those) | `{"field": "category", "operator": "!=", "value": "dog"}` |
| `>` | Greater than | `{"field": "brightness", "operator": ">", "value": 0.5}` |
| `<` | Less than | `{"field": "brightness", "operator": "<", "value": 0.8}` |
| `>=` | Greater or equal | `{"field": "score", "operator": ">=", "value": 7.0}` |
| `<=` | Less or equal | `{"field": "score", "operator": "<=", "value": 9.0}` |
| `in` | Value in list | `{"field": "tags", "operator": "in", "value": ["validated"]}` |
| `not in` | Value not in list: samples that have a value, none of them listed (`tags not in` needs at least one tag) | `{"field": "tags", "operator": "not in", "value": ["rejected"]}` |
| `contains` | Case-insensitive substring on text; membership on array fields | `{"field": "filename", "operator": "contains", "value": "cat"}` |
| `exists` / `not_exists` | The metadata key is present / absent (a list of labels, `detections.label`, has no key of its own: there they answer as `is_not_null` / `is_null`) | `{"field": "reviewed", "operator": "exists"}` |
| `is_null` / `is_not_null` | No value (the key is missing or null) / has a value. An empty list is a value, except in `tags` and the other lists kept in a column of their own ([FILTER_QUERY.md](FILTER_QUERY.md#no-value-and-an-empty-list)) | `{"field": "score", "operator": "is_null"}` |
| `is_empty` / `is_not_empty` | The value is a list that holds nothing / a value that isn't one (a sample with no value matches neither; on `tags`, no tags / at least one). Refused (400) on the built-in fields, `location` and a path through a list (`detections.label`: ask `detections`) | `{"field": "detections", "operator": "is_empty"}` |
| `geo_polygon` | Location inside a polygon given as a list of `[lon, lat]` points (not a GeoJSON object). Longitudes past 180 or below -180 make a shape across the antimeridian (176 to 183 holds 177.4 and -178.2); a polygon within -180 to 180 is read as before. A value that is not a list of points, a GeoJSON object included, is refused (400) ([Geospatial filtering](#geospatial-filtering)) | `{"field": "location", "operator": "geo_polygon", "value": [[-122.5, 37.7], [-122.35, 37.7], [-122.35, 37.82], [-122.5, 37.82]]}` |
| `geo_near` | Location within `max_distance` metres of a point | `{"field": "location", "operator": "geo_near", "value": {"point": [-122.42, 37.77], "max_distance": 5000}}` |
| `geo_polygon_exclude` | Location outside the polygon: a sample with no location matches neither `geo_polygon` nor its exclude | `{"field": "location", "operator": "geo_polygon_exclude", "value": [[-122.5, 37.7], [-122.35, 37.7], [-122.35, 37.82], [-122.5, 37.82]]}` |
| `geo_region` / `geo_region_exclude` | Location inside a loaded region (a country, a state or province, or a group of them, by its key: [REGIONS.md](REGIONS.md)) / outside it (a sample with no location is in neither) | `{"field": "location", "operator": "geo_region", "value": "US-KS"}` |

### Custom Embeddings

Add pre-computed embeddings:

```python
import numpy as np
from fridge import Sample

# Pre-computed embedding (e.g., from your own model)
embedding = np.random.rand(512).tolist()

sample = Sample(
    filepath="/path/to/image.jpg",
    embeddings={"my_model": embedding},   # {field_name: vector}
)

dataset.add_samples([sample])
```

The first vectors stored under a field name fix its dimension for the whole
server; a later vector of another length is rejected with HTTP 422.

### Multiple Media Fields

Freedom Ridge supports multiple media sources per sample (e.g., full resolution + thumbnail).

**How it works:**
- `filepath` is a dedicated database column (always present)
- Additional media fields are stored in `metadata` but registered as `media_fields`
- The UI can switch between different media views

```python
# Create dataset with multiple media fields
dataset = Dataset(
    "my_dataset",
    media_fields=["filepath", "thumbnail", "preview"],  # Register which fields contain media
)

# Add sample with multiple media sources
# Note: Additional media fields go in metadata!
sample = Sample(
    filepath="/path/to/full_res.jpg",  # Main field (database column)
    metadata={
        "thumbnail": "/path/to/thumb.jpg",    # Stored in metadata
        "preview": "/path/to/preview.jpg"      # Stored in metadata
    }
)

dataset.add_samples([sample])
```

**In the UI:**
- Use the View selector to switch between `filepath`, `thumbnail`, and `preview`
- Each displays the corresponding image source
- Grid and modal automatically adapt to the selected media field

**Storage:**
- `filepath` → database column
- `thumbnail`, `preview` → `metadata.thumbnail`, `metadata.preview` (JSON)
- `media_fields` → tells UI which metadata fields contain displayable media


---

## Complete Examples

### Example 1: Image Classification Dataset

```python
from fridge import Dataset, Sample
from pathlib import Path
import json

# Create dataset
dataset = Dataset(
    "imagenet_subset",
    description="ImageNet subset for training",
)

# Load class mappings
with open("imagenet_classes.json") as f:
    classes = json.load(f)

# Ingest images, one batched request per class
for class_dir in Path("/data/imagenet").iterdir():
    class_name = class_dir.name
    samples = [
        Sample(
            filepath=str(img_path),
            metadata={
                "class_id": classes[class_name],
                "class_name": class_name,
                "split": "train"
            },
            tags=["imagenet", class_name]
        )
        for img_path in class_dir.glob("*.JPEG")
    ]
    dataset.add_samples(samples, on_duplicate="skip")

print(f"Dataset has {dataset.all().count()} images across {len(classes)} classes")

# Compute embeddings
dataset.compute_embeddings(model_name="clip-ViT-B-32")
```

### Example 2: Object Detection Dataset

```python
from fridge import Dataset

dataset = Dataset("coco_detections")

# One call: reads the COCO JSON and stores each image's boxes as Detections
# (category names as labels, the file's pixel [x, y, w, h] boxes) in
# metadata["ground_truth"]. Images are batched; re-running skips existing files.
dataset.import_coco(
    "/data/coco/val2017",
    "/data/coco/annotations/instances_val2017.json",
    label_field="ground_truth",
)

cars = dataset.filter(**{"ground_truth.label": "car"})
print(f"{cars.count()} images contain a car")
```

### Example 3: Geospatial Dataset

```python
from fridge import Dataset, Sample, geo_within

dataset = Dataset("geo_tagged_images")

# (filepath, longitude, latitude) from your own GPS source: EXIF, a CSV, a log...
records = [
    ("/data/geotagged/img_001.jpg", -122.4194, 37.7749),  # San Francisco
    ("/data/geotagged/img_002.jpg", -73.9857, 40.7484),   # New York
]
dataset.add_samples(
    [Sample(fp, location=(lon, lat), tags=["geotagged"]) for fp, lon, lat in records],
    on_duplicate="skip",
)

# Samples inside a polygon: a list of [lon, lat] points (the ring is closed for you)
san_francisco = [[-122.52, 37.70], [-122.35, 37.70], [-122.35, 37.82], [-122.52, 37.82]]
in_sf = dataset.samples[geo_within(san_francisco)]
print(f"Found {in_sf.count()} samples in San Francisco")

# The same filter as a raw dict. The value is the point list, NOT a GeoJSON
# Polygon object: a GeoJSON dict is refused (400); pass its ring,
# polygon["coordinates"][0].
result = dataset.client.query_samples(dataset.id, filters={
    "logic": "AND",
    "filters": [{"field": "location", "operator": "geo_polygon", "value": san_francisco}],
})
print(f"Found {result['total']} samples in San Francisco")
```

---

## API Reference

### Dataset Class

```python
class Dataset:
    # Creation and loading
    def __init__(name: str, description: str = None, media_fields: list[str] = None,
                 storage_config_id: int = None, is_global: bool = False,
                 everyone_level: str = None)  # load-or-create by name; new datasets are private
    @classmethod
    def from_id(dataset_id: int) -> Dataset  # load existing by id (no create)

    # Properties
    id: int | None
    name: str
    description: str | None
    media_fields: list[str] | None
    created_at: str | None   # ISO-8601
    access_level: str | None  # your level here: "view", "tag", "edit" or "manage" (asks the server)

    # Sample operations
    def add_samples(samples: list[Sample], on_duplicate="error", *, replace_tags=False,
                    field_types=None) -> dict  # {"ids": [...]}
    def count() -> int                               # also len(dataset)
    def iter_samples(selected_fields=None, progress=False, batch_size=1000, filters=None) -> Iterator[Sample]
    def delete_sample(sample_id: int) -> dict     # an image's objects with it: {"objects_deleted": n, ...}
    def get_or_create(filepath: str, **kwargs) -> tuple[Sample, bool]
    def __getitem__(filepath: str) -> Sample            # dataset["/path/img.jpg"]
    # No __len__: use dataset.all().count()
    def delete(*, wait=True, timeout=1800) -> dict | Job          # needs manage; a server job
    def resume_deletion(*, wait=True, timeout=1800) -> dict | Job

    # Querying (returns DatasetView)
    def all() -> DatasetView
    def filter(*conditions, **kwargs) -> DatasetView
    def query(query_string: str) -> DatasetView
    @property
    def samples -> SampleQuery        # for s[s.field == value] syntax

    # Bulk modification
    # sample_ids may be a DatasetView. Large targets run as resumable jobs; wait=False returns the Job.
    def tag_samples(sample_ids: list[int], tags: list[str], *, wait=True, timeout=1800) -> dict | Job
    def untag_samples(sample_ids: list[int], tags: list[str], *, wait=True, timeout=1800) -> dict | Job
    def set_values(sample_ids: list[int], field: str, value: Any, *, wait=True, timeout=1800) -> int | Job
    # needs edit. Deleting an image deletes its object samples: the result's deleted_count counts the samples
    # targeted, objects_deleted the objects that went with their images. A bulk delete deletes an image's objects
    # even when its filter or excluded_ids left them out, and counts them in objects_deleted. A view whose filter has
    # a condition without a value is refused (400); see "Deleting samples by a view".
    def delete_samples(sample_ids, *, wait=True, timeout=1800) -> dict | Job
    # Objects with no image (docs/OBJECT_PATCH_VIEW.md): counts by kind, a view of them, and deleting the kinds named
    # (edit; by default only those whose image is gone; refused on a mirror)
    def unlinked_objects() -> dict      # {'total', 'kinds': {...}, 'linkable', 'linked', 'mirror', 'filter'}
    def unlinked_objects_view(kinds: list[str] | None = None) -> DatasetView
    def delete_unlinked_objects(kinds=('image_gone',), *, wait=True, timeout=1800) -> dict | Job
    # One embedding field's vectors only; see "Deleting a field's vectors". sample_ids: a list or a view
    def delete_embeddings(field, sample_ids, *, wait=True, timeout=1800) -> dict | Job   # needs edit
    def delete_embedding_field(field, *, wait=True, timeout=1800) -> dict | Job   # every sample; needs edit
    # Requests of at most 5,000 patches, each waited in turn; wait=False returns one Job per batch
    # (a single Job for one batch). Completed batches stay applied if a later one fails.
    def set_values_per_sample(field: str, values_by_id: dict[int, Any], batch_size=5000, *, wait=True,
                              timeout=1800) -> int | Job | list[Job]
    # A bulk delete never splits an image over two of its steps. One image that alone takes longer than a step stops
    # the job, whose error names it: delete it with the single delete_sample(id) above, then resume the job
    # (delete_samples([id]) is a bulk delete again and stops the same way).
    # A stopped (cancelled/failed) bulk job: client.resume_bulk_job(job_id) runs the rest;
    # client.discard_bulk_job(job_id) keeps completed chunks, never runs the rest and stops blocking revert.

    # Hashes & dedup
    def set_hashes(sample_ids: list[int], hashes: dict[str, str]) -> int
    def compute_hashes(image_loader=None, algorithms=None, batch_size=100, overwrite=False) -> dict
    def compute_content_hashes(field_name="md5", image_loader=None, batch_size=100) -> dict   # counts
    def find_duplicate_hashes(field_name, limit=50, offset=0, filters=None) -> dict
    def find_exact_duplicates(field_name="md5", limit=50, offset=0) -> dict
    def sample_duplicates(sample_id, field_name="_any") -> dict
    def find_duplicates(field_name="clip", thresh=0.04, max_samples=None, k=20, ef_search=64, chunk=5000,
                        group_field="emb_dup_group") -> list[list[int]]
    def duplicates_view(groups, keep_first=True) -> DatasetView

    # Quality / curation (from embeddings; write a per-sample score)
    # uniqueness/representativeness/find_duplicates run server-side over the HNSW index
    def compute_uniqueness(field_name="clip", k=3, metadata_field="uniqueness", max_samples=None, ef_search=64,
                           chunk=5000) -> dict
    def compute_representativeness(field_name="clip", metadata_field="representativeness", max_samples=None,
                                   chunk=20000) -> dict
    def compute_hardness(logits_field, metadata_field="hardness") -> dict
    def find_unique(count, field_name="clip", sample_size=200000, max_samples=None) -> list[int]

    # Structured labels & evaluation
    def evaluate_detections(pred_field, gt_field, eval_key="eval", iou=0.5, classes=None) -> dict
    def evaluate_classifications(pred_field, gt_field, eval_key="eval", classes=None) -> dict
    def evaluate_segmentations(pred_field, gt_field, eval_key="eval", image_loader=None) -> dict
    def compute_mistakenness(pred_field, gt_field, metadata_field="mistakenness") -> dict
    def compute_leaky_splits(split_field, field_name="clip", thresh=0.04, max_samples=None) -> dict
    def to_patches(label_field, dest_name, patches_dir, image_loader=None, on_duplicate="skip") -> Dataset
    def set_values_per_sample_multi(updates_by_id, batch_size=5000, *, wait=True, timeout=1800) -> int | Job | list[Job]

    # Import / export (standard CV formats)
    def import_coco(images_dir, annotations_json, label_field="ground_truth", on_duplicate="skip")
    def import_yolo(images_dir, labels_dir, classes, label_field="ground_truth", on_duplicate="skip")
    def import_voc(images_dir, annotations_dir, label_field="ground_truth", on_duplicate="skip")
    def import_classification_dir(root, label_field="ground_truth", on_duplicate="skip")
    def export(export_dir, format="coco", label_field="ground_truth")   # also on DatasetView

    # Field management & merge
    def get_schema(filters=None) -> list[dict]   # each field with description, unit, description_source, values_private
    def set_field_description(field, description=None, unit=None) -> dict   # needs edit; "" clears one
    # Each waits for its server job; wait=False returns the Job
    def rename_field(field_name, new_name, *, wait=True, timeout=1800) -> dict | Job
    def clone_field(field_name, new_name, *, wait=True, timeout=1800) -> dict | Job
    def clear_field(field_name, *, wait=True, timeout=1800) -> dict | Job
    def merge_samples(source, key_field="filepath", fields=None, skip_existing=False) -> int
    # {"seen","added","skipped"}, "rewritten" (added with a new filepath) with path_prefixes={old: new}, and
    # "objects_without_image" (objects added with parent_id null) when the view holds objects
    def add_samples_from(source, *, embedding_fields=None, hash_fields=None, batch_size=500, path_prefixes=None) -> dict

    # Embeddings & visualization
    # Both return {"total", "written", "dropped", "dropped_sample_ids"}
    def compute_embeddings(model_name="clip-ViT-B-32", field_name="clip", image_loader=None, batch_size=50,
                           force_register=False, skip_existing=False,
                           model_source="sentence-transformers") -> dict
    def compute_patch_embeddings(model_name="openai/clip-vit-base-patch32", field_name="clip", scales=None,
                                 image_loader=None, batch_size=50, reduce=True, partition=None,
                                 total_partitions=None, num_threads=4) -> dict
    def compute_visualization(field_name="clip", fit_sample_size="auto", method="umap", dims=2) -> dict
    def refresh_stats(*, wait=True, timeout=1800, force=False) -> dict | Job

    # List fields kept in a column of their own (array fields)
    def create_array_field(name: str, *, timeout: float = 3600) -> dict  # waits for a registration job
    def list_array_fields() -> list[str]

    # Versioning
    def create_version(name: str, description: str = None, include_metadata: bool = True,
                       created_at: datetime = None, created_by: str = None) -> dict
    def list_versions() -> list[dict]
    def version_status() -> dict
    def diff(version_name: str = None, version_id: int = None) -> dict   # version vs current
    def checkout(version_name: str = None, version_id: int = None) -> Iterator[Sample]  # snapshot samples
    def version(version_name: str = None, version_id: int = None) -> VersionView  # queryable, read-only
    def revert(version_name: str = None, version_id: int = None, restore_deleted: bool = False,
               exact_membership: bool = False, restore_settings: bool = False) -> dict

    # Access (needs manage); see "Sharing a dataset"
    def grant_access(user_id: int = None, *, group: str = None, level: str = None) -> dict
    def revoke_access(user_id: int = None, *, group: str = None) -> None
    def list_access() -> dict   # {"is_global", "everyone_level", "grants", "group_grants"}
    def set_everyone_level(level: str | None) -> None   # "view" | "tag" | "edit": global; None: private
```

### DatasetView Class

```python
class DatasetView:
    # Filtering (returns new DatasetView)
    def filter(condition: Condition) -> DatasetView
    def match(condition: Condition) -> DatasetView  # Alias for filter
    def exclude(condition: Condition) -> DatasetView
    
    # Ordering and pagination
    def order_by(field: str, descending: bool = False) -> DatasetView
    def sort_by(field: str, reverse: bool = False) -> DatasetView  # Alias
    def limit(n: int) -> DatasetView
    def skip(n: int) -> DatasetView
    def offset(n: int) -> DatasetView  # Alias for skip
    
    # Field selection
    def select_fields(fields: list[str]) -> DatasetView
    
    # Iteration
    def iter_samples(progress: bool = False, autosave: bool = False, batch_size: int = None) -> Iterator[Sample]
    def __iter__() -> Iterator[Sample]
    def __len__() -> int        # matches of the filters; see count()
    
    # Accessors
    def first() -> Sample | None
    def to_list() -> list[Sample]
    def ids() -> list[int]
    def count() -> int          # matches of the filters; call it before limit()/skip()
    
    # Aggregations (exact, server-side, filter-scoped)
    def aggregate(aggregations: list[dict]) -> list[dict]   # batched, one request
    def count_values(field: str, limit: int = None) -> dict[Any, int]   # exact discrete counts
    def distinct(field: str, limit: int = None) -> list[Any]            # exact distinct values
    def bounds(field: str) -> tuple[float, float]                       # exact min/max
    def histogram_values(field: str, bins: int = 10) -> list[dict]
    def values(field: str) -> list[Any]              # aligned with view length (None if missing)
    def sum(field: str) -> float
    def mean(field: str) -> float
    def std(field: str) -> float
    def quantiles(field: str, quantiles: list[float] = None) -> dict[float, float]
    def schema() -> list[dict]
    
    # Similarity search
    def sort_by_similarity(
        sample: Sample = None,
        sample_id: int = None,
        vector: list[float] = None,
        text: str = None,
        field_name: str = "clip",
        limit: int = None     # default: the view's limit, else 50
    ) -> SimilarityResultView
```

### Sample Class

```python
class Sample:
    def __init__(
        self,
        filepath: str,
        tags: list[str] = None,
        metadata: dict = None,
        location: dict | tuple = None,     # GeoJSON Point or (lon, lat)
        heading: float = None,
        embeddings: dict[str, list[float]] = None,
        hashes: dict[str, str] = None,
        array_fields: dict[str, list[str] | None] = None,  # None: never set (left out when added)
    )
    
    # Properties
    id: int                    # Set after adding to dataset
    filepath: str
    media_type: str            # "image", "video", etc.
    metadata: dict
    tags: list[str]
    location: dict | None      # GeoJSON Point
    heading: float | None      # Compass heading in degrees
    embeddings: dict[str, list[float]]  # to upload; empty on samples read back
    hashes: dict[str, str]     # {field_name: hash_hex}; to upload, empty on samples read back
    array_fields: dict[str, list[str] | None]  # list fields (e.g., inferred_tags); None when never set
    distance: float | None     # Set for similarity search results
    created_at: str            # ISO-8601
    last_modified_at: str      # ISO-8601
    
    # Methods
    def save() -> None         # Persist changes to backend
```

---

## Best Practices

### Performance

1. **Use batch operations** - one `add_samples(list)` call is much faster than many `add_samples([s])` calls
2. **Index metadata fields** - For frequently filtered fields, call `dataset.promote_field("field")`
3. **Limit result sets** - Use `limit` and `offset` for pagination
4. **Send embeddings with the samples** - for continuous ingest, put vectors on each `Sample` (`embeddings=`) so they arrive in the same request; use `compute_embeddings()` to backfill

### Data Organization

1. **Use consistent metadata schemas** - Define a schema for your metadata structure
2. **Tag strategically** - Use tags for categorical grouping (train/val/test, quality levels)
3. **Store file paths as absolute** - Avoid relative paths that break when moving data
4. **Include provenance** - Track where data came from in metadata

### Error Handling

```python
from fridge import Dataset, Sample
import logging
import os

logger = logging.getLogger(__name__)

# Dataset(name) loads the dataset if it exists, otherwise creates it.
dataset = Dataset("my_dataset")
samples = [Sample("/data/images/a.jpg"), Sample("/data/images/b.jpg")]

# Validate samples before adding
valid_samples = []
for sample in samples:
    if os.path.exists(sample.filepath):
        valid_samples.append(sample)
    else:
        logger.warning(f"File not found: {sample.filepath}")

dataset.add_samples(valid_samples)
```

---

## Troubleshooting

### Common Issues

**Problem:** `ConnectionError` when calling the SDK

**Solution:** The SDK talks to the Freedom Ridge HTTP API, not a database directly.
Check the API is reachable and that you pointed the SDK at the right URL:
```bash
curl http://localhost:8000/api/config
```
```python
import fridge
fridge.connect("http://localhost:8000/api")  # or set FRIDGE_API_URL
```

**Problem:** `401 Unauthorized` / `403 Forbidden`

**Solution:** Authenticate first — `fridge.connect(url, api_token=...)` (or
`$FRIDGE_API_TOKEN`), or `fridge.get_client().login(user, pass)`. A `403` on a
specific dataset means your user/token lacks access to it. See
[Connecting & Authenticating](#connecting--authenticating).

**Problem:** `ImportError: No module named 'sentence_transformers'` (embeddings)

**Solution:** Install the `embeddings` extra (see [Installation](#installation)):
```bash
pip install -e "python/[embeddings]"
```

**Problem:** Slow sample insertion

**Solution:** Use one batched call instead of many small ones:
```python
# Slow: one HTTP request per sample
for sample in samples:
    dataset.add_samples([sample])

# Fast: a single batched request
dataset.add_samples(samples)
```

---

## Patch-Based Similarity Search

Freedom Ridge supports dividing images into grid patches, computing embeddings per patch, and searching for similar regions across a dataset. This is useful for finding specific objects, patterns, or textures that appear in only part of an image.

### Computing Patch Embeddings

```python
from fridge import Dataset

dataset = Dataset("my_dataset")

# Compute patch embeddings at two scales
# 2x2 = 4 patches (1/4 of image each) — good for large objects
# 4x4 = 16 patches (1/16 of image each) — good for medium objects like signs
dataset.compute_patch_embeddings(
    model_name="openai/clip-vit-base-patch32",
    scales=["2x2", "4x4"],
    batch_size=50,       # Images per GPU batch
    reduce=True,         # Run UMAP reduction for embeddings panel visualization
)
```

This will:
1. Divide each image into grid patches at each scale
2. Run CLIP on each patch
3. Upload patch embeddings (stored as `clip_patch_2x2_r0c0`, `clip_patch_4x4_r3c2`, etc.)
4. Run UMAP reduction so patches appear in the embeddings panel

Patch search compares the selected patch with every patch at that scale. To make it an index
search, give each tile position its own HNSW index, once per scale (16 for `4x4`). Patch search
and find-unlabeled use them once every position of the scale has one; until then they rank every
patch exactly, which takes seconds on a large dataset. Each index takes about as much disk as its
vectors, and covers the dataset it was built on.

```python
for r in range(4):
    for c in range(4):
        dataset.build_ann_index(f"clip_patch_4x4_r{r}c{c}")
```

### One image's patch vectors, without a server

`fridge.compute_image_patch_vectors(image, scale="4x4")` returns one PIL RGB image's patch vectors: a
float32 array of `rows × cols` rows (16 × 512 for `4x4`), L2-normalised, in tile order r0c0, r0c1, …,
r3c3. They are exactly the vectors `compute_patch_embeddings` stores as `clip_patch_4x4_r{row}c{col}`.
It needs no client and no network beyond loading the model once, so it can run where the images are (a
batch job next to the bucket, say) and write vectors a server imports later.

```python
import fridge
from PIL import Image

vectors = fridge.compute_image_patch_vectors(Image.open("field.jpg").convert("RGB"), "4x4")
vectors.shape  # (16, 512)
```

- **Tiles.** Each tile is `width // cols` by `height // rows` pixels. The last column and row reach the
  image's edges, so every pixel is in exactly one tile, whatever the size.
- **Model.** CLIP `fridge.PATCH_MODEL_ID` at Hugging Face revision `fridge.PATCH_MODEL_REVISION`, the
  revision `compute_patch_embeddings` loads too. `fridge.load_patch_model()` loads it, on CUDA when there
  is one. Call it once in a Dockerfile to warm the Hugging Face cache (`HF_HOME`), then run with
  `HF_HUB_OFFLINE=1`. Pass its result as `model=` to reuse it; by default the function loads it once.
- **Compatibility.** Vectors are interchangeable when `PATCH_MODEL_ID`, `PATCH_MODEL_REVISION` and
  `fridge.PATCH_CROP_VERSION` match. The crop version changes only when the tiles or their preprocessing
  do.

Install the `patch-embeddings` extra.

### Importing patch vectors computed elsewhere

`dataset.import_patch_vectors(prefix)` (admin) loads patch vectors written to S3, for example by a batch
job running `compute_image_patch_vectors` next to the images, so no image is downloaded twice. It runs as a
server job and returns its result, or its `Job` with `wait=False`.

```python
result = dataset.import_patch_vectors("s3://my-patches/patch-vectors/openai-clip-vit-base-patch32@3d74acf/4x4/v1/")
result["images"], result["unmatched"], result["bad_files"]
```

The prefix holds:

- **`info.json`**, written once, describing the vectors:
  - required: `scale` (`"4x4"`), `shape` (`[16, 512]`: tiles, then values), and `dtype` (`"float32"`);
  - anything else, such as `model`, `revision`, `crop_version` and `sdk_version`, is kept in the job's
    result.
- **Parquet files** (`*.parquet`, one per image or many images each) with the columns:
  - `filepath`: the sample's full `s3://bucket/key`;
  - `vectors`: a `fixed_size_list<float32, 8192>` for `4x4` (tiles × values), in tile order r0c0, r0c1, …;
  - `scale`.

The bucket must be one a storage configuration serves to this dataset (Settings → Storage
Configuration). Before anything is queued, the import checks the `info.json` and that the fields'
vector length matches what they already hold.

The job reads the files in key order, a batch at a time, and matches each row to an image sample by
`filepath`. Each tile becomes `<field_name>_patch_<scale>_r{row}c{col}`, replacing a vector already
there. A stopped or restarted job resumes after the last batch it committed.

Rows that match no sample, and files that can't be read, are counted, with up to five examples each, but
they don't fail the import. With `build_indexes=True` (the default) the job then queues each tile
position's search index, as `build_ann_index` would.

The import runs in the dataset's maintenance lane, so statistics refreshes and map placement on that
dataset wait until it ends. Bulk edits don't. `timeout` (a day by default) only limits the wait; it never
cancels the import.

### Patch Similarity Search (SDK)

```python
from fridge import Dataset

dataset = Dataset.from_id(15)
results = dataset.client.patch_similarity_search(
    dataset_id=dataset.id,
    sample_id=12345,       # Source image
    field_name="clip",
    patch_scale="4x4",
    patch_row=2,           # Row of selected patch
    patch_col=3,           # Column of selected patch
    limit=50,
)

# Each result includes the best-matching patch location
for r in results:
    print(f"Sample {r['sample_id']}: patch r{r['patch_row']}c{r['patch_col']} (distance: {r['distance']:.4f})")
```

### Patch Search in the UI

1. Open a sample in the detail modal
2. Select a patch scale from the "Patches" dropdown (e.g., 4x4)
3. Click on a grid cell to select a patch
4. Click "Search Similar Patches"
5. The grid view shows matching images with the matching region highlighted

### Distributed Patch Computation

For large datasets, split the work across multiple machines. Each worker
processes a partition of the dataset independently. No coordination needed —
workers write to the same Freedom Ridge API.

**Using the CLI script:**
```bash
# On worker 1 of 10:
python examples/sdk/compute_patch_embeddings.py \
    --dataset MyDataset --scales 2x2 4x4 \
    --partition 1 --total-partitions 10 --no-reduce

# On worker 2 of 10:
python examples/sdk/compute_patch_embeddings.py \
    --dataset MyDataset --scales 2x2 4x4 \
    --partition 2 --total-partitions 10 --no-reduce

# ... workers 3-10 ...

# After all workers finish, run UMAP reduction once:
python examples/sdk/compute_patch_embeddings.py \
    --dataset MyDataset --reduce-only
```

**Using the SDK directly:**
```python
from fridge import Dataset

dataset = Dataset("my_dataset")
dataset.compute_patch_embeddings(
    scales=["4x4"],
    partition=1,             # This worker's partition (1-indexed)
    total_partitions=10,     # Total workers
)
```

**Custom compute pipelines** (e.g., AWS Lambda, Spark, Kubernetes):

Upload patch embeddings via the API — the field_name encoding is handled
server-side:
```python
client = dataset.client
client.upload_patch_embeddings(dataset.id, [
    {
        "sample_id": 12345,
        "vector": [0.1, 0.2, ...],  # Your CLIP vector
        "field_name": "clip",
        "patch_scale": "4x4",
        "patch_row": 2,
        "patch_col": 3,
    },
    # ... more patches
])
```

### UMAP Reduction for Patches

After computing patch embeddings (especially after distributed runs), run UMAP to enable the embeddings panel:

```python
dataset.compute_visualization(field_name="clip_patch_4x4")
```

This fits on the client, sized to the machine's RAM, and places every patch.
Don't use `client.reduce_embeddings` for patch fields: it fits on the server, and
by default (`max_embeddings=100000`) it reduces only the first 100,000 vectors and
leaves the rest without coordinates, with no error. Compare `reduced` with
`total_embeddings` in the result; older backends report the capped count in both
(`{"total_embeddings": 100000, "reduced": 100000}`), hiding the vectors left out.
`max_embeddings=-1` fits every vector, but the server refuses any fit of
more than 200,000 vectors with HTTP 413. A 4x4 grid is 16 vectors per image, so
more than 6,250 images already exceed the default, and 12,500 exceed the limit.

Or via CLI:
```bash
python examples/sdk/compute_patch_embeddings.py --dataset MyDataset --reduce-only
```

After reduction, select `clip_patch_4x4` or `clip_patch_2x2` in the embeddings panel dropdown to visualize all patches in 2D space.

---

## 3D cuboids and calibration

`Cuboid` / `Cuboids` are JSON-compatible labels. Store a list under any metadata
field name and a `Calibration` under `metadata.calibration`:

```python
from PIL import Image
from fridge import Calibration, Cuboid, Cuboids, Sample, objects_from_cuboids

calibration = Calibration(
    P=[700, 0, 621, 0, 0, 700, 187.5, 0, 0, 0, 1, 0],  # row-major 3×4
    image_size=[1242, 375],  # original width and height, required
)
boxes = Cuboids([
    Cuboid("Car", center=[1, 0.5, 14], size=[4, 1.8, 1.5], yaw=-0.7,
           id="frame-1-car-1", confidence=0.95, occluded=1, difficulty="moderate"),
])
sample = Sample("/data/frame-1.png", location=(-122.42, 37.77))
sample.calibration = calibration
sample.ground_truth_3d = boxes
parent_id = dataset.add_samples([sample])["ids"][0]

with Image.open(sample.filepath) as image:
    objects = objects_from_cuboids(
        parent_id, sample.filepath, image, boxes, calibration, "/data/crops",
        location=sample.location, field="ground_truth_3d",
    )
dataset.add_samples(objects, on_duplicate="update")
```

Paths above are examples: use a producer-writable directory under your backend's
`FRIDGE_DATA_ROOT`. The helper writes a separate JPEG for each visible box. Stable
parent paths, field names and cuboid IDs give stable crop paths. Pass the source
field name (`field=`, required); it is stored as `cuboid_field`
and keeps ground-truth and prediction crops and modal selection independent. `DontCare` labels and boxes
with no projected image extent are skipped. The PIL image must match `image_size`.

The required `_type: "cuboid"` marker is added automatically. `center` is the
geometric centre in metres; `size` is `[length, width, height]`. With `frame="camera"`
(default), x is right, y down, z forward; yaw rotates about y. With `frame="lidar"`,
x is forward, y left, z up; yaw rotates about z. Zero yaw heads along +x in either
frame. LiDAR boxes require a row-major 4×4 affine matrix in
`calibration.transforms["lidar->camera"]`. Optional `confidence`, `truncated`,
`occluded`, and `alpha` are top-level label fields; extra keyword arguments are
stored under `attributes`.

`box.corners()` returns eight corners in its own frame (0–3 are the front face).
`calibration.project(box)` returns `(edges, extent)`: up to twelve pixel edge
segments and an image-clamped `[x, y, width, height]`, or `None` for an invisible
extent. Edges are clipped at homogeneous depth 0.1 before division, so a box partly
behind the camera stays visible. P must use a unit optical axis in its third row
(KITTI convention), so this threshold is in metres. Pixels refer to the original image; the frontend
scales them for thumbnails. `calibration.distance(box)` measures centre distance
in the camera frame.

Object rows carry `parent_id`, `parent_filepath`, `cuboid_id`, `cuboid_field`, normalized projected
`crop_bbox`, `label`, optional confidence/KITTI fields, `distance_m`, `length_m`,
`width_m`, `height_m`, and `yaw`, plus extra attributes such as `difficulty` and
`num_lidar_points`. Canonical links and geometry take precedence over attributes.
The supplied parent location is inherited. These scalar fields use the existing
sidebar, histogram and image/object cross-grain filters. For categorical occlusion,
call `dataset.client.set_field_display_type(dataset.id, "occluded", "enum")`.

`Cuboid.from_kitti(line, image_size)` converts bottom-face centre to geometric
centre, preserves the normalized annotated `bbox_2d`, and computes benchmark
difficulty (`easy`, `moderate`, `hard`, `unrated`). `Calibration.from_kitti(text,
image_size)` reads P2 and composes R0_rect × Tr_velo_to_cam once. It ignores
non-numeric lines, keeps R0_rect, Tr_velo_to_cam and Tr_imu_to_velo under `kitti` so an export is lossless, and drops the unused projections. These are conversion helpers; importing
datasets and serving point clouds are separate features.

Cuboid lists are toggled under **Overlays**, and individual boxes can be hidden
or selected in the modal. Clicking an object opens its parent and selects its
`cuboid_id`. Editing parent labels does not rewrite object rows: producers must
regenerate both. As with other SDK labels, values read back from the server are
plain dictionaries/lists; reconstruct `Calibration` from its P, image_size and
transforms when calling its methods.

---

## Support

- **Documentation:** [docs/](../docs/)

Use the Issues or Discussions tab of
https://github.com/freedomridge/freedomridge.
