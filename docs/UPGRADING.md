# Upgrading

Freedom Ridge has one version number for the server, the web app and the Python SDK, in the
`VERSION` file. Each release is tagged `vX.Y.Z`. [CHANGELOG.md](../CHANGELOG.md) says what changed,
with **upgrade notes** when a release needs more than the steps below: a migration that takes a
while on a large database, downtime, a configuration change or an SDK change.
`GET /api/health` and Settings → System status show the version a server runs.

## What is supported

- **Upgrade from any earlier release straight to the latest one** within the same major version
  (or as its release notes say). You don't need to install the versions in between: the migration
  runner applies every migration the database lacks, in order. CI checks this for each release: it
  upgrades a database created by that release and compares it with a fresh install.
- **3.x upgrades a 2.14.0 database.** 3.0.0 starts from a new baseline schema, 2.14.0's: from an older
  release, upgrade to 2.14.0 first, then to 3.x ([From a release before 2.14.0](#from-a-release-before-2140)).
  A later major version may start from a new baseline again; its release notes then name the release to
  upgrade to first.
- **Migrations only go forward.** Going back is restoring the backup taken before the upgrade
  and running the previous version (below).
- Versions follow [Semantic Versioning](https://semver.org): a release that breaks the SDK, the
  HTTP API or this upgrade path is a new major version.

## A Docker server

From the checkout the server runs, with `docker-compose.prod.yml`:

1. Read the CHANGELOG entries between your version and the new one.
2. Back up the database as in [Backup and migration](BACKUP_AND_MIGRATION.md), and keep the dump
   until you're happy with the new version.
3. Check out the release and pull its images from ghcr.io (each release publishes them):
   ```bash
   git fetch --tags
   git checkout vX.Y.Z
   docker compose -f docker-compose.prod.yml pull
   ```
   To build them from the checkout instead, as releases before 2.2.0 need, run
   `docker compose -f docker-compose.prod.yml build --pull`. Building needs BuildKit (`docker compose build`, or
   `docker build` with the buildx plugin); the legacy builder stops at the step that adds the region boundaries.
4. Stop the app, apply the migrations with it stopped, then recreate the containers. From a release before
   2.14.0, upgrade to 2.14.0 first ([From a release before 2.14.0](#from-a-release-before-2140)).
   ```bash
   docker compose -f docker-compose.prod.yml stop backend job-runner worker backup frontend
   FRIDGE_DB_CONTAINER=$(docker compose -f docker-compose.prod.yml ps -q db) \
     bash scripts/apply_migrations.sh
   docker compose -f docker-compose.prod.yml up -d
   ```
   Running, the old version would go on serving requests and running jobs against the changed schema until it is
   replaced: its API checks the schema only in `/api/health`, and its job runner only when it starts. That is
   every service but the database and nginx: a migration may refuse to run while anything else is connected, and
   a scheduled dump that ran during the migrations would make them wait behind it, or fail. `up -d` starts all
   five again. The server is down from the `stop` until the new version answers in step 5.
5. Check `https://YOUR_DOMAIN/api/health`. It answers `"status": "ok"` with the new `version`.
   While it answers 503 (and the backend container reports unhealthy), its lists say why:
   `pending_migrations` or `stale_functions` (run step 4 again), or `unknown_migrations` (the
   database is newer than the code that's running).

Machines that use the Python SDK should install it from the same release:
`pip install "freedomridge==X.Y.Z"`.

Each build leaves layers in Docker's build cache, which Docker trims once it passes its
garbage-collection limits (`docker buildx inspect` shows them). To free the disk space sooner, run
`docker builder prune --filter until=24h` soon after an upgrade. It removes what only earlier
builds used and keeps the new build's cache, so the next upgrade still builds quickly.

## Primaries and followers

A primary and its [followers](FOLLOWERS.md) are separate installations: each has its own database and runs
its own migrations, and they talk only through the follower API. So:

- **Upgrade them one at a time, in either order.** Any two releases from 2.6.0 on follow each other: a follower
  on an older or newer release than its primary keeps its mirrors in sync. A feature that needs both sides (the changelog says so) starts working once both
  have it.
  From 2.11.0 a datetime filter can count differently on each side until both run it
  ([Upgrading to 2.11.0](#upgrading-to-2110)).
- **A mirror's images under the primary's media limits come with the PRIMARY's release**
  ([Followers](FOLLOWERS.md#reaching-the-primary)): its proxy gives a follower's image requests those limits once the
  primary runs a release that has them and its proxy configuration is rendered and loaded again. A changed
  `nginx.conf` is rendered only when nginx starts, so after the upgrade run
  `docker compose -f docker-compose.prod.yml up -d --no-deps --force-recreate nginx`. A follower that upgrades alone
  gains nothing from it. A follower passing a primary's refusal on as a refusal (429 or 503 with a `Retry-After`,
  where it answered 502) comes with the follower's own release.
- **Lassos across 2.11.** A lasso drawn on 2.11 records its map's layout (`layout_id`) and, until 2.12, its model
  (`model_id`) beside it, so a follower on 2.10.x or earlier, which refuses a whole-image lasso without a model on a
  map its primary re-fitted, still accepts it in a relayed search. 2.12 stops writing `model_id`: upgrade followers
  to 2.11 or later before their primary takes 2.12. A 2.11 follower of a 2.10.x primary gets no layout ids from it,
  so a lasso on its copy of one of the primary's maps doesn't warn when the primary lays that map out again, until
  the primary runs 2.11. Lassos on the follower's own maps warn as on any 2.11 server.
- **While a primary is being upgraded** its followers keep their mirrors, read-only as always, show the
  primary's last error on Settings → Primaries, and catch up from its change log when it answers again.
- **Going back on a primary** is a restored primary to its followers: each stops its copy and takes a new one,
  as a new dataset. Restore into a new or empty database, as the backup from step 2 is restored. A restore over
  the same database isn't detected, and followers would keep rows the primary no longer has
  ([Followers](FOLLOWERS.md#the-followers-protocol)).
- **Going back on a follower** (restoring its backup) leaves its mirrors behind what it had told the primary
  it held. The primary refuses the older position, and the follower copies those datasets again into the same
  mirrors, reading every block again: hours for a large dataset. A dataset it started following after the backup
  is copied as a new one.

## From a release before 2.14.0

3.0.0 squashed the migrations up to 2.14.0 into its baseline schema, so its `scripts/apply_migrations.sh` upgrades
only a 2.14.0 database. On an older one it stops before changing anything and says so; `/api/health` answers 503
with the same reason in `pending_migrations`. Upgrade in two steps, each with the steps of
[A Docker server](#a-docker-server):

1. To 2.14.0: steps 1 to 5 with `git checkout v2.14.0`. The migrations of every release since 1.0.0 are in that
   checkout; crossing 2.9.0 or 2.11.0 on the way, read [Upgrading across 2.9.0](#upgrading-across-290) and
   [Upgrading to 2.11.0](#upgrading-to-2110) first.
2. To 3.x: the same steps with the new tag. Its migration runner first records its baseline in place of the 45
   ledger rows of a 2.14.0 database (the 1.0.0 baseline and its 44 migrations), then applies the migrations since.

The launcher upgrades a folder from 2.14.0 only, and otherwise says to run `npx freedomridge@2.14.0` first.
A backup taken before 2.14.0 is restored the same way: restore it with the 2.14.0 checkout, then upgrade.

## Stored values made to fit their types (migration 0046)

From this release a value that does not fit its field's type is refused at the write
([SDK.md](SDK.md#a-value-must-fit-its-fields-type)). A database from before it may hold such values: a text in a number
field, a list field whose values are texts. Once, when the database comes to this release, migration
`0046_stored_values_fit.sql` makes them fit, for every registered metadata field of every dataset (on a follower, its
mirrors' own `@local.` fields; the rest of a mirror is its primary's, and comes from the primary's repair by the sync).
It decides each field on its values as stored, and only then changes anything:

1. **Every value fits the field's type or converts to it** (a text written as a plain decimal number in a number
   field, `"true"` and `"false"` in a yes/no field): the type stays, and each value that converts is converted where it
   lies, as a write stores it (`"4.50"` becomes 4.5). A field whose values all fit is not touched.
2. **Else one type takes every value as stored:** the field takes that type and no sample is touched, a `"4"` among
   texts included. The type is the one a first write of those values would give: the kind they share, or `string` for
   single values of more than one kind (`"CC BY 2.0"` among numbers, `""` among dates); `list` where every value is a
   list. As a type change by hand: the field's display type, map overlay and statistics are forgotten, and a promoted
   field loses its index (Dataset Settings > Indexes builds it again).
3. **Else no type takes them all** (a list or an object beside values of another sort): the field is left as it is,
   its type and every value, and named. No write fails because of it. A copy of the dataset (`add_samples_from`, the
   instance sync) is refused while the field holds such values: a copy writes them again, and a write is judged. The
   way out is the field's owner's: clear the field, or write its values again as one sort.

The runner prints a line a field it changes or leaves, and a total:

```
Applying 0046_stored_values_fit.sql...
  dataset 3 (coco), field license: number becomes string, no value converted
  dataset 3 (coco), field n: stays number; values converted: 2
  dataset 3 (coco), field note: left as string (no one type takes its values), holds list 1, string 41619
  datasets read: 4; fields repaired: 2 (rows rewritten: 2); fields left as they are: 1
```

A dataset it changed is asked a full statistics refresh, which runs once the app is up. Run again (the migration is
recorded once, but the same function runs in every version restore), it finds nothing to do. A backup taken before
this release and restored onto it is repaired by the same step 4.

- **How long:** it reads every sample of every dataset, about 70 microseconds a sample of 50 fields, and rewrites
  only the rows that hold a value to convert, about 0.2 ms a row; a dataset with a field that changes type or is left
  is read a second time for that field. Measured on 200,000 samples of 50 fields (about 1 KB of metadata a sample):
  14 s when nothing is at fault, 68 s when every row holds texts to convert and one field changes type. It grows in
  step with the rows: a million samples take five times as long.
- **Disk:** each rewritten row is a new row version, as any edit of its metadata: about 1.7 KB more in `samples` and
  its indexes a row (338 MB for the 200,000 rows above), and about 14 KB of WAL a row (2.8 GB), kept until the next
  checkpoint (longer if WAL is archived or a replica lags). VACUUM reuses the space later; plain VACUUM gives none back
  to the disk.
- **WAL when there is nothing to repair:** with data checksums on (PostgreSQL 18's default for a new database), reading
  a row for the first time since it was written also writes its page to WAL. On a database loaded or changed since its
  last VACUUM, the migration can write up to the size of `samples` in WAL even when it repairs nothing:
  `SELECT pg_size_pretty(pg_table_size('samples'))` gives the most. Measured: a run with nothing to repair right after
  200,000 rows were rewritten wrote 456 MB (about those rows' pages), and the next run wrote less than 1 MB, as on a
  long-lived database whose rows have been read or vacuumed since they were written. With checksums off and
  `wal_log_hints` off it writes none.
- **With the app stopped** (step 4): a promoted field that changes type has its index dropped there and then, which
  needs `samples` to itself for a moment. It gives up after 2 s waiting for a lock; nothing has changed then: run step
  4 again.
- **Followers:** a primary's repair is in the feed its followers read, as any edit is: each follower fetches the
  changed samples and field types at its next sync.

Before the upgrade, this read-only query lists what it will do: each field it changes or leaves, with how many rows it
rewrites and the kinds of value the field holds. Run it in `psql` against the database (step 2's backup is a good
place):

```sql
-- What migration 0046 will do: each field it changes or leaves. Read-only.
WITH fields AS (
    SELECT f.dataset_id, f.field_name, f.field_type, m.dataset_id IS NOT NULL AS mirrored,
           CASE WHEN m.dataset_id IS NOT NULL THEN substr(f.field_name, 8) ELSE f.field_name END AS field_key
    FROM dataset_fields f
    JOIN datasets d ON d.id = f.dataset_id AND NOT d.deleting
    LEFT JOIN mirrors m ON m.dataset_id = f.dataset_id
    WHERE CASE WHEN m.dataset_id IS NOT NULL THEN f.origin = 'local' AND f.field_name LIKE '@local.%'
               ELSE f.origin = 'metadata' AND f.field_name NOT LIKE '@local.%'
                    AND f.field_name <> ALL (ARRAY['__classification_fields__', '__cuboid_fields__',
                        '__detection_fields__', '__heatmap_fields__', '__keypoint_fields__', '__mask_overlay_fields__',
                        '__polyline_fields__', '__probability_fields__', 'created_at', 'dataset_id', 'detections.label',
                        'filepath', 'ground_truth.label', 'id', 'last_modified_at', 'media_type', 'polygons.label',
                        'predictions.label', 'segmentation.labels', 'tags']) END
), stored AS (
    SELECT fl.dataset_id, fl.field_name, fl.field_type,
           (CASE WHEN fl.mirrored THEN s.local_metadata ELSE s.metadata END) -> fl.field_key AS value
    FROM fields fl JOIN samples s ON s.dataset_id = fl.dataset_id
), judged AS (
    SELECT dataset_id, field_name, field_type, kind,
           CASE WHEN kind = 'number out of range' THEN FALSE
                WHEN field_type = 'unknown' THEN TRUE
                WHEN field_type = 'string' THEN kind IN ('string', 'datetime', 'number', 'boolean')
                ELSE kind = field_type END AS fits,
           CASE WHEN field_type = 'boolean' THEN text IN ('true', 'false')
                WHEN field_type <> 'number' OR kind <> 'string' THEN FALSE
                WHEN text !~ '^-?(0|[1-9][0-9]*)(\.[0-9]+)?$' THEN FALSE
                WHEN pg_input_is_valid(text, 'float8') THEN TRUE
                ELSE strpos(text, '.') > 0 AND abs(text::NUMERIC) < 1 END AS converts
    FROM (SELECT dataset_id, field_name, field_type,
                 CASE jsonb_typeof(value)
                     WHEN 'number' THEN CASE WHEN abs(value::NUMERIC) < 1e308
                                                  OR pg_input_is_valid(value::NUMERIC::TEXT, 'float8')
                                             THEN 'number' ELSE 'number out of range' END
                     WHEN 'boolean' THEN 'boolean'
                     WHEN 'string' THEN CASE WHEN metadata_instant_v1(value #>> '{}') BETWEEN
                                                  '0001-01-01 00:00:00+00' AND '9999-12-31 23:59:59.999999+00'
                                             THEN 'datetime' ELSE 'string' END
                     WHEN 'array' THEN 'list'
                     WHEN 'object' THEN 'object'
                 END AS kind,
                 CASE WHEN jsonb_typeof(value) = 'string' THEN value #>> '{}' END AS text
          FROM stored WHERE jsonb_typeof(value) <> 'null') v
), counted AS (
    SELECT dataset_id, field_name, field_type,
           count(*) FILTER (WHERE NOT fits AND converts) AS converting,
           count(*) FILTER (WHERE NOT fits AND NOT converts) AS refused,
           array_agg(DISTINCT kind ORDER BY kind) AS kinds
    FROM judged GROUP BY dataset_id, field_name, field_type
)
SELECT dataset_id, field_name, field_type,
       CASE WHEN field_type <> 'unknown' AND refused = 0 THEN 'stays ' || field_type
            WHEN kinds <@ ARRAY['list'] THEN 'becomes list'
            WHEN kinds <@ ARRAY['object'] THEN 'becomes object'
            WHEN kinds <@ ARRAY['boolean', 'datetime', 'number', 'string'] THEN
                'becomes ' || CASE WHEN cardinality(kinds) = 1 THEN kinds[1] ELSE 'string' END
            ELSE 'left as it is' END AS repair,
       CASE WHEN field_type <> 'unknown' AND refused = 0 THEN converting ELSE 0 END AS rows_rewritten,
       kinds
FROM counted
WHERE converting > 0 OR refused > 0 OR field_type = 'unknown'
ORDER BY dataset_id, field_name;
```

A row is a field: `stays number` with its rows rewritten (a row holding two such fields is rewritten once, so the
upgrade's own total can be lower), `becomes string`, or `left as it is`. No row: nothing to do.

To find the values a field holds of another sort than the one it should hold, before or after the upgrade (the
`"CC BY 2.0"` that will make a number field a text field, or what a field the upgrade left holds), this read-only query
lists each sample that holds one, by id and filepath. It reads a value as the repair does: a datetime is a text the
datetime rule reads as an instant within years 1 to 9999, a number no 64-bit float holds is of no sort, and a mirror's
own field is named with its `@local.` prefix. Set the dataset's id, the field and the sort (`number`, `string`,
`boolean`, `datetime`, `list` or `object`) first:

```sql
\set dataset 3
\set field 'license'
\set sort 'number'
-- Each sample of the dataset whose value of the field is not of that sort. Read-only.
SELECT s.id, s.filepath, v.value
FROM samples s
CROSS JOIN LATERAL (SELECT CASE WHEN starts_with(:'field', '@local.') THEN s.local_metadata -> substr(:'field', 8)
                                ELSE s.metadata -> :'field' END AS value) v
WHERE s.dataset_id = :dataset
  AND jsonb_typeof(v.value) <> 'null'
  AND NOT COALESCE(CASE jsonb_typeof(v.value)
      WHEN 'number' THEN :'sort' IN ('number', 'string')
                         AND (abs(v.value::NUMERIC) < 1e308 OR pg_input_is_valid(v.value::NUMERIC::TEXT, 'float8'))
      WHEN 'string' THEN :'sort' = 'string'
                         OR (:'sort' = 'datetime'
                             AND COALESCE(metadata_instant_v1(v.value #>> '{}') BETWEEN
                                 '0001-01-01 00:00:00+00' AND '9999-12-31 23:59:59.999999+00', FALSE))
      WHEN 'boolean' THEN :'sort' IN ('boolean', 'string')
      WHEN 'array' THEN :'sort' = 'list'
      WHEN 'object' THEN :'sort' = 'object'
  END, FALSE)
ORDER BY s.id;
```

Fix them in the app or with the SDK (`set_values_per_sample`), or clear them, then change the field's type: a type
change converts what converts and refuses what does not ([SDK.md](SDK.md#a-value-must-fit-its-fields-type)).

## An object's image by its id alone (migration 0050)

Migration `0050_object_image_by_id.sql` changes the key that ties an object to its image (`samples_parent_fkey`): it
names the image by its id, where it named the image's dataset beside it. The changelog says what is quicker for it. It
writes no row, so followers see no change.

- **How long:** nearly all of it is one read of the whole table, for the new index, with the table locked. So reckon the
  size of `samples` (`SELECT pg_size_pretty(pg_table_size('samples'))`) divided by what your disk reads in a second.
  Measured on a local NVMe disk, with nothing of the table in memory: 1.5 seconds for 520,000 samples in 0.79 GB, and
  7.8 seconds for 4.55 million in 6.94 GB. Reckoned from those sizes and not measured: a volume that reads 125 MB a
  second takes about 7 and about 60 seconds for the same two.
- **Disk:** the new index has an entry for each object that has an image. It takes the place of the old key's
  (`idx_samples_dataset_parent`), which had one for each sample and goes once the migration has finished, so both are
  on the disk for a moment. At the two sizes above the new one had 6.4 and 9.0 MB, and the old one 7.4 and 36.8 MB.
- **With the app stopped** (step 4), as every upgrade has it. Left running, every read and write of samples would wait
  as long as the migration takes, and then go on (1.2 and 7.3 seconds at the most in the two runs above). The migration
  gives up after 2 s if a long read holds the table; nothing has changed then: run step 4 again. The same after an
  interruption, which leaves nothing half done. On a database that has it, running it again changes nothing.
- **What the key no longer refuses.** Every ordinary write goes through the triggers on `samples`, which give an object
  an image of its own dataset or none, as before. But with those triggers switched off by hand (a backfill in `psql`),
  the key used to refuse an object whose image is of another dataset, and now it only refuses an image that does not
  exist. Deleting such an image, or its dataset, would delete the object of the other dataset with it. So would it a
  sample that is no object but was given an image, of any dataset now. And an image with objects that is moved to
  another dataset by hand, which was refused, now goes, and leaves its objects without an image. Nothing in Freedom
  Ridge switches the triggers off or moves a sample.

**After any work with the triggers off**, count the samples whose column names a sample of another dataset, or one that
is no image, or that are no objects themselves. It reads samples and changes nothing, and 0 is right:

```sql
SELECT count(*) FROM samples object JOIN samples image ON image.id = object.parent_id
WHERE image.dataset_id IS DISTINCT FROM object.dataset_id OR image.media_type = 'object'
   OR object.media_type <> 'object';
```

Where it finds some, this has the triggers (on again) give each the image its `metadata.parent_id` names in its own
dataset, or none:

```sql
UPDATE samples object SET parent_id = NULL FROM samples image
WHERE image.id = object.parent_id
  AND (image.dataset_id IS DISTINCT FROM object.dataset_id OR image.media_type = 'object'
       OR object.media_type <> 'object');
```

## A new dataset's vectors missed (2.9.0 to 3.6.0)

In the instant a dataset is created, a database connection of the server can, very rarely, keep a list of the vector
table's partitions without the new one. What goes through that connection then misses the new dataset's vectors,
often without an error (3.6.0's known limits in the [CHANGELOG](../CHANGELOG.md) say what people see). Other datasets
are not affected. It ends when another dataset is created or the connection is closed, so restarting the server's
processes after creating a dataset ends it for certain (a server that begins to follow a dataset creates one too):

```bash
docker compose -f docker-compose.prod.yml restart backend job-runner worker
```

These four counts find what it may have left behind. They only read, and all four should be 0. Only the last can be
above 0 for some minutes with nothing wrong, after a dataset was deleted (longer while a backup runs): the server
removes the deleted dataset's partition by itself. The counts can't show an answer that was empty, or places of a map
that were never stored (fit the map again, or upload its places again).

```bash
docker compose -f docker-compose.prod.yml exec -T db psql -U freedomridge -d freedomridge <<'SQL'
SELECT 'vectors without a sample', count(*) FROM embeddings e
 WHERE NOT EXISTS (SELECT 1 FROM samples s WHERE s.id = e.sample_id);
SELECT 'vectors of another dataset than their sample', count(*) FROM embeddings e
  JOIN samples s ON s.id = e.sample_id WHERE s.dataset_id IS DISTINCT FROM e.dataset_id;
SELECT 'places without a sample', count(*) FROM embedding_coordinates c
 WHERE NOT EXISTS (SELECT 1 FROM samples s WHERE s.id = c.sample_id);
SELECT 'partitions without a dataset', count(*) FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
 WHERE i.inhparent = 'embeddings'::regclass
   AND NOT EXISTS (SELECT 1 FROM datasets d WHERE 'embeddings_d' || d.id = c.relname);
SQL
```

If the first count isn't 0, remove those vectors after the restart; their samples are gone already:

```bash
docker compose -f docker-compose.prod.yml exec -T db psql -U freedomridge -d freedomridge \
  -c 'DELETE FROM embeddings e WHERE NOT EXISTS (SELECT 1 FROM samples s WHERE s.id = e.sample_id)'
```

This fault can't bring about the second and third as far as we know: if one of them isn't 0, please open an issue.

A server that follows another one can lose vectors by it, if the *primary* answered through such a connection. To find
out, run `SELECT field_name, count(*) FROM embeddings WHERE dataset_id = <the dataset's id there> GROUP BY 1;` in
`psql` on both. If the mirror has fewer when it is up to date, restart the primary's processes as above. Then have the
dataset copied again, on the primary under **Settings → Followers**:

1. Note the dataset's options for that follower (tags, views, **Serve images**), and choose **Stop following** beside
   the dataset.
2. When the mirror is marked **no longer following**, choose the dataset under **Follow a dataset…**, then **Follow**,
   and set the options again: they start at their defaults.

The copy goes into the same mirror and reads every vector again; what was added on the mirror's side stays
([Followers](FOLLOWERS.md#when-it-stops)).

## The media cache's damaged files (3.1.0)

Before 3.1.0 a file in the server's media cache could be saved empty, or cut off at a whole number of MiB, when a
browser left in the middle of the image ([CHANGELOG](../CHANGELOG.md), Fixed). There is nothing for an operator to do:
nobody searches the cache or deletes anything by hand. An empty file is read again from storage on its first request
and replaced by the whole one; a file whose size is a whole number of MiB is checked against storage's length (a
one-byte read) before it is served or made into a thumbnail, and read again when the two differ. Where storage does not
answer that question, the file is served as before and nothing made from it is kept. A browser that already holds a
bad answer keeps it for up to an hour; a reload mends it. A mirror checks its copies of its primary's files the same
way, asking the primary; a mirror upgraded before its primary keeps a short file the two agree on until the primary is
upgraded too.

## Upgrading to 2.11.0

Two of its migrations need the app stopped, and its datetime indexes are rebuilt in the background afterwards.

### Objects and their images: two migrations with the app stopped

2.11.0's migrations `0029_object_parent_column.sql` and `0030_object_parent_key.sql` give every object sample its
image in a column of its own, and a key that deletes an image's objects with it. Like `0021`, each refuses to run
while anything else is connected to the database and names what is: step 4 stops the app, and both run in that one
stop.

- **How long:** `0029` links about 13,000 objects a second (3.2 million in 4 minutes, measured) and indexes them
  again (7 s for 3.2 million); other samples cost about 0.6 s a million. `0030` checks every object's image
  in one pass: 2.3 s for 3.2 million objects among 4 million samples.
- **Disk:** `0029` rewrites every object's row, so it checks the free disk first and says how much it needs (about the
  objects' share of the table and its indexes, plus WAL). The key `0030` adds takes no space.
- **What they delete:** `0029` deletes the object samples whose image no longer exists (their `metadata.parent_id` is
  an id no sample has, in any dataset), and `0030` any object whose image was deleted between the two. Each prints,
  per dataset, how many. A follower's mirrors keep theirs until their primary deletes them.
- **If it stops:** a failure or an interruption rolls back that migration, and it runs again from the start.
- **After:** run `VACUUM (ANALYZE) samples;` in psql once the app is up: every object `0029` linked leaves an old row
  version behind until then.
- **From then on, deleting an image deletes its objects**, in psql too. A script that deletes images and keeps their
  objects must clear the objects' `metadata.parent_id` first ([Object view](OBJECT_PATCH_VIEW.md)).

### Dates and times: indexes rebuilt after the upgrade

Dates and times in metadata compare as moments from 2.11.0 (the changelog says what changes for a filter).

- **Datetime indexes are rebuilt after the upgrade.** The migration `0032_datetime_index_rebuilds.sql` marks every
  datetime field that had an index as not indexed and queues its rebuild; it builds and drops nothing itself.
  The app rebuilds each on the field's moment in the background, under the same index name, smallest dataset
  first, one index build at a time on the server, a field rebuild before any vector rebuild (two
  `CREATE INDEX CONCURRENTLY` builds wait for each other's snapshots even on different tables, so the second would
  only wait, and could run out its budget). A build someone starts meanwhile waits for its turn, unstarted, shown
  as waiting in Background jobs; creating an array field is refused (409) until no index build runs.
- **Meanwhile** results stay correct. Only filters, sorts and bounds on those fields are slower, since each
  sample's value is read without an index.
- **How long:** each rebuild reads the whole `samples` table, as the field's first indexing did, and takes
  somewhat longer. To estimate before upgrading, multiply the number of indexed datetime fields (`SELECT
  dataset_id, field_name FROM dataset_fields WHERE is_promoted AND field_type = 'datetime'`) by the time of a
  recent field index build in Background jobs.
- **Progress:** Dataset Settings → Indexes shows **Rebuilding** until a field is done (click it to build that
  field now), the dataset's index review lists the fields being rebuilt, and Background jobs shows each build. A
  field whose rebuild waits shows **Waiting** with the reason: another index build running, or an unfinished
  rename, clone or clear on its dataset (a stopped one too), whose fields are rebuilt once that job is resumed and
  done, or discarded.
- **If a rebuild fails** it is tried again a day later. Cancelling one stops it for good: index the field again
  from the Indexes tab.
- **Upgrading from before 2.9.0 straight to 2.11.0:** the datetime rebuilds go first; the vector rebuilds start
  when they are done.
- **Followers:** upgrade them soon after their primary. A shared view, and a relayed patch search, is evaluated
  by the server that runs it, so until both sides run 2.11.0 the same filter on a datetime field whose values
  carry offsets or mixed spellings can count differently on each, and a filter on `last_modified_at` (filterable
  from 2.11.0) matches nothing on the side still on 2.10.x. Nothing breaks, and the answers agree once both are
  upgraded. A follower's indexes are its own: its migration queues the rebuilds of its own indexed datetime
  fields, which it runs as a primary does.

## Upgrading across 2.9.0

2.9.0's migration `0021_embeddings_partitioned.sql` copies every vector into a table with one partition per
dataset. Nothing else may write meanwhile, so it refuses to run while anything else is connected to the
database, and names what is. Step 4 stops the backend, the job runner, the `worker` and `backup` services and
the frontend, which is every service of `docker-compose.prod.yml` but the database and nginx; stop anything else
that connects too (a compute worker on another machine, a script, a `psql` session). A backup's dump started
first makes the migration refuse to start, and one started during the copy waits for it and then fails (its
snapshot is older than the new tables) until its next run. The launcher (`npx freedomridge`) stops the app itself
before it migrates. In a development checkout, stop the backend, the job runner and any workers.

- **How long:** about a minute per million vectors (9.4 minutes for 9.7 million, measured), then the app
  starts. `apply_migrations.sh` prints the estimate and each dataset's progress.
- **Disk:** about the size of the vectors and their plain indexes, plus `max_wal_size` and a quarter again. The
  migration checks first and says how much it needs.
- **If it stops:** a failure or an interruption (over ssh, run it in tmux) rolls it back, and it runs again
  from the start. If the database server itself crashes or is killed during the copy, the rollback still
  happens, but PostgreSQL leaves the partial copy's files on disk: up to the size of the vectors copied so far,
  which `pg_database_size` shows and which the next attempt needs room beside. Only dropping that database frees
  them. With room for a second copy, restore the backup from step 2 into a new database, switch to it, then drop
  the old one. Without it, first check that the step-2 backup is complete and stored off this disk, then drop the
  database and restore it.
- **After:** the vector indexes are built again in the background, one per dataset and field, smallest
  dataset first (Background jobs shows them). A dataset's similarity searches are exact until its index is
  built, and slower: on 3.7 million 1,024-dimension vectors, measured, 8 s warm, up to 90 s cold, and 20 to 30 s
  while another index builds. A large dataset's fields come last and one at a time: on 3.7 million vectors, the
  512-dimension field took 40 minutes to 2 hours and the 1,024-dimension one 1.5 to 4 hours after it, depending on
  `maintenance_work_mem`. So its searches can be slow for 2 to 6 hours, and a guest's search there can hit its
  30 s limit meanwhile. A build that fails three times stays failed on Background jobs;
  build it again with `dataset.build_ann_index(field)` in the SDK.

## Going back

Stop the services and restore the backup from step 2 into an empty database
([restore procedure](BACKUP_AND_MIGRATION.md)). Then check out the previous tag, build and start.
Don't run an older version against the upgraded database: its migration runner and
`/api/health` refuse a database that records migrations the code doesn't have. From 3.x back to 2.14.0
the same holds: once 3.x's runner has recorded its baseline, 2.14.0 reports the database as not created
from `schema.sql`, so going back is restoring the backup there too.

A release up to 3.4.0 doesn't know the samples a newer one found for a bulk edit or delete (by a filter that looks at an
image's objects, say, or at an object's image). Left unfinished to such a release, the job asks its filter again in each
step, and may leave out samples it had found or change others: discard it in Job history and ask for it again.

## A development checkout

```bash
git pull --ff-only
uv sync --extra cuda          # or --extra cpu
# Region boundaries, for filters by place: a 41 MB download, made once. A backend that was running
# during it loads them once restarted.
python -m backend.regions fetch
cd frontend && npm ci && cd ..
# When the pull brought new backend/db/migrations (the Quick Start's database container), with the
# backend, the job runner and the frontend stopped:
FRIDGE_DB_CONTAINER=freedomridge-db ./scripts/apply_migrations.sh
```

Then start the backend, the job runner and the frontend again. How the dependency versions themselves are
chosen and updated: [Updating dependencies](DEPENDENCIES.md).
