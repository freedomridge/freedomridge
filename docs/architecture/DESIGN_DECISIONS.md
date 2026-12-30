# Freedom Ridge Design Decisions

Decisions made during development, with reasoning. Reference this before proposing changes.

## Core Principle: SDK First

The Python SDK is a primary product, not an afterthought. Every feature must have SDK methods. If a bulk operation is too slow through the SDK, the SDK is broken and must be fixed — never bypass it with raw SQL or direct database access. Integration scripts, migration tools, and user workflows all go through the SDK.

## Data Model

### Array Fields as Real Columns, Not JSONB
**Decision:** Tag-like array fields (tags, inferred_tags, etc.) are stored as native PostgreSQL `TEXT[]` columns with GIN indexes, NOT inside the JSONB `metadata` column.

**Why:** Native arrays avoid repeated JSON extraction and support PostgreSQL array operators directly. Appropriate GIN indexes accelerate containment and overlap filters.

**How:** `sample_array_columns` registry tracks which TEXT[] columns exist. New columns added via `ALTER TABLE ADD COLUMN ... DEFAULT '{}'` (instant in PostgreSQL 11+). `CREATE INDEX CONCURRENTLY` for GIN index.

**Constraint:** Max 20 array columns. Column names validated with `^[a-z][a-z0-9_]{0,62}$` regex + reserved name blocklist.

### Metadata in JSONB for Flexible Key-Value Data
**Decision:** Non-array metadata stays in JSONB. Array fields get promoted to real columns.

**Why:** JSONB is flexible (any field, any type, no migrations) but slow for indexed operations. The hybrid approach: JSONB for flexibility, real columns for performance-critical array fields.

### Hashes in Separate Table
**Decision:** Image hashes stored in `sample_hashes` table with `bit varying` column, not in metadata.

**Why:** Hamming distance queries require bitwise XOR operations (`bit_count(h1 # h2)`) which can't be done on JSONB values. Separate table allows proper bit indexing.

## Query Architecture

### Slim Mode for SDK
**Decision:** `/samples/query` accepts `slim=true` for SDK bulk operations. Only fetches requested columns, skips Pydantic validation, skips COUNT(*).

**Why:** The UI needs full sample data, while SDK bulk operations often need only a few fields. Selecting those columns reduces database reads, serialization and transfer work.

**Safety:** UI never sends `slim`. Both paths return `{items, total}`. Frontend is completely unaffected.

### Prepared Statement Loops for Bulk Lookups
**Decision:** `/samples/lookup` uses server-side prepared statement loops instead of `= ANY($1::text[])`.

**Why:** A large `ANY()` expression can lead the planner to choose a sequential scan. Individual prepared lookups keep each request selective and allow reuse of the lookup plan.

### Grid-Stratified Sampling for Embeddings
**Decision:** The embeddings panel uses a 200x200 grid with adaptive `per_cell` (max_points / occupied_cells), not random sampling.

**Why:** Random sampling over-represents dense clusters and misses sparse outlier regions. Grid stratification ensures spatial coverage — every occupied area of the embedding space gets represented.

### Scatter Coordinates Live in Two Places — the Database Keeps Them Equal
**Decision:** `embedding_viz_rank` (narrow: sample, rank, x, y) is the scatter's read table; `embeddings.x/y`
is what lookup, lasso and the `embedding_polygon` filter read. A statement-level trigger on `embeddings`
mirrors every x/y change into the rank table in the same transaction, so the two can never
disagree at a commit boundary. Coordinate writers do NOT have to remember a refresh call.

**Why:** The rank table exists because the even-coverage sample must be an index range scan, not a window
sort over the wide `embeddings` heap. Keeping it in sync by convention failed: three
writers rewrote `embeddings.x/y`, the separate re-rank call crashed, and the production CLIP scatter drew
July's layout while every lasso was evaluated against August's (100% mismatch, no error).

**Staleness:** only the even-coverage ORDER can go stale (a re-projection moves points between grid cells).
`embedding_viz_meta.rank_stale` marks it; `/embeddings/query` reports it; the UI shows "coverage stale";
a full `recompute_viz_rank(dataset, field, TRUE)` clears it. Coordinates themselves are always current.

### A Map's 3D Layout Is a Second Layout of the Same Points
**Decision:** A map may have a 3D layout beside its 2D one. A point's 3D place is three nullable columns
(`x3, y3, z3`) beside its `x, y`, in `embedding_coordinates` and in its copy for reading, `embedding_viz_rank`; the
layout has an id of its own, `embedding_layouts.layout3_id`. It is fitted from the same vectors with the same
settings, on its own: it is not the 2D layout with a depth added, and making or remaking either layout leaves the
other where it was (their ids change apart). A point is on a map by its 2D place, so a 3D place is only ever given to
a point that has one (`POST /embeddings/coordinates3` counts the samples it leaves out), and a point may have no 3D
place: the map had none when it arrived. A patch map has one too: a patch scale's 3D layout is one for all its
tiles, each tile's places stored under that tile's field name, with the one id on the scale's row (so a first layout
stored tile by tile is one layout, and a whole tile deleted gives the scale a new id while another tile still has
places). The SDK makes it; the server's own fit is for whole-image maps.

**Why its own fit:** three dimensions fitted on their own keep more of each point's true neighbours near it than the
2D layout does, and use the depth; a 3D layout grown from the 2D one keeps about as many but stays flatter. The two
views are also used apart, so neither should move because the other was laid out again.

**Why beside the 2D place, in both tables:** the scatter reads a map from `embedding_viz_rank` alone, in rank order.
With the 3D places in the same rows, a 3D answer is that one read with three more columns (`include_3d` on
`/embeddings/query`); read from `embedding_coordinates` by a join, it took several times as long on a map of a million
points. The trigger that keeps a rank row's `x, y` equal to the point's keeps its `x3, y3, z3` equal too, and a write
of 3D places alone moves no point between grid cells, so it does not mark the ranks stale.

**One sample for both views:** the points of an answer are chosen by the 2D ranks whether or not their 3D places are
asked for. The same points are then drawn in 2D and in 3D, so switching between the views moves points instead of
exchanging them. A point with no 3D place comes with none: a 3D drawing leaves it out and says how many it left out.

**What a 3D place lives and dies with:** its point. Deleting the sample, or the point (its vector changed, so it is
placed again on the 2D map), takes the 3D place with it. A point placed on the map by the server (a new sample,
or one placed again) gets its 3D place in the same write, from its nearest mapped neighbours that have one, by the
rule of the 2D placement; with no such neighbour it has none until the 3D layout is made again. Deleting a whole
field's vectors leaves the map no 3D layout (`layout3_id` null); deleting one tile's leaves its patch scale a new
3D layout while another tile still has places, and none when no place is left. `layout3_id` otherwise changes when 3D places that existed are replaced, and when
places are given on a map where no point has one: that is asked of the points, not of the id, which the map still
carries after every place was lost (its vectors replaced). A layout is of every point on the map or of none, so the
server's own fit takes no limit on how many it fits.

### A Dataset Says Which Layouts Its Maps Have, and a 3D-Only Map Is Seen Flat
**Decision:** `datasets.map_dims` is `2d`, `3d` or `both`: which layouts the maps of the dataset's embedding fields
have. It decides what the next fit of each map stores, and changing it writes nothing else. Under `3d` only the 3D
layout is fitted, and the map is a **flat map**: each point's `x, y` are its 3D place seen from the layout's widest
side. The map's row of `embedding_layouts` marks it with nine numbers, `flat_projection`: the middle `m` of the 3D
places and two directions `u`, `v` of length one at right angles, with `x = (p - m) . u` and `y = (p - m) . v`. Null:
the map's 2D places are a layout of their own.

**Why a flat map keeps `x, y`:** a point is on a map by its 2D place, and the ranks, the scatter's sample, lassos,
the placement's hold and a mirror all read `x, y`. A map with only 3D places would need a second way through each
of them. Seen flat, a 3D-only map is an ordinary map to every reader, and a reader that wants to say what the 2D
view is can: the map's answer has `flat`, the dataset's `flat_maps`.

**One function, inside the statement that writes:** `flat_place(x3, y3, z3, projection)` in SQL derives the flat
place. Every statement that writes a point of a flat map calls it there, reading the nine numbers from
`embedding_layouts` in that statement (or taking the ones the request brings), and writes `x, y` and the 3D place
together or neither. So a view cannot be mixed from two projections by a write that looked one up before another
write changed it, and "is this row the view of its own 3D place" is plain equality: the row's `x, y` came from the
same function with the same numbers.

**The nine numbers are the fit's:** the SDK computes them once from the whole fit (the middle, and the two directions
of greatest spread, each with its component largest in size positive, so the same layout gives the same view) and
sends them with every upload; the server checks them (`fridge.flat_view`, one function for both). An upload without
them keeps the map's own view, or on an empty map computes one from the places it brings.

**A fit names the setting it started with, and ends with one call:** a fit takes minutes to hours, and the setting
may change meanwhile. Every upload of a fit carries the setting it read before it read a vector, and the server
refuses one that names another setting than the dataset has now (409), so two halves of a map are never stored under
two settings. The fit's last call, `POST /embeddings/layout-complete`, then drops what the setting does not keep,
and ranks the map: under `2d` the map's 3D layout, under `3d` the rows that are not the view of their own 3D place
(points of an older layout that this fit did not cover). The drop is at the end, so an upload that breaks half way
leaves the old layout whole and running the fit again repairs it; and it is a transaction of its own before the
rank, so a rank that fails does not undo it.

**Why the drop takes the ranks out first:** each cleared row is otherwise copied into its rank row by the trigger
that keeps the two equal. Measured on a map of 3.7 million points, before this was built: 162 s and 21 GB of
write-ahead log with the ranks in place, 70 s and 4.8 GB with them deleted first. The map is marked as having no
ranks in the same transaction
(`occupied_cells = 0, rank_stale = TRUE`, as a re-fit's publish marks it), so it is drawn from its coordinates until
the rank is made, also when that fails. Where there is nothing to drop, nothing is touched.

**What stays apart for now:** a scheduled re-fit makes a 2D layout and nothing else, so `3d` is refused on a dataset
with a map that is managed or has a re-fit scheduled or queued, no re-fit is scheduled or started on a `3d` dataset
or for a map that is still flat, and a revert that would restore `3d` beside a re-fit keeps the present setting and
says so. A patch scale keeps both layouts whatever the setting, and is never flat. A mirror stores the setting its
primary has, read-only like the dataset's other settings, and does not obey it: its own maps are fitted as before,
and a flat map of its primary arrives as its `x, y`.

### A Selection in 3D Is a Region Cut Out by Lassos
**Decision:** A lasso drawn on the 3D view takes every point the view draws inside its outline, whatever its depth.
One lasso therefore goes through the whole cloud, and a part of it is selected by several: in 3D each further lasso
narrows the selection to what is inside all of them. The filter (`embedding_region_3d`) is the list of those cuts,
each a lasso with the view it was drawn through: the matrix that takes a point's stored 3D place to that view's clip
space, and the outline on a screen from -1 to 1. Nothing of the panel's size or its framing of the layout is in it:
the page multiplies them into the matrix (`regionCut`), so the server tests the stored places themselves.

**Why cuts and not a shape in space:** the product of screen lassos is what was drawn, exactly, and its test is the
drawing's own arithmetic: a point is taken when the view draws it (in front of the camera, between the near and far
planes) inside the outline. The page applies the same test to the points it holds (`insideCuts`), so a lasso shows
what it took at once, and on a sampled scatter the server applies it to every point of the map in one read of the
map's rows, a row going to a cut only when the cuts before took it.

**The same test on both sides, to the same numbers:** inside an outline is what its stroke goes around, however
often (the winding number is not 0), which is how the database's `ST_Contains` reads a ring that crosses itself:
the middle of a star drawn in one stroke is inside, on the page and on the server. `regionCut` keeps the outline to
4 decimals of the screen and the matrix to 9 digits, and the page tests with that cut, so the page, the link and
the server hold the same numbers, and a link holds several lassos. An outline of fewer than three different points
goes around nothing: the page takes it as a click (a Shift+Click that slipped by a pixel), and the server refuses
it (400) rather than hand the database a ring it cannot read.

**Why a new operator:** a server without it answers 400 for it, as for any operator it does not know. Had the cuts
been folded into `embedding_polygon`, an older server would have selected by the 2D map. A NOT around a region
follows the one rule (a row with a place in the 3D layout that the region does not take); there is no excluded
form of its own. It records the 3D layout it was drawn on (`layout3_id`) and is stale once that layout was made
again, as a lasso is for the 2D layout.

### Sample Percentage (Not Fixed Point Count)
**Decision:** Embeddings sampling uses a percentage (5%-100%) not a fixed number.

**Why:** Fixed numbers (50K, 100K) are meaningless without knowing dataset size. 30% of a 60K dataset is 18K. 30% of 2M is 600K. Percentage scales to any dataset.

**Persistence:** Saved per-user per-dataset in localStorage. Only persisted after successful canvas render (prevents crash loops). "All" (100%) is session-only.

## Filter Architecture

### Global Filters vs Staged Filters
- **globalFilters:** View stages — applied to map, embeddings, duplicates panels
- **stagedFilters:** globalFilters + sidebar drafts — applied to the image grid only
- **Clear All:** Only clears view stages, preserves sidebar drafts and selections

### Array Field Filtering
All array fields (tags, inferred_tags, etc.) use identical PostgreSQL array operators:
- `=` → `$N = ANY(field)` (contains value)
- `!=` → `NOT ($N = ANY(field))`
- `in` → `field && $N::text[]` (overlap)
- `not in` → `NOT (field && $N::text[])`

No special-casing per field. The `_get_array_columns_sync()` set determines which fields get array treatment.

## Performance

### PostgreSQL Tuning
Default PostgreSQL is catastrophically slow for 1M+ row datasets. Critical settings:
- `shared_buffers`: 25% of RAM (8GB for 32GB machine)
- `work_mem`: RAM/256 (128MB for 32GB) — prevents GROUP BY/sort spill to disk
- `effective_cache_size`: 75% of RAM
- `random_page_cost`: 1.1 (data in RAM, prefer index scans)
- `max_parallel_workers_per_gather`: 4

Without tuning: 27s for hash stats. With tuning: 2-3s.

### React Query Caching
- `staleTime: 30_000` for data queries (grid, map, embeddings)
- `staleTime: 60_000` for metadata queries (dataset, schema, fields)
- `refetchOnWindowFocus: false` everywhere
- Exponential retry delay: 1s, 2s, 4s (capped 10s), max 3 retries

### Scatter Rendering
The embeddings panel draws its points with WebGL2 (`frontend/lib/scatter-gl.ts`, no library): positions, colours and one byte of layer bits per point are uploaded when they change, and a pan or zoom frame is one `gl.POINTS` draw call per layer in use (points, grid ticks, patch results, selection). A selection uploads the layer bytes only.

A browser that gives no WebGL2 context (Chrome on a machine with no usable graphics card), or loses it, gets the earlier Canvas 2D drawing: color-bucketed coordinate arrays and one `fillRect` per point. Both drawings read the same layer bytes (`scatterLayers`), and `frontend/e2e/embeddings-drawing.spec.ts` reads the picture of each.

The WebGL points have hard edges. Canvas 2D blends a point's edge into the pixels next to it, so the fallback looks a little softer and, zoomed all the way out, a little more filled. The difference is kept on purpose: the crisp points were preferred to softening them in the shader.

**The 3D view** (a map's 3D layout, "A Map's 3D Layout Is a Second Layout of the Same Points") is drawn by the same
drawer on the same canvas: the positions, colours and layer bytes on the GPU are the 2D view's, and the points' 3D
places are three more columns, uploaded the first time 3D is chosen. The points go through a camera
(`frontend/lib/scatter-camera.ts`, plain arithmetic with unit tests). Its scene is measured in the 2D drawing's
pixels at zoom 1, so a head-on camera can be put exactly where the 2D view has the map (`flatCamera`): switching
views flies the points between their flat and their 3D places and the camera between the two views, and the map
never jumps. The price of that measure is that a panel of another size has the layout elsewhere and of another
size, so the 3D cameras are converted when the panel changes size (`cameraForSize`): the camera keeps looking at the
same place of the layout from the same share of the distance that shows all of it. Zooming and turning go around the place under the pointer, taken at the depth of the nearest point
drawn there (`depthUnder`, one pass over the points when a turn or a zoom begins, not a read of the picture), so one
can go into a part of the cloud. The drawer shifts the camera's clip space to its own viewport, so a point is drawn at
the canvas pixel that arithmetic gives: `frontend/e2e/embeddings-3d.spec.ts` checks the picture against it, and a
selection drawn on the 3D view can be tested against the same numbers. There is no Canvas 2D fallback for 3D: without
WebGL2 the 3D view cannot be chosen, and the switch says why.

### Scatter Data
The scatter's points travel and are held as columns, never as an object a point. `POST /embeddings/query?format=bin` answers with a small JSON header and one typed column after another: sample ids, x, y, and, when the map is coloured by a field, that field's values (`_embeddings_binary_response`). The values are an index for each point into the header's list of the different values, each exactly as the JSON answer gives it; or, for a field the panel asks as numbers (`value_numbers`) whose every value is a number for certain, one float64 a point. One text that JavaScript and Python might read differently sends the whole column as the list again, so the panel's own rule for what counts as a number decides, as it does for a JSON answer. More than one include field answers JSON. A patch map answers in columns when its tiles are asked for as one (`tile_column=true`: each point's tile as an index into the header's `tiles`), and JSON otherwise, as a page loaded before that column existed expects.

The panel reads the columns as typed arrays over the answer's bytes (`parseEmbeddingsBinary`) and keeps them (`frontend/lib/scatter-points.ts`); a JSON answer's rows and the points looked up for a selection become the same columns. The legend and each point's colour come from the columns by one rule (`colourStats`, `valueColours`), and `frontend/tests/scatter-points.test.cjs` holds that rule to what the panel did while it kept an object a point. At a few million points the objects were the page's memory, and a JSON answer of several hundred MB is written out by the server in one stretch during which the worker answers nothing, its health check included: past five seconds the server replaces the worker and the request is lost.

The map and its colours are two requests. Reading a value from every sample takes the server several times as long as reading the points, so the panel shows the map as soon as it has it and keeps it on screen, in its plain colour and with a note, while a colour field's values are on their way.

## Versioning

### What Versioning Tracks
- Sample metadata (md5 hash)
- Sample tags
- Image hashes (md5 of concatenated hash values)
- Dynamic array fields (via `array_fields_snapshot` JSONB column)
- NOT: embeddings (recomputable, not user data)

### Crash-Safe Sample Percentage
The embeddings panel persists the sample percentage to localStorage only after the canvas renders successfully. If a percentage crashes the browser, the previous safe value remains.

## SDK Design

### iter_samples Behavior
- Default batch_size: 1000 (was 100)
- First batch: gets COUNT for progress bar
- Subsequent batches: `skip_count=True` (no redundant COUNT)
- With `selected_fields`: uses slim mode (17x faster)
- End of data detected by `len(items) < batch_size`

### Sample Field Routing
- Core fields (id, filepath, tags, metadata, etc.): direct attributes
- Known array fields: `sample.array_fields` dict
- Everything else: `sample.metadata` dict
- `__setattr__` routes based on `Sample._known_array_fields` class set
- `__getattr__` checks array_fields first, then metadata
