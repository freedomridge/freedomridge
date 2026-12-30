# Changelog

Freedom Ridge has one version for the server, the web app and the Python SDK (the `VERSION`
file), following [Semantic Versioning](https://semver.org). A release lists **upgrade notes** when
it needs more than the standard steps in [Upgrading](docs/UPGRADING.md).

## 3.6.0 (2026-12-30)

Each dataset now says which layouts its maps have: 2D only, 3D only, or 2D and 3D, and every fit follows that. The
embeddings panel's colour legend folds away. A map's 3D layout is stored quickly whatever the database knows of the map.
The sidebar's lists no longer lack values that were just uploaded, edited in, or brought by a sync. The backup service
no longer makes a second dump right after an upgrade. One quick migration, `0051`, and nginx is to be recreated (Upgrade
notes). One fault of every release since 2.9.0 is described under "Known limits", with a way out: the vectors of a
dataset just created can, very rarely, be missed until a restart.

### Upgrade notes

- **A dataset now says which layouts its maps have** (`map_dims`: `2d` 2D only, `3d` 3D only, or `both` 2D and 3D), by
  migration `0051_map_dims.sql`; apply it with `scripts/apply_migrations.sh` as usual. It adds a column to each of two
  small tables, which takes a moment; where a long job holds either of them just then, it gives up after two seconds
  with nothing changed: run it again. A dataset that is there gets `both` where one of its maps has a 3D layout, else
  `2d`; a new dataset starts with `2d`. Nothing is fitted or removed by the upgrade: a `both` dataset may hold maps
  that have no 3D layout yet, and each gets one at its next fit.
- **`compute_visualization()` follows the setting.** On a dataset set to `both` it makes two fits where it made one,
  so a script that runs it nightly on a dataset with a 3D layout takes about twice as long; pass `dims=2` or
  `dims=3` to make one layout. `dims=3` on a `2d` dataset, and `dims=2` on a `3d` one, raise `ValueError` with how
  to change the setting.
- **An SDK older than this release against this server** still uploads a 2D layout and ends without the new last
  call: on a `2d` dataset an old 3D layout of that map stays until a fit by this release's SDK or by the server
  removes it, and on a `3d` dataset its 2D layout makes the map an ordinary one with both layouts. A 3D layout it
  uploads in several requests onto a `3d` dataset is seen from the side its first request was widest on. Upgrade
  the SDK with the server.
- **Scheduled re-fits and "3D only" exclude each other for now.** A re-fit makes a 2D layout. `3d` is refused for a
  dataset with a map that has a re-fit scheduled (one that is switched off too: delete the schedule) or queued (let
  it finish, or cancel it), and for one with a map that a re-fit has laid out before, which nothing lifts yet. No
  re-fit is scheduled for a `3d` dataset, or for a map still flat from when its dataset was one (fit it once under
  the present setting first).
- **Recreate nginx: `nginx.conf` has changed.** A fit's last call removes a layout the setting no longer keeps and
  ranks the map. On a map of millions of points that takes minutes (5 to 9 at 3.7 million), and nginx, which gave up
  after ten, now waits for it as long as for a fit on the server. It reads its configuration only when its container
  starts, so after the upgrade run
  `docker compose -f docker-compose.prod.yml up -d --no-deps --force-recreate nginx`.
  Without that, the fit of a very large map can end with a gateway timeout (504). The map is never left half changed
  then: the SDK names the call to repeat (`client.layout_complete(...)`), which is safe to run again.
- **Restarting the `backup` service no longer starts a dump** when a recent one is there (see "Changed"). If a script
  of yours makes a backup that way, have it run
  `docker compose -f docker-compose.prod.yml exec backup backup_loop.sh now` once the server runs this release; for
  the backup before this upgrade, a restart still does it.

### Added

- **A dataset's layouts setting** (`map_dims`): 2D only, 3D only, or 2D and 3D, changed by a manager of the dataset
  (`PATCH /datasets/{id}`, `client.update_dataset(id, map_dims=...)`). It decides what the next fit of each map
  stores; the answer to a change, and the dataset's own answer, list the maps whose next fit removes a layout
  (`will_remove`). Under 3D only just the 3D layout is fitted, and the map's 2D places are that layout seen from its
  widest side, so every 2D reader of the map (the 2D view, lassos, a mirror) goes on working. The setting is
  recorded in a version and put back by a revert, logged for followers, and read-only on a mirror.
- **The SDK and the server's own fit follow the setting**: `compute_visualization(field)` and
  `POST /embeddings/reduce` fit what it says, and a fit ends with `POST /embeddings/layout-complete`
  (`client.layout_complete`), in which the server removes what the setting does not keep and ranks the map. A fit
  whose dataset's setting changed while it ran is refused (409) and stores nothing more.
- **New samples on a 3D-only map** are placed from their nearest mapped neighbours' 3D places, and their 2D place is
  derived from that in the same write.

- **The setting in the app.** Dataset Settings has "Embeddings map layouts" with the three choices; a manager's
  choice is saved at once, each choice says what it does at a map's next fit, and the dialog names the maps whose
  next fit will remove a layout until those fits are made. The embeddings panel offers the fit the setting allows:
  on a 2D-only dataset the 3D view offers no fit and a manager can allow 3D layouts from there; on a 3D-only dataset
  a map is fitted in 3D; under 2D and 3D a field with no map gets both layouts from one click. A 3D-only map opens
  in the 3D view (in 2D where the filter holds a lasso drawn on its 2D view, and without WebGL2), and its 2D view
  is labelled "2D view of the 3D layout".
- **The embeddings panel's colour legend folds away.** The legend lies over the top right corner of the map. Its
  heading, the name of the field the points are coloured by, is now a button: a click folds the legend down to that
  one line and another opens it again. The points keep their colours either way. The choice is remembered in the
  browser, for every dataset, field and view.

### Changed

- **The `backup` service of `docker-compose.prod.yml` doesn't dump again at each start.** Every start of the container
  made a full dump, however recent the last one was, so each upgrade was followed by one that kept the server busy
  (about 45 minutes for 1.2 million vectors on a small server). It now dumps at a start only if no local dump is younger
  than `BACKUP_INTERVAL_SECONDS`, and otherwise when the next one is due. If the newest dump's copy on S3 is missing or
  not whole, it is uploaded first. `backup_loop.sh now`, run in the container, asks for a dump at once
  ([Automated daily backups](docs/BACKUP_AND_MIGRATION.md#automated-daily-backups)). Between two dumps the container
  also stops at once, where Docker had to end it after ten seconds.

### Fixed

- **Storing a map's 3D layout no longer depends on what the database knows of the map.** While PostgreSQL had no
  statistics of a map's field (for about a minute after a field's first map was stored, and for longer where the new
  field was small beside the installation's other maps), each request that stored 3D places read the whole map, or
  read it once for each point it stored. "Make 3D layout" could then end in a server error after two minutes with
  nothing stored, and `compute_visualization(field, dims=3)` could take minutes a batch or stop part way. Each
  point's row is now found by its key: on a map of 20,000 points that has a 3D layout, storing 200 places read
  40,000 of the map's rows before and reads 200 now, with statistics or without. (A request for a map's first 3D
  layout still reads the map once, as it did, to know that it has none.) The known limit of 3.5.0 about this, and
  its `ANALYZE`, are no longer needed.
- **A lasso on the 3D view that takes nothing no longer stays in force.** A lasso drawn beside the points selected
  nothing, as it should, but it was kept as one of the selection's lassos: every lasso after it was narrowed by it
  and selected nothing either, until a Shift+Click, and with nothing selected the panel showed no sign that a lasso
  was still counted. Such a lasso now ends the selection and its lassos, as a Shift+Click does, on whole-image maps
  and patch maps; the next lasso begins anew. On a map that shows a sample of its points the region stays, as
  before: it may hold points that are not drawn, and its chip beside the filters says that it is there. In 3.4.0
  and 3.5.0 a Shift+Click on the 3D view gets out of it.

- **After a sync, a mirror's sidebar lists the values the sync brought.** On a server that follows another one, a sync
  wrote the new samples and left the sidebar's lists of values as they were. A new tag, media type, text or label of a
  box, or a new value of a list field, had no box to tick until the server's next statistics run, and a page opened
  before that run went on without it until it was reloaded. The first list of boxes a mirror got was shown as a plain
  list, without its labels, for as long. The sync now adds the values in the same step as the samples. The samples
  themselves were there all along, and a filter found them. This ends the mirror's part of the known limit of 3.5.0 that
  begins "After new values arrive"; the item below ends its part about uploads and edits. Two things still wait for the
  next statistics run: a value that a sync takes away keeps its box, which finds nothing, and a number's or a date's
  range does not reach to a new lowest or highest value.

- **A field's list of values in the sidebar no longer lacks values that were just uploaded or edited in.** The server
  could count a field while an upload or an edit was still being written, and then say it knew all the field's values
  when it did not. On a new dataset the list was empty: no boxes to tick for the media type, the tags or a list field,
  and boxes drawn as a plain list without their labels. On a dataset that was not new the just added value was missing,
  most often after an upload that updates samples (`on_duplicate="update"`) or an edit of tags. A page opened then
  stayed so until it was reloaded. It lasted until the dataset's next statistics run, some seconds as a rule. No sample
  was hidden and no filter answered wrongly. Now a new dataset's tags, media types and kinds of overlay are right at the
  first upload's end, before any statistics run; and a list that may lack something says so: the sidebar shows a search
  box, which asks the server, until the list is counted.
  This ends the rest of 3.5.0's known limit "After new values arrive, a field can show too few of them in the sidebar
  for a while."; the part about mirrors has an item of its own. Three limits stay:
  - while uploads go on without a pause, a list that has to be counted anew (after an edit of tags, say) shows a search
    box in place of its boxes until they pause. The boxes are back within seconds of the last upload as a rule; on a
    small server, after vectors were uploaded into a large dataset, it can take a minute or two. The list is counted
    again meanwhile, usually within seconds of the edit, and in that same case in a minute or two. Before, it could
    stay uncounted for as long as the uploads went on. Counting beside uploads takes a little of their pace: measured
    on two processors, an upload of objects with vectors into a large dataset (345,600 samples) was about 6 % slower
    (1 to 12 % in three turns) and four uploads at once about 5 % slower; one upload into a new dataset was as fast as
    before;
  - after a delete, the media type and the list fields can still offer a value that no sample has any more, until the
    next statistics run; ticking it finds nothing. On a mirror the same holds for a value the primary took away;
  - a page opened while a list is not complete keeps its search box until it is reloaded or the filter changes.

  A list that is counted for the first time (of a list field just made, or on a mirror) is said to be complete only once
  a statistics run finds a moment in which nothing is being written to the dataset. How it works:
  [Field registry](docs/architecture/FIELD_REGISTRY.md#a-list-is-never-said-complete-while-it-is-not).

- **Embeddings panel, in a narrow panel:** the 3D view's hint line and the SDK lines it shows for a map with no 3D
  layout ran out of the panel at the right (the hint was cut off; an SDK line with a long field name had no place
  to break). Both now wrap inside it.
- **A dump that was cut short no longer stays on the disk.** When the `backup` container was stopped in the middle of a
  dump, its unfinished file (`freedomridge_….sql.gz.partial`, up to the size of a whole dump) was never removed. It is
  removed at the service's next start.

### Known limits

- A sample none of whose neighbours has a 3D place gets no place on a 3D-only map until the map is fitted again.
- A mirror does not obey the copied setting, and 3D layouts do not travel to a mirror yet.
- Patch maps are not touched by the setting: a patch scale keeps the layouts it has.
- **On a dataset with both layouts a scheduled re-fit makes a new 2D layout and leaves the 3D one as it was.** Samples
  that were not on the map yet are missing from the 3D view until its next fit
  (`compute_visualization(field, dims=3)`). This was so in 3.4.0 and 3.5.0 too.
- **The vectors of a dataset that was just created can, very rarely, be missed until a restart.** Every release since
  2.9.0 has this. A database connection that reads the list of the vector table's partitions in the instant a dataset
  is created can keep a list without the new one (a fault of PostgreSQL itself; its bug report #19690 describes the
  same order of events). What goes through that connection is then wrong for the new dataset, and for it alone. An
  upload with vectors is refused with a server error (500), and nothing of it is stored. Or, without an error:
  searches and coverage come back empty, a deleted sample's vector stays behind, and places for a map are answered as
  stored and are not. A mirror that asks for the dataset's vectors just then takes over that there are none, deletes
  those it has, and doesn't get them back by itself. In our tests, on a busy server with a thousand datasets, about 2
  in 100 first uploads were refused when two clients created datasets within milliseconds of each other; with one
  client alone none was in 1,082, and 3 answers in 3,246 were empty. It lasts until another dataset is created or the
  server's processes are restarted. Until it is mended, restart them after creating a dataset. [How, how to find what
  was left behind, and how to repair a mirror](docs/UPGRADING.md#a-new-datasets-vectors-missed-290-to-360).

## 3.5.0 (2026-12-27)

Patch maps can be seen in three dimensions: the SDK makes a patch scale's 3D layout, the embeddings panel shows it, and
a lasso there selects tiles. A bulk edit or delete first finds what its filter matches and then changes those samples,
so its own work no longer adds any or leaves any out; and one whose filter has an empty condition is refused, where a
tag or a set could change every sample. Uploads into a new dataset beside a large one no longer slow down as they go;
reverts and the pages about versions no longer wait on such a dataset; and undoing a revert no longer deletes what was
being uploaded. A lasso on a patch map answers quickly, and a layout of a very large map is made far faster with a
graphics card. One migration, `0050`, and three bulk edits a script may hold that have to be written differently
(Upgrade notes).

### Upgrade notes

- **The key that ties an object to its image changes**, by migration `0050_object_image_by_id.sql`; apply it with
  `scripts/apply_migrations.sh` as usual, with the app stopped. It reads the whole of `samples` once to build an index,
  with the table locked, so it takes about the table's size divided by what the disk reads in a second: 1.5 seconds for
  0.79 GB and 7.8 for 6.94 GB (4.55 million samples) on a local NVMe disk, and longer on a network volume. The new
  index, of the objects alone, takes the place of `idx_samples_dataset_parent`, which had an entry for each sample. It
  writes no sample, so followers fetch nothing again. It gives up after 2 seconds if a long read holds the table; run it
  again, then or after an interruption.
  The database refuses less than it did, for whoever works past the app: with the triggers on `samples` switched off by
  hand, an object may be given an image of another dataset, and would be deleted with it; and an image with objects may
  be moved to another dataset by hand, which leaves the objects without an image. Nothing in Freedom Ridge does either.
  [Upgrading](docs/UPGRADING.md#an-objects-image-by-its-id-alone-migration-0050) has the statement that finds such an
  object after a backfill, and the one that mends it.
- **Upgrade the compute workers too** (`python -m fridge.worker`), in either order with the server. A worker of an
  earlier release goes on calling an image "too large" when the machine was only busy, until it is upgraded; a new
  worker beside a server of an earlier release works.
- **Three bulk edits that a script may hold are refused now, and have to be written differently.** They are a tag, a set
  or a delete of vectors by a filter with a condition that has no value (Fixed, below). The server answers 400, the SDK
  raises `requests.HTTPError`, and nothing is changed. A bulk delete of samples has refused the same since 3.4.0.

  ```python
  # 1. An exclusion that came out empty. On the night nothing was done yet, `done` is []:
  view.exclude(F("id").is_in(done)).tag_samples(["todo"])          # before: tagged every sample of the view
  if done:                                                         # now: leave the exclusion out when it is empty
      view = view.exclude(F("id").is_in(done))
  view.tag_samples(["todo"])

  # 2. A comparison with None for "has a value":
  view.match(F("farm") != None).tag_samples(["known"])             # before: missed a farm called "None"
  view.match(F("farm").exists()).tag_samples(["known"])            # now

  # 3. A saved view with a filter card that is not filled in:
  dataset.load_view("to review").tag_samples(["done"])             # before: as if the card were not there
  # now: open the view on the page, fill the card in or take it out, and save the view again. The refusal names the
  # card: "The condition 'score >' has an empty text for its value".
  ```

  A request made without the SDK is also refused when it holds a key the request does not take, a key of your own such
  as `dry_run` or a note included, or an empty `selection_token` (leave the key out, or send `null`).
- **A bulk edit still waiting from before the upgrade** is refused as well if its filter has a condition without a
  value: a queued one when its turn comes, a stopped one when it is resumed, one that was under way when it goes on.
  What it had changed stays, nothing more is changed, and its error in Job history says to discard it. Other waiting
  jobs go on.
- **A revert no longer mends two things in passing**, because it leaves the samples that match the version as they are
  (Fixed, below). They come only from work past the app, or from a dataset older than the columns; each has its own way:
  - a sample with a place but without the `lon` and `lat` the map reads, in a table that was filled before those columns
    were there: run `scripts/backfill_sample_lonlat.py` once, as [Deploy to AWS](docs/DEPLOY_TO_AWS.md) has it. It only
    touches samples that lack them;
  - an object whose column names no image, or another than its `metadata.parent_id` does, after a backfill in `psql`
    with the triggers off: `SELECT link_object_parents(<dataset id>)` links each object to the image of its dataset that
    its `metadata.parent_id` names, and answers how many it changed. It also mends what the statement in
    [Upgrading](docs/UPGRADING.md#an-objects-image-by-its-id-alone-migration-0050) does not count: a wrong image of the
    same dataset.

### Added

- **A patch map can have a 3D layout.** `dataset.compute_visualization("clip_patch_4x4", dims=3)` fits a patch
  scale's tiles together in three dimensions, as its 2D map is fitted, and stores each tile's places
  ([SDK.md](docs/SDK.md)); `client.upload_coordinates3` takes a tile's field name for places computed elsewhere.
  The scale has one 3D layout for all its tiles. A filter by a region of that layout selects an image when any of
  its tiles is inside, as a lasso on the 2D patch map does, and warns once the layout was made again. The server
  does not fit a patch scale's 3D layout itself.
  A patch map's points can be answered in the compact form a whole-image map has (`format=bin&tile_column=true`),
  and the embeddings panel asks for them so: Open Images' 665,920 patch points with 3D places are 19 MB so, where
  they are 102 MB as JSON, and are answered in 2 seconds where JSON takes 3.
- **The embeddings panel shows a patch map in 3D.** A patch scale that has a 3D layout switches between 2D and 3D
  as a whole-image map does; one that has none says so, with the SDK call that makes it. A lasso on the 3D view
  selects tiles: every tile drawn inside the outline, whatever its depth, and each further lasso narrows the
  selection to the tiles inside all of them. The grid outlines those patches, as after a lasso on the 2D patch map.
  On a map that shows a share of its points the region is the selection at once, and the tiles that are not drawn
  follow from the server. A lasso on the 3D view, of a whole-image map too, tests each point three times faster.

### Changed

- **A lasso on a patch map that shows a share of its points selects its region at once.** The region used to be
  set when the server had listed the tiles inside it, which on a large map took seconds, and not at all if that
  request failed. Now the region is there as soon as the lasso is closed, as on a whole-image map, the grid's
  patches follow when the list comes, and if it fails the panel says that only the drawn tiles are selected.
- **The patches of a patch search are marked on the patch map of every field at that scale**, not only on the map
  of the field that was searched: a tile is a piece of the image, whichever model's map shows it.
- **A patch map of more than 100,000 points shows the same points each time it is read.** Above that size the map
  shows a share of its points, and for a patch map that share was picked at random at every request: choosing
  "Color by", applying a filter again or reloading the page showed other points. The share is now always the same
  for the same map, filters and percentage. It is also taken from the whole map: at a small percentage, where the
  share allows fewer points than the map has occupied grid cells, the points came from one edge of the map only (at
  5% of 104,000 points, from a seventh of its width). A whole-image map that has not been ranked yet is sampled the
  same way and no longer changes either.
- **A map fitted on a sample projects the points it left out far faster on a machine with a graphics card.**
  `compute_visualization` on a map too large to fit whole fits on a sample and projects the rest, and for each of
  those points it first has to find the nearest fitted points. On a large fit the index that did this was the
  slowest part of the run by far: with 2.2 million fitted vectors of 512 numbers it took 29 to 258 ms a point, about
  two hours for every 50,000 points on all 32 threads of the machine it was measured on. With a CUDA graphics card
  and PyTorch (the `cuda` extra) the SDK now compares each point with every fitted vector on the card, 0.57 ms a
  point in the same measurement, and so finds the true nearest. A whole run on that map, 3.7 million points fitted
  on 2.2 million: the 1.5 million left out were projected in 9 minutes, and landed as near their like as the fitted
  points did. It takes half of the card's free memory, at most 6 GB, and passes the fitted vectors over it in parts,
  so a card shared with a training will do (that run shared its card with one); a card with no memory to give is
  said so once and the index answers from there, without failing the run. Without a card nothing changes, and a
  scheduled re-fit keeps the index.

### Fixed

- **A vector field whose name holds `_patch_` can be chosen in the embeddings panel.** The list of a dataset's
  maps took every such name for a tile of a patch scale and left out the ones that are none (`my_patch_model`). A
  tile is known by the end of its name (`clip_patch_4x4_r0c1`), in the list and in the panel.
- **Patches selected in the grid are marked on the patch map of any field.** They were looked for under `clip`'s
  name, or the name of the field last searched, whatever map the panel showed: on another field's patch map none
  was marked.
- **A large lasso on a patch map that shows a share of its points draws the tiles it took.** The tiles that were
  not among the drawn points were asked of the server in one request. Above some 19,000 tiles that request is
  larger than the megabyte the bundled nginx accepts, the refusal was not shown, and none of the tiles was drawn.
  They are now asked for in several requests, one after another, and a request that fails is said in the panel.
- **After a patch map is laid out again, the selected tiles that are not among its drawn points are drawn again.**
  On a map that shows a share of its points they were looked up once and, when the map got a new layout, dropped
  and not asked for again: they stayed selected and were not drawn.
- **A slow answer for an earlier lasso no longer replaces the patches of a later one.** On a patch map that shows a
  share of its points, the list of tiles for a lasso could arrive after the next lasso was drawn, or after the
  selection was cleared, and put the earlier lasso's patches back in the grid.
- **Ending a lasso on a patch map ends its patches in the grid.** After the region's chip was removed, the draft
  cleared, or another selection made, the grid went on outlining the lassoed patches.
- **"Sample" and "Reset Zoom" stay inside a narrow embeddings panel.** With field names long enough to fill the
  "Color by" list, the first row's controls were cut off or lay outside the panel, at a third of the page's width
  and narrower. The row now wraps and its lists shrink.
- **Image metrics no longer call an image "too large for this server" because the machine was busy**
  ([DATASET_MANAGEMENT.md](docs/DATASET_MANAGEMENT.md#image-metrics)). An image has 110 seconds, on the clock, and is
  computed at the lowest CPU priority, so beside other work a small image could run out of time having computed almost
  nothing: on one CPU of a test machine an 8-megapixel photo needs 0.2 seconds of processor time, and took 15 seconds
  beside one busy process and 46 beside three. Now an image is too large for time only when its computing used at least
  three quarters of the limit on a processor. One that ran out of time without using it, or whose file came too slowly
  from storage, is counted on its own as short of time (`short_of_time` in the run's result, with the first twenty
  named, and "ran out of time before they were computed" in the Image metrics tab) and is left without numbers, so a
  later run tries it again. A compute worker no longer calls such an image too large either: it leaves it to the server
  (see the upgrade note above). The job runner's log and the worker's output now have a line for each image that reaches
  its limit, with the processor time it had used. The processor time is read on Linux; a worker on another platform
  judges by the clock, as before. If you go back to the earlier release while a run is under way, it ignores the count
  of images short of time.
- **Deleting images with their objects, reverting, and bulk edits no longer read a new dataset over and over.** The
  database looked up an object's image, and an image's objects, by the dataset as well as by the id. In a dataset
  uploaded since the database last analysed the samples table by itself, beside a larger one, it then read everything
  the dataset holds, for each of them: with few datasets, one of them large, that was the rule after an upload; with
  thousands of small ones the look-ups were right. They go by the id alone now, for the app, a script and `psql` alike.
  Counted in rows of samples read, in such a dataset of 4,000 images with 8,000 objects:

  | | before | now |
  |---|---|---|
  | deleting them all, as a bulk delete | 66.6 million | 82,000 |
  | deleting the dataset | 66.1 million | 106,000 |
  | finding the objects without an image, when none is linked yet | 48 million | 32,000 |
  | converting a text `parent_id` of each object, at the end of a revert | 16 million | 32,000 |
  | tagging all 12,000 | 588,000 | 48,000 |

  An exact revert that deletes 3,000 samples and keeps 3,000 read 9 million rows and now reads 33,000; a mirror whose
  primary had deleted 4,096 images read 57 million and now reads 12,000. For twice the samples the figures before were
  four times as high. A bulk job also finds the next samples to work on by one index whatever the database knows of the
  dataset, so in one that it has analysed too, tagging the 12,000 reads 48,000 rows where it read 114,000. What stays:
  the sidebar's values of the images under objects, and the grid under a filter, still read such a dataset over and over
  until the database has analysed it. (What a revert read of its version there is ended too: "A revert writes only
  the samples that changed", below.)

  In a dataset the database has analysed, nothing reads more than it did, with one exception: the sidebar's values of
  the images, shown under objects with nothing filtered. The index it could go by is gone, and the one in its place
  holds the objects of every dataset, so it may read those of the other datasets as well. That grows with the other
  datasets' objects: 800,000 of them cost 78 ms (166 where it took 89, for 100,000 images in memory).
- **Uploading a new dataset beside others no longer slows down as it goes.** For each vector the database checks that
  its sample is there. In a dataset its statistics had not seen yet, as a new one is until the database next analyses
  the table by itself, it took an index that made each check read the whole dataset. Now each check reads the one
  sample. 100,000 images with a vector of 512 values each, 32 a request, into a new dataset beside a million samples
  took 367 seconds and now take 46; the last thousand vectors took 7.1 seconds and now take 0.46 (a test machine with 32
  processor threads and a load between 2 and 4; once each, not in turns). The loss grew with the square of the upload:
  three times the images is nine times the loss, so 300,000 images would have lost about 48 minutes (reckoned from that
  run, not measured). It was the same whichever way vectors arrive: with their samples, by `client.upload_embeddings`,
  as patch vectors, by a patch import, and in a mirror's copy.
  The first upload of objects into a new installation had the same fault: for 8,848 objects, sent as the importers send
  them, the database read 89.5 million rows of samples and now reads 266,000. So had images that arrive after the
  objects that name them: each request read every waiting object of the dataset, and now reads those that wait for its
  own images.
  A mirror of a dataset with objects had it as well, in an installation that already holds other data: each object read
  the new copy as far as it had come, up to 498 million rows for 10,000 images with 20,000 objects, and a large mirror
  could stop at the time limit of a step.
- **An upload that is running when a dataset is reverted is no longer missing from the snapshot the revert takes, so
  undoing the revert no longer deletes it.** A revert waits for the uploads under way, but it had fixed what it sees
  before that wait. What they added could be left out of the automatic snapshot and stay in the dataset after an exact
  revert. Undoing the revert then deleted it from the dataset, its vectors and hashes with it, and it could only be
  found again in the snapshot the undo itself took; every request answered success. An edit under way when the revert
  began could be lost too: where the revert kept newer samples and the edit was of one of them, the undo brought back
  the value from before the edit. The revert now waits first, so both are a part of the dataset it finds. Uploaded
  samples are in the automatic snapshot, an exact revert removes them and counts them, one that keeps newer samples
  keeps them, and the undo brings back the samples that were there, the edit included. An object uploaded so is linked
  to its image when the revert brings that image back. An upload begun during a revert waits until the revert has
  ended, a second or third try included, and its samples are then new ones
  ([what a revert waits for](docs/SDK.md#revert-to-a-version)). A revert beside uploads that do not stop also goes
  through now: it waits its turn, where it could be refused after three tries (HTTP 409, "Dataset changed during
  restore"). The known limit of 3.4.0, "Don't revert a dataset while uploads into it are running", is gone.
- **Signing in with a password while the page is still finding out who you are no longer sends you back to the sign-in
  page.** As a page opens, the app asks the server who is signed in. When that answer was slow and you signed in
  meanwhile, the app went by it all the same: nobody was signed in when it was asked, so you were signed out again and
  back at the sign-in page. "Try as Guest" was only held up: it went on once the older answer had come. After a
  password change an older answer could bring the demand for a new password back. The app now asks anew after each of
  the three, and the older answer changes nothing.
  A tab whose session ended elsewhere now goes to sign in at the next navigation also when the page was busy: a
  navigation made while an earlier check was under way (behind a page full of pictures, for instance) got no check of
  its own, and now one follows the earlier one. And a check that is not answered within 30 seconds is given up and
  made again 5 seconds later, where one that never came back stopped every check after it until the page was reloaded.
- **A bulk edit or delete by a filter that looks at other samples now changes what matched, no more and no less.**
  Such a filter asks about an image's objects, an object's image, collapsed duplicates, or objects with no image. A
  bulk job works in steps and asked its filter again in each, so its own work changed the answer for the samples after
  it, and the job said it had succeeded. The first three known limits of 3.4.0's notes are gone with this:
  - *A bulk edit by a filter that reaches from images to their objects can leave some of them unchanged and still say it
    succeeded.* "Take the tag x from the images that have it and from the objects of those images": each image lost the
    tag in its step, its objects then no longer matched in theirs, and kept it. With 1,200 tagged images and an object
    of each, added after them, all 1,200 objects were left out. Adding a tag, setting a value and deleting a field's
    vectors did the same.
  - *A bulk delete by a view with "Collapse duplicates" on can also delete the hidden copies.*
    `dataset.load_view("...").delete_samples()` could take every copy of a duplicate where the view showed one: 3,000
    images where 1,000 matched.
  - *Deleting the objects whose image is gone can go on to objects that name those objects.* "Delete…" beside "N
    objects have no image", or `dataset.delete_unlinked_objects()`, took 4,500 objects where 1,500 matched. The
    importers never write objects that name objects.

  Two more deletes that were not covered are mended too: one by a list of ids sent together with such a filter, and one
  by a filter on objects that looks at the other objects of their image.

  Such a job now first finds every sample that matches, and then changes those and no others. Until its first change
  the list of running jobs and Job history say so: "Finding the samples to change: 150,000 of 1,000,000 looked at.
  Nothing is changed yet." Cancelled there, it has changed nothing. A sample whose own values someone edits before its
  turn, so that it no longer matches, is still left alone. An edit of another sample no longer counts, and a filter with
  an "or" one side of which asks only about other samples is not asked again at all: to keep a sample out of a running
  job, cancel the job ([Bulk view mutations](docs/architecture/JOBS.md#bulk-view-mutations)).

  The price is the wait for the first change: on a test machine it came after 2.4 to 2.7 seconds where 100,000 of
  about a million samples matched, and after 7 where all of 800,000 did. A job that changes only a part of the
  dataset is quicker than before (tagging those 100,000 took 14.9 seconds and now takes 11.0), one that changes
  everything takes about as long, and one by a view with "Collapse duplicates" on, over images with hardly any
  copies, takes a fifth to a quarter longer. While it runs, such a job keeps a list of the samples it found, 93 MB
  for a million. The figures, and the load they were taken at, are under "What it costs" there.
- **A lasso on a patch map no longer keeps the count, the grid, the map or a bulk job waiting in a small installation.**
  The database could compare every image with every point inside the lasso. Counting a lasso around a quarter of a 4x4
  patch map of 10,000 images took over 3 seconds and now takes 0.03, and in a large dataset a page could run into its
  time limit. The same samples are selected.

  Three things can still be slow: a patch map that was just uploaded, until the database has analysed it; the first
  page for a lasso around a small part of a whole-image map, the slower the more points are inside (0.4 seconds for
  400, 2 for 3,200); and a small dataset beside a much larger one, some of whose samples are read with it.
- **A bulk edit no longer changes every sample because something in its filter came out empty.** 3.4.0 mended this for a
  bulk delete; a tag, a set and a delete of a field's vectors went on reading a condition without a value as no
  condition. `view.match(F('score') < threshold).tag_samples(['low'])` with a threshold of `None` tagged every sample
  of the dataset, and said that it had succeeded; beside other conditions it tagged all that those select. Now the
  server answers 400, names the condition, says what to write instead and changes nothing
  ([Bulk Edits by a View](docs/SDK.md#bulk-edits-by-a-view)). It holds for a mirror's own fields too. The empty filter
  `{}` (a view with no filter) still means every sample, and `is_in([])` by itself still none. The page sends no such
  filter with an edit. Not covered: a script that reads by such a view and writes what it read, with
  `iter_samples(autosave=True)` or `add_samples_from`.
- **A mirror's tag edit by a filter keeps to what was asked.** Where a mirror's tags go to its primary, the edit
  checked nothing. A filter that names an expired selection, turned around by a NOT, tagged every sample there; so did
  one with a condition without a value; and `sample_ids`, a `selection_token` or `excluded_ids` sent with a filter were
  ignored, so the samples to be spared were tagged. All of it is as in a dataset of your own now.
- **`filters: {}` works in a mirror's tag edit.** It is every sample, as in every other bulk edit, and was refused
  there. So `dataset.all().tag_samples([...])` on a mirror whose tags go to its primary now tags every sample of the
  primary's dataset, at the access any tag edit from the mirror has there.
- **A bulk request does what each of its keys says, or is refused, with one exception (`updates`, below).**
  `excluded_ids` sent with a short list of ids, or with `updates`, spared nobody; `sample_ids` sent with a small
  selection to tag did not narrow it; and an empty `selection_token` was read as none, so that the rest of the request
  alone decided what was changed or deleted. The first two are honoured now, whether the edit is made at once or as a
  job, and an empty token is refused. A key that a bulk tag, set, delete or delete of vectors does not know is refused
  too, with the names of those it takes: with `excluded_id` for `excluded_ids` the samples to be spared were changed
  or deleted, and `dry_run` deleted for real. No release of the app or the SDK sends such a key. For these four this
  ends the known limit of 3.4.0; a rename, clone or clear of a field still ignores a filter sent with it.
  The exception is `updates`, which gives each sample a value of its own: `sample_ids`, `metadata` and
  `remove_metadata_keys` sent beside it are still ignored, and its items alone say which samples change. So with
  `sample_ids: [1]` and `updates` for samples 1 and 2, both change. Send only the items you mean, or name those to spare
  in `excluded_ids`.
- **Select All over 50,000 samples no longer takes everything once a selection in the filter has expired.** Where the
  filter leaves a selection out, an expired one counted as empty, and every sample was selected. Now it is refused, in
  words that say the selection has expired.
- **A save no longer fails because a deleted dataset is being cleaned up.** Within a minute or so of a dataset's
  deletion the server removes the emptied table that held its vectors. Two kinds of save, in any other dataset, could be
  answered with an error (HTTP 500) when they met it, and nothing of them was saved: a save of samples (a change of a
  field's type, an edit of metadata) and a save of a map's points. Each had read what it was about to write, and at that
  very moment the clean-up asked for the same table, so it was rare. The clean-up now gets hold of everything it needs
  before it begins: such a save goes through, held up for a moment. When the database is too busy for it, the clean-up
  lets go and tries again a minute later. The emptied table also waits for a long read or an index build to end, on
  whatever dataset, before it is removed.
- **A revert writes only the samples that changed, and no longer hangs in a dataset uploaded shortly before.** It wrote
  every sample of the version again, also those that had not changed. And in a dataset uploaded since the database last
  analysed the samples table by itself, it could compare every sample of the version with every sample of the dataset.
  Now it writes the samples that differ and finds each by its id, whatever the database knows of the dataset:

  | | before | now |
  |---|---|---|
  | one object deleted, of 345,600 samples | 54 s | 14 s |
  | the same, not analysed yet | given up after 10 minutes | 15 s |
  | 16,000 objects deleted, of 24,000 samples | 3.6 s | 3.4 s |
  | the same, not analysed yet | 8.7 s | 3.3 s |
  | 304,000 objects deleted, of 345,600 samples | 87 s | 81 s |

  (A test machine with 32 processor threads and a load between 4 and 11; the median of two or three runs, before and now
  by turns, but for the one given up, which ran once, after the others.) Of the 14 seconds, 8 are the automatic snapshot
  of the whole dataset, so a small change in a large dataset still takes a while. And what was deleted has to be written
  again: that is 75 of the 81 seconds, and it grows with the number, so a revert that brings back millions of samples
  can still run into the 10 minutes a statement may take. If one times out, look at the dataset's versions before trying
  again: it may have gone through. The known limit of 3.4.0 about a dataset uploaded shortly before is gone: a revert
  no longer reads its version once for each sample of a dataset the database has not analysed.

  A public saved view that somebody makes while a revert runs, under a name the version brings back, no longer ends the
  revert with "conflict" and words about file paths: it is tried again and goes through. What counts as a conflict is
  under [Revert to a Version](docs/SDK.md#revert-to-a-version).
- **What changed since a version no longer keeps you waiting in a dataset uploaded shortly before.** Under Dataset
  Settings, Versions, a dataset uploaded since the database last analysed the samples table by itself kept you waiting:
  for the line that says whether there are unsaved changes, for "Diff vs Current", for the comparison of two versions,
  and most of all for the page of changed samples behind a count. For two versions it was enough that they were that
  new, in a dataset the database knew well. With 100 samples changed, in a new dataset:

  | | 3,000 samples, before | now | 12,000 samples, before | now |
  |---|---|---|---|---|
  | the page of changed samples | 92 s | 0.02 s | no answer in 120 s | 0.09 s |
  | "Diff vs Current" | 0.7 s | 0.04 s | 10.7 s | 0.15 s |
  | "Unsaved changes" or the version it matches | 0.4 s | 0.03 s | 5.3 s | 0.08 s |
  | two versions compared | 0.7 s | 0.02 s | 10.7 s | 0.06 s |
  | the page of what changed between two | 38 s | 0.01 s | no answer in 120 s | 0.04 s |

  In a dataset of 345,600 samples that the database has analysed, "Diff vs Current" took 7.1 seconds and takes 5.1, two
  versions compared 4.2 and 2.4, and the others take what they took, 2 to 3 seconds. (The same machine, at a load
  between 3 and 8, before and now by turns; the median of three, and one run for each that took more than 20 seconds.)

### Known limits

- **A script that reads by a view and writes what it read still takes every sample where a condition has no value.** The
  refusal in the upgrade notes is for bulk edits and deletes. `iter_samples(autosave=True)` over a view, or
  `add_samples_from` one, goes by `F("score") < threshold` with a threshold of `None` as if the condition were not
  there: every sample, or all that the rest of the filter selects. Check first that the threshold or the list is not
  empty.
- **Images added after a patch map was made are not on it**, in 2D or in 3D. The server places new images on
  whole-image maps only. Make the patch scale's 2D map again, and then its 3D layout, with the SDK.
- **A 3D layout can't be removed in the app**, only made again. It goes with its field's vectors.
- **A map's 3D layout can be slow to store, or fail, while the database has no statistics of the map's field.** That
  is so for about a minute after a field's first map is stored, and for longer where the new field is small beside the
  installation's other maps (PostgreSQL refreshes a table's statistics by itself only once a tenth of the table has
  changed). "Make 3D layout" then ends, after its fit, with a server error (500) once storing has taken two minutes;
  none of the 3D layout is stored and the map is as it was. `compute_visualization(field, dims=3)` uploads in batches
  that may each take seconds to minutes, and stops at a batch that takes two minutes: the batches before it are
  stored, so the 3D layout is incomplete until the call is run again. In both cases run `ANALYZE
  embedding_coordinates;` in the database once (it takes seconds) and make the layout again.
- **A mirror shows no 3D layout**, of a patch map neither: a primary's 3D layouts are not copied
  ([FOLLOWERS.md](docs/FOLLOWERS.md)). The SDK call the panel names there is for the primary.
- **A rename, clone or clear of a field works on the whole field.** A filter sent with one through the API is ignored,
  and every sample that has the field is changed. The SDK's own methods send none. Likewise `sample_ids`, `metadata` and
  `remove_metadata_keys` sent beside `updates` in a bulk set are ignored: its items alone say which samples change.
- **A revert that brings back several hundred thousand deleted samples takes over a minute**, and one of millions can
  reach the ten minutes a statement may take. If one times out, look at the dataset's versions before trying again: it
  may have gone through.
- **After new values arrive, a field can show too few of them in the sidebar for a while.** Straight after a new
  dataset's first upload it can show none (seen for the media type: no boxes to tick); an upload into an existing
  dataset, a mirror's sync, or a new tag, label or other value given to samples, can leave out the values they
  brought. The filter builder's lists and the SDK's `get_schema` then show the same shorter list. The server takes it
  for complete until the next statistics run; reload the page after it. No sample is hidden by it, and no filter
  answers wrongly.

## 3.4.0 (2026-12-24)

The embeddings map can be seen in three dimensions. A map's 3D layout is made in the panel or with the SDK beside its
2D one, new images are placed in it, and a lasso works there too, each further one narrowing the selection. A bulk
delete whose filter has an empty condition is refused, where it deleted every sample; one of images that hold many
objects finishes; and one by a filter that looks at an image's objects no longer deletes images it had not matched. A
lasso selects the same points on the page and on the server, and asking for a very large map as JSON no longer stops a
server process from serving anyone else. One migration, `0049`, and nginx to recreate (Upgrade notes).

### Upgrade notes

- **Columns for a map's 3D layout** by migration `0049_map_layout_3d.sql`; apply it with
  `scripts/apply_migrations.sh` as usual. It adds empty columns, which rewrites no table, and checks them with one
  read of the map points (`embedding_coordinates`): half a second for 4 million points, measured, during which the
  table is locked. It gives up after 2 seconds if a long read holds the table; run it again.
- **Recreate nginx after step 4** where the bundled one runs (`docker-compose.prod.yml`), since it reads `nginx.conf`
  only when its container starts: `docker compose -f docker-compose.prod.yml up -d --no-deps --force-recreate nginx`.
  It lets larger uploads of a 3D layout through (`POST /embeddings/coordinates3`). Until then one of over 1 MB, about
  9,000 points, is refused with 413; the SDK sends 5,000 points at a time, which passes either way.

### Added

- **The embeddings panel has a 3D view.** A 2D | 3D switch above the map shows the map's 3D layout: the same
  points, laid out in three dimensions. Choosing 3D flies the points from the map to their 3D places, and
  choosing 2D flies them back to the map as you left it. In 3D, scroll to zoom in on what is under the pointer, drag
  to turn the view around it, and right-drag to move; nearer points cover farther ones and far ones are dimmed, so
  you can go into a part of the cloud. Colours, ticked samples and the selection show as on the map.
  Shift+Drag draws a lasso in 3D as on the map. A lasso takes everything inside its outline, whatever its depth, so
  in 3D each further lasso narrows the selection to what is inside all of them: turn the view and draw again to cut
  the depth the first one went through. The panel says how many lassos are in play, and Shift+Click clears them. On
  a sampled map the selection is the region itself, applied to every point of the map: a filter chip "Embeddings 3D
  region", kept in links and saved views, which warns once the 3D layout was made again, as a lasso's chip does
  for its map. On a map that has no 3D layout (its field was deleted, or this is a mirror, which doesn't carry its
  primary's 3D layouts) a region takes no samples, and its chip says that instead; a bulk delete by it is refused,
  and the SDK warns (`fridge.StaleLassoWarning`). It has no excluded form.
  A map gets its 3D layout from "Make 3D layout" in the 3D view (the server fits it, up to 200,000 points, edit
  level) or from the SDK for a larger one, as below. New samples are placed in it as they are placed on the map. A
  point with no place in it (it reached the map before this release, or none of its neighbours had one) is not drawn
  in 3D: the count beside the map is of the points drawn, and "N not in the 3D layout" says how many are left out. The
  3D view needs WebGL2 (the switch says so where the browser gives none) and is for whole-image maps. A map nobody
  looks at in 3D loads as it did: the 3D places are asked for the first time 3D is chosen.
- **A map can have a 3D layout** ([SDK.md](docs/SDK.md#compute-visualization)).
  `dataset.compute_visualization(field, dims=3)` fits a second layout of a map's points in three dimensions and
  stores it beside the 2D one. It is a fit of its own from the same vectors: it does not move the 2D map, and laying
  the 2D map out again does not move it. The field needs its 2D map first, and it is for a whole-image field, not a
  patch scale. For a map of up to 200,000 points the server fits it itself (`POST /embeddings/reduce` with
  `"dims": 3`, always every point of the map: `max_embeddings` is refused there). Places computed elsewhere are stored with `client.upload_coordinates3` (`POST
  /embeddings/coordinates3`, edit level): only a sample that is on the map takes one, and the answer counts the ones
  that are not. A map with scheduled re-fits refuses a manual 3D layout, as it refuses a manual 2D one. The
  server places each new sample in the 3D layout too, from its nearest mapped neighbours that have a place in it.
  While a 3D layout is being fitted, new images wait, as they do during a fit of the 2D map: they reach neither
  the map nor the 3D layout until it is stored (the fit of a map of 3.7 million points took 38 minutes on a
  workstation), and are then placed in both.
  `/embeddings/query` names the map's 3D layout in every answer (`layout3_id`, null when there is none) and, asked
  with `include_3d`, gives each point's `x3, y3, z3` beside its `x, y`, or none where the point has no 3D place
  (`client.query_embeddings(..., include_3d=True)`). The points are the ones the answer holds without it.
  When a 3D layout is made on a primary, its followers read that map's 2D coordinates again, as after a re-fit; the 3D
  layout itself is not copied yet ([FOLLOWERS.md](docs/FOLLOWERS.md)).

### Changed

- **After a full layout of a map, new images are placed up to three minutes later than before.** A fit holds the
  placing of new images on its map, and its end used to free it at once. Two fits of one map can run at the same
  time (its 2D layout from the SDK, its 3D layout from the server), and the end of the first then let new images be
  placed from the layout the other was still replacing. Now the end of a fit leaves three minutes on the hold, in
  which a fit still running renews it; with none running, placing goes on after those three minutes. The server's
  own fits (`POST /embeddings/reduce`) also renew their hold while they run, as the SDK does, so a fit longer than
  ten minutes no longer outlasts it.

### Fixed

- **Deleting many images that hold many objects no longer loses most of its time or fails.** A bulk delete
  (`Dataset.delete_samples`, `POST /api/datasets/{id}/samples/bulk-delete`) went in steps of 1,000 images, each step
  with all the objects of its images and five seconds to finish. From about a dozen objects an image, steps ran out of
  time, were undone and tried again with fewer images, and every step that worked sent the next one back to 1,000. From
  about 200 objects an image the job could fail for good, and resuming it failed the same way. A step is now sized by the
  rows it deletes, objects included; the size that works is kept for the rest of the job and when it is resumed, and
  grows again once steps are quick. On a test machine, deleting 2,000 images with 60 objects each took 494 s and now
  takes 46 s; 100 images with 600 objects each failed after 57 s with nothing deleted and now takes 25 s. A job that an
  earlier release left failed for this reason finishes when you resume it. Bulk tagging, setting values,
  renaming, cloning and clearing a field, and deleting its vectors keep the size that works too.
  One image that alone takes longer than a step (about 13,000 objects on that machine) still stops the job. Its error
  now names the image and the call that deletes it by itself, `dataset.delete_sample(id)`; then resume the job
  ([Bulk view mutations](docs/architecture/JOBS.md#bulk-view-mutations)).
- **A bulk delete by a filter that looks at an image's objects no longer deletes images it had not matched, nor leaves
  some behind.** It could where objects were added before their images. With "images that have no object
  like this, or the objects like this", the objects went in an earlier step; their image then had none, matched, and was
  deleted too. With "images that have an object like this, or those objects", such an image no longer matched and
  stayed. An image is now judged once, before any of its objects goes. Where every image was added before its objects,
  nothing was wrong. Not covered: a list of ids sent together with such a filter, which only a direct call of the
  endpoint or of `client.bulk_delete_samples` can do, and a filter on objects that looks at the other objects of their
  image ([Bulk view mutations](docs/architecture/JOBS.md#bulk-view-mutations)).
- **A bulk delete no longer deletes every sample because something in its filter came out empty.** A condition without
  a value was read as "every sample", and the job said it had succeeded. A script met it when a variable was empty:
  `view.match(F('score') < threshold).delete_samples()` with a threshold of `None`, or
  `view.exclude(F('id').is_in(keep)).delete_samples()` with an empty `keep`, emptied the dataset. The server now answers
  400, names the condition and deletes nothing. The empty filter `{}` (a view with no filter) still means every sample,
  and `is_in([])` by itself still deletes nothing ([which values count](docs/SDK.md#deleting-samples-by-a-view)).
  An expired selection inside another test did the same: a delete of "images with no object in this selection" took
  every image once the selection was two hours old. A bulk delete, tag or metadata edit of a dataset's own samples, and
  a delete of a field's vectors, is now refused (410) when its filter names an expired selection, inside another test
  too, and a live one is kept until the job is done with it.
  Not covered yet: tagging or setting values by a filter with an empty condition still changes every sample, and a
  mirror's tag edit by a filter does not check its selections.
- **A lasso on the embeddings map that crosses itself selects the same points on the page and on the server.** The
  panel counted how often the outline is crossed (odd meant inside) and the server how often it goes around a point,
  so for the middle of a star drawn in one stroke, or any loop gone around twice, the panel left the points out and
  the applied filter took them; on a patch map the count shown differed from the filter too. All three now read an
  outline as the server's filter always did: inside is what the stroke goes around.
- **A Shift+Click on the embeddings map that slips by a pixel no longer makes a lasso.** The slip left an outline of
  three points that is back where it began; on a sampled map applying it failed with a server error ("geometry
  requires more points"). The panel now takes an outline of fewer than three different points as the click it is,
  and the server reads such an outline in a stored filter as one that selects nothing.
- **Asking for every point of a very large map as JSON no longer stops its server process from serving anyone
  else.** `POST /api/datasets/{id}/embeddings/query` without `?format=bin` (what `client.query_embeddings` reads, with
  its default of every point) built its answer in one go on the process's event loop: for a map of 3.7 million
  points that took 21 seconds, 37 with 3D places, in which that process answered no other request, and a server
  started with `uvicorn --workers` replaced it for not answering, dropping the request and every other one it was
  serving. The answer is now built beside the event loop, a slice of points at a time, and sent as it was built. On
  the same map it takes 4 seconds (9 with 3D places), other requests to the process are answered meanwhile (a
  trivial one in 37 to 57 ms at the median), and the process needs no more memory for the answer than its rows
  already took, where it needed five times the answer's size on top of them. The answer's `Content-Length` and its
  bytes are unchanged, with one exception: inside an include field's value, a key beginning with `_sa` used to be
  dropped by the encoder and is now kept. The web app reads the binary form, which was built in under two seconds
  and is now built beside the loop too.
- **With a database login that is not a superuser, five operations no longer fail with an internal error**
  ([Docker deployment](docs/DOCKER_DEPLOYMENT.md#the-free-space-check-and-the-database-login)): restoring a removed
  index, syncing a mirror's vectors, importing patches, reducing a layout, and uploading one (what the SDK's
  `upload_coordinates` sends). The check of the database's free disk that runs before them may not be run by such a
  login and is meant to be skipped for it, but the server's refusal broke the write it was guarding: the request
  failed with an internal error, the patch import job failed, and a mirror stayed at "copying" with "current
  transaction is aborted" as its error and never got its vectors. Now the check is skipped without breaking the
  write, and such a mirror copies its vectors at its next try. A superuser login, which the Docker and AWS
  deployments use, measures and refuses as before. This mends these five operations; it does not make a login that
  is not a superuser a supported setup in general.

### Known limits

These are older than this release. The first three have one cause: a bulk job judges its filter step by step, where it
should decide once what it changes.

- **A bulk delete by a view with "Collapse duplicates" on can also delete the hidden copies.** The view shows one image
  of each group of duplicates. Between two steps of the job a hidden copy can become the shown one, and is then deleted
  too; in a test every copy went. Only the SDK and the API can ask for it (`dataset.load_view("...").delete_samples()`
  on a view saved with the collapse on); no page deletes samples by a view. Until it is mended, take the ids of the
  samples the view shows and delete those.
- **Deleting the objects whose image is gone can go on to objects that name those objects.** Where an object's
  `parent_id` names another object, deleting the first makes the second count as "image gone" in a later step. Freedom
  Ridge writes no such objects itself; a dataset has them only if they were uploaded or edited so. Until it is mended,
  delete by ids in such a dataset.
- **A bulk edit by a filter that reaches from images to their objects can leave some of them unchanged and still say it
  succeeded.** An example is "remove a tag from the images that have it, and from the objects whose image has it": once
  the image is changed, its objects no longer match when their step comes. Until it is mended, edit the objects first
  and the images after, or send ids.
- **A bulk request written by hand for the API ignores what it doesn't know, without a word.** A rename, clone or clear
  of a field works on the whole field: a filter sent with it is ignored, and every sample that has the field is changed.
  And a misspelled key of any bulk request is ignored too: with `excluded_id` for `excluded_ids`, the samples it was
  meant to spare are changed or deleted with the rest. Until it is mended, send no `filters` with those three, and
  check the names of the keys. The SDK's own methods send the right ones.
- **A bulk edit by a filter with a condition that has no value changes more than was meant.** A condition whose value is
  missing (`F('score') < None`, from a script whose threshold came out empty) is read as no condition. A bulk tag or
  set by it changes every sample, or every sample the rest of the filter selects, and says it succeeded. Until it is
  mended, check that a threshold or a list is not empty before sending a bulk edit.
- **Reverting a dataset to a version that brings back many thousands of objects can take minutes, and can be reported as
  timed out although it went through.** It happens in a dataset uploaded shortly before, whose table the database has
  not analysed yet; once it has, the same revert takes seconds. If a revert times out, look at the dataset's versions
  before trying again: it may have completed.
- **Don't revert a dataset while uploads into it are running.** An image whose upload finishes just as a revert to a
  version begins can be missed by it: it stays in the dataset, but is not in the automatic snapshot made before the
  revert, and undoing the revert then deletes it. Stop the uploads first. If it has happened, make a version before you
  undo.

## 3.3.0 (2026-12-22)

The embeddings map is drawn on the graphics card, so moving around a large one is smooth, and it stays on screen while a
colour field's values load, in about half the time. Back, Forward and links out of a dataset keep each step as it was,
and the saved-version viewer moves one sample at every press. An open dataset page shows new fields, changed kinds and
counted statistics without a reload. An index review finishes when something is dropped while it runs, and the job
lists say when a job is trying again instead of counting its steps. Next.js, transformers and docutils are updated for
December's advisories, the image resizer serves only the logo, and models load without kernel code from the Hugging Face
Hub. No migrations: the standard upgrade steps.

### Changed

- **The embeddings scatter draws its points on the graphics card.** Panning and zooming a large map no longer redraws
  every point on the processor: the points are sent to the graphics card once, and a frame is one draw call per layer
  (points, grid ticks, patch results, selection). What is drawn, where and in which colours is as before, with two
  differences you can see. Points have sharp edges: the earlier drawing blended a point's edge into the pixels next
  to it, so a map now looks crisper and, zoomed all the way out, a little less filled. And where points of different
  colours overlap, the one on top follows the order of the points instead of the order of the colours, so a group
  that another colour used to cover can show. Dragging a map of a million points, a redraw took 650 ms and now takes
  one screen refresh (16.7 ms) on a machine with a graphics card; with none, and WebGL drawn in software, 333 ms
  became 83 ms. A browser that gives the page no WebGL2 (Chrome on a machine without a usable graphics card) draws as
  before, and so does a page whose graphics context is lost.
- **Colouring the embeddings map by a field is faster, and the map stays on screen while the colours load.** Choosing a
  colour field used to put "Loading embeddings..." over the whole panel until every point had come again with its
  value, which on a large map was the map gone for ten seconds or more. Now the map stays where it is, in its plain
  colour, with "Loading colours for ..." where the legend will be, and the points take their colours when the values
  arrive. If the values cannot be read, the map stays and the note says so, with a Retry.
  The values come as one more column of the binary answer the points already used, in place of a JSON object for every
  point. On a dataset of 3.7 million images, colouring a map of 1.1 million points by a field of 11 values took the
  server 16 s and 121 MB and now takes 9 s and 18 MB; with every point, 32 s and 404 MB became 12 s and 60 MB. A number
  field's values come as numbers. What remains of the wait is the server reading the value from each sample.
  The page keeps the points as columns of numbers instead of an object for each. With 3.7 million points it held
  389 MB before any colour and now holds 101 MB; coloured by a field of 12 values, a change of colour field left the
  page unresponsive for 3 s or more and now for 0.14 s; coloured by a measurement that differs in every point, 5 s or
  more and 1.5 GB became 0.4 s and 0.4 GB. The legend and every point's colour are as before.
  `POST /datasets/{id}/embeddings/query?format=bin` now answers in binary when `include_fields` names one field (it
  answered JSON as soon as a field was named): after the ids, x and y comes one more column, described in the answer's
  header. More than one field, and a patch map, still answer JSON. A caller that reads the answer by its content type,
  as the web app does, needs no change.
- **The image resizer serves only the logo.** Next.js's image resizer (`/_next/image`) now answers only for
  `/logo.png` without a query string, the one image the web app draws through it, and answers 400 for every other
  source. It used to take any path of the app's own address as a source, the API's included, and a leftover
  setting still listed `http://localhost:3000/media/` as a source, which nothing serves any more. The web app never
  resizes or alters the images people are shown: sample media reaches the page as the server sends it (the grid's
  small previews are made by the server, as before).

### Fixed

- **Back and Forward after a reload show each step as it was.** After a reload, or Back into the app from another
  site, the first Back or Forward to an earlier step could show the step before it: on a dataset's page its filters,
  ticked samples, lasso or polygon, and on a version's snapshot page an empty search, the first page and no Compare
  filter. Next.js rewrites the history entry of the step it moves to, and that rewrite dropped what the page keeps in
  it; the page's state now goes into the same write. With the live address on, the dataset page could also write the
  step before's filters, and their address, onto that step, leaving two copies of one step in the history: it no
  longer writes on an entry that isn't one of its own. And Escape on a sample that Forward opened again goes Back, as
  it does before a reload.
- **Leaving a dataset's page just after a change goes where you meant, and keeps the change.** The page writes a
  step's address a moment after the step, asking the server for its query text. A link to another page clicked in that
  moment (or Users or Access tokens in the user menu) could be undone by that late write, leaving you on the dataset,
  and the change could be lost from its step. Back to another page could put the dataset's state on that page's entry
  and drop the pages Forward would have gone to; Back or Forward to another dataset, while it was still loading, could
  save that dataset's filters as this one's. Now the move completes, the step keeps the change (Back to it shows it,
  and its address is written then), and nothing is written onto another page's entry or kept as another dataset's
  filters. One exception: on a version's snapshot page, a sample that Previous or Next moved to just before the app
  itself left the page (when a session ends, say) may be missing when you come back; the sample before it shows. After
  a move away that never finishes (for instance Stop pressed during it), the address bar may lag the filters until the
  next move or a reload, so don't share a link from it then; every step still keeps what it shows.
- **An open dataset page follows a field's kind without a reload**
  ([JOBS.md](docs/architecture/JOBS.md#dataset-indicator)). A field written from elsewhere (the SDK, another tab) while
  the page was open never showed in its sidebar; class probabilities, boxes or masks written just as a statistics run
  started showed no Overlays row; and class probabilities rewritten as a classification kept their old kind, each
  until a reload. Now the page notices within about five seconds and asks again for its fields and opened sections:
  the Overlays row appears or goes, the type shown changes, a new field is listed, and the filters and opened sections
  stay. The grid still shows the samples it opened with (an open page does not follow samples written elsewhere).
  Writes of values cost an open page no request, and neither does a statistics run, unless a field shows "Statistics
  pending" (next item).
- **"Statistics pending" no longer stays on an open dataset page after the statistics have counted the field**
  ([JOBS.md](docs/architecture/JOBS.md#dataset-indicator)). A number or datetime field made by a sample's edit, a bulk
  set, an update-mode write or a type change in Dataset Settings showed "Statistics pending" in the sidebar until a
  reload or a filter change, often long after its range was known. Now the page notices within about five seconds of
  the statistics run that counted it and shows its range, with the opened sections, filters and selection kept. A
  page with no pending field asks nothing more than before. Two states that could stay wrong the same way are gone
  too: a field written while a statistics run was under way no longer reads "No compatible range available" until
  the next run, and an append right after a type change no longer shows that one batch's values as the field's
  range: the field stays pending until a run has counted all of it.
- **A dataset's Job history and the Background jobs on System status no longer count a job's steps as attempts.** A
  job that runs in steps, such as image metrics or updating statistics, is picked up once a step, so a healthy run
  read "19 attempts", which looked like trouble. That count is no longer shown. A job that is trying again after a
  step failed says so instead, for example "2 failed tries, trying again (gives up after 6 in a row)", until the job
  gets further or ends.
- **Previous and Next on a version's snapshot page move one sample at every press.** A press about a quarter of a
  second after the one before could show the next sample for a moment and fall back to the one before, or do nothing.
  And after Next and then Back, opening the same sample again showed the next one instead, and put it in the address.
  Back within a quarter of a second of a step now drops that step, as the dataset page does: Forward reopens the
  sample before it.
- **Back after opening a dataset leaves it.** Opening a dataset on its default view, or by a link to a view or to
  filters, could now and then add a second step to the browser's history, at a slow or busy moment: the page looked
  right, but Back stayed on the dataset, showing every sample or the filters the link had replaced, and only a second
  Back left.
- **Next.js 16.5.3**, for the eight advisories Next.js published on 2026-12-15: GHSA-4f2j-f7g9-g3gf,
  GHSA-rq6j-fh97-5944, GHSA-88fg-wmqf-r2vf, GHSA-8887-pcm3-cj28 and GHSA-7v27-pfr2-q832 (high),
  GHSA-v7pf-f7p7-pj9g, GHSA-v3w4-h9c5-whmh and GHSA-ccxq-p9j9-rxm5 (medium). Five need something Freedom Ridge
  doesn't use: Server Actions, middleware, a streaming route handler, a build folder inside `public/`, or a link
  whose target outside input can change. One is in fetching Google Fonts while the frontend is built. The two in the
  image resizer (`/_next/image`, which the app uses only for the logo) need crafted image bytes from a source it
  accepts: 16.5.3 returns TIFF images unchanged instead of resizing them, and a PNG unchanged when a side is over
  65,535 pixels. `sharp`, which does the resizing, moves to 0.35.6 with it. Next.js also installs its new
  `@next/safe-image-optimization`, which stays off unless `experimental.imgOptSafeMode` is set; Freedom Ridge doesn't
  set it.
- **transformers 5.25.1 and docutils 0.23.1**, for advisories published in December. GHSA-p9cj-vqc4-6qf6
  (transformers) is in the `transformers serve` command, which Freedom Ridge doesn't run. transformers 5.25 requires
  two more packages, `kernels` and `tomlkit`, and by default downloads compiled code from the Hugging Face Hub for a
  model loaded straight onto a GPU. Freedom Ridge turns that off for every model it loads
  ([DEPENDENCIES.md](docs/DEPENDENCIES.md#hub-kernels)), and the CLIP embeddings it computes on the CPU are the same as
  with 5.22.2, value for value. The SDK's `embeddings` extra now asks for transformers 5.21 or newer, as its other
  extras do; before, it took any version sentence-transformers accepts. GHSA-c3cf-rq9c-2hg9 and GHSA-v94f-35v7-v735
  (docutils) are in its LaTeX and HTML writers, used here only by a packaging tool. Pillow's GHSA-rr9w-vmjp-9cg9
  (`ImageMath`, which Freedom Ridge never calls) has no fixed release yet and is accepted until one ships
  ([DEPENDENCIES.md](docs/DEPENDENCIES.md#known-audit-exceptions)).
- **An index review no longer fails when a table or an index is dropped while it runs**
  ([JOBS.md](docs/architecture/JOBS.md#index-advisor-the-review)). Deleting a dataset leaves a table behind that the
  server drops within a minute. A review that ran just then, or just as an index was removed, could fail with "could
  not open relation with OID …" or a message such as "sequence item 0: expected str instance, NoneType found", and a
  weekly review that failed this way was not tried again until the next week. A review could also succeed and list an
  index that was already gone, or say an index was needed for a foreign key of a table that was gone. Now the review
  finishes, and leaves out whatever it finds already dropped when it reads it. Removing an index in the Indexes panel
  just as its table is dropped answers that there is no such index, not with an internal error.

## 3.2.0 (2026-12-16)

A compute worker can compute image metrics, so a long run's computing moves off a small server. Creating a dataset
says what it waits for, and a vector index build no longer blocks it. Where compute work is left to compute workers,
the Schedules tab says when nothing can run a map re-fit, an administrator can run one on the server, and a re-fit no
worker starts within 12 hours is cancelled. A dataset's jobs start in the order they were asked, and the Jobs panel
says what a waiting job waits for. A reload just after a filter change keeps the filter, and a server without AWS
credentials no longer pauses at its first S3 read. One migration, `0048`, applied as usual (Upgrade notes).

### Upgrade notes

- **An index for the order of a dataset's jobs** by migration `0048_lane_order_index.sql` (a partial index of the
  queued jobs that never started); apply it with `scripts/apply_migrations.sh` as usual.
- **Upgrade the server before a compute worker's SDK** if the worker is to take image metrics. A 3.2.0 worker started
  with `--kinds map_refit,image_metrics` against an older server says "This server takes no image metrics from
  workers; taking map re-fits only." and goes on with map re-fits.

### Added

- **A compute worker can compute image metrics** ([DOCKER_DEPLOYMENT.md](docs/DOCKER_DEPLOYMENT.md#image-metrics)).
  A worker started with `python -m fridge.worker --kinds map_refit,image_metrics`, connected and free, whose owner may
  edit the dataset, takes a run's units over from the server, so a run of days on a small server takes about an hour
  on a machine with many cores. The server checks each answer and writes it as its own, and computes any unit no
  worker takes within a minute or a worker stops or loses. Objects in S3 and MinIO reach the worker by links signed for
  that object alone that live ten minutes at most; local files and `gcs` go through the server. Nothing changes on a
  deployment until such a worker connects: the job runner computes image metrics whatever `JOB_RUNNER_PLACEMENTS` says
  (it governs map re-fits only), a worker started without the kind takes map re-fits only, as before, and on-demand
  machines never take image metrics. A worker registered for image metrics alone does not count as one that can run
  a map re-fit (a queued re-fit's lane, its 12 hours, "nothing can run a map re-fit").
- **The Schedules tab says when nothing can run a map re-fit**
  ([DOCKER_DEPLOYMENT.md](docs/DOCKER_DEPLOYMENT.md#sizing)). Where compute work is left to compute workers, no
  worker is connected and on-demand workers are off, Run now answered "Queued" and nothing ever ran the job. Now the
  tab says so at its top and in a re-fit schedule's form, to who can edit in the dataset, and so does Run now's
  answer, with the 12 hours after which such a re-fit is cancelled. Run now still queues it: a worker may be about to
  come.
- **Run on this server**: an administrator can run one map re-fit on the server's own job runner, from its schedule's
  row, where compute work is left to compute workers (`POST …/schedules/{id}/run` with `{"on_server": true}`). Every
  step runs in the job runner, within the memory the job runner may use (`JOB_RUNNER_MEMORY_LIMIT` in Docker), and a
  re-fit of that map waiting for a compute worker that has not started is cancelled for it. Where the runner cannot
  contain a fit (in Docker, without `JOB_RUNNER_MEMORY_LIMIT`), administrators see why instead; a map too large for
  that memory is refused with both sizes. A schedule's timed runs stay compute work.

### Changed

- **The Open Images and COCO demo importers write an image's masks as one `masks` list** (`examples/`) of the
  instance masks 3.1.0 added, in place of a `Segmentation` field per mask (`instance_mask_000`, `crowd_mask_000`, …)
  and Open Images' `mask_instances` list. Each mask has its own black-and-white PNG and its `label`. An Open Images
  mask carries its BoxID as `id` and its box as `detection_id`, and under `attributes` every box at its bounds as
  `detection_ids` (more than one when boxes repeat), `predicted_iou` and `clicks`; a box lists its masks in
  `mask_ids` (in place of `mask_fields` and `mask_box_ids`). One larger than its stored image is shrunk to the image's
  size, unless that would leave it empty.
  A COCO mask carries its `detection_id`, and `is_crowd` under `attributes`. A dataset imported before keeps its old
  fields until they are deleted; an import run again with `--on-duplicate update` rewrites each image it updates
  whole, with `masks` in place of them.

### Fixed

- **A reload just after a filter change opens on that filter**, as a reload at any other moment does. Within about
  half a second of the change, while the address was being rewritten for it, a reload could open the dataset without
  the filter, and drop it from the filters saved for the dataset too.
  A reload within about a third of a second of the change still opens as before that change.
- **A server without AWS credentials no longer stops for about two seconds** at the first picture it reads from S3
  after a start, at the on-demand workers' Check and at the storage page's Test. Looking for credentials that aren't
  there takes that long, and it held up every other request meanwhile; now only the request that needs them waits.
- **A dataset's jobs start in the order they were asked**
  ([JOBS.md](docs/architecture/JOBS.md#execution-contract), "Claiming"). Two jobs of one dataset's lane (a bulk edit,
  then a revert of it; a concept's rescore, then a bulk edit filtered by that concept) could start the other way
  round: when two of the runner's slots claimed at the same moment, or when the first was for a compute worker and
  the server's runner took the second. Now a job that hasn't started waits for the earlier ones of its lane, whoever
  can take them. A job of a kind this version can't run, one asked to be cancelled, and one waiting for another
  job's index build or map fit still hold nothing.
- **The Jobs panel says what more waiting jobs wait for**: "for an earlier job on this dataset to start", naming that
  job as the panel names jobs ("Waiting for an earlier job on this dataset to start (Updating statistics)"; a job's
  status gives its kind as `waiting_for_kind`), "for a compute worker" (where compute work is left to compute
  workers; where none is connected and on-demand workers are off, it says so and that it is cancelled if none starts
  it within 12 hours), "for database restore recovery to finish", "for another index build to finish" while an array field's
  index is being built, and, for a job this version can't run, that it waits for a version that can.
- **Where compute work is left to compute workers (`JOB_RUNNER_PLACEMENTS=server`), a map re-fit no worker starts
  within 12 hours is cancelled**, as a fit no worker claims already was, and the old map stays. Until then it holds
  its dataset's maintenance jobs behind it only while something can start it: a compute worker connected (heard from
  in the last minute and a half) or on-demand workers on. With neither, those jobs run as before and the re-fit waits, saying
  that nothing will start it ([DOCKER_DEPLOYMENT.md](docs/DOCKER_DEPLOYMENT.md#sizing),
  [On-demand compute workers](docs/ON_DEMAND_WORKERS.md#how-it-works)). Only time spent waiting for nothing but a
  worker counts; while nothing can start it, that includes the time its dataset's later jobs ran past it. On one
  machine, where the server's runner fits maps itself, nothing changes.
- **Creating a dataset says what it waits for.** A new dataset's vectors table must be attached beside the others,
  which needs locks an index build on the samples, a database cleanup (VACUUM, or the automatic one) or a long
  transaction holds for as long as it runs. While one does, the Create Dataset dialog keeps Create disabled and says
  which one and for how long ("An index is being built on dataset 'coco-val2017', field 'license' (40%, 2 min)"),
  and lets you create when it ends. A creation that still meets one is refused with that sentence instead of "the
  server is busy" (`create_dataset` in the SDK raises with it). A vector index build no longer blocks creation at
  all.
- **The database image builds again.** The PostgreSQL apt repository keeps only the newest few PostGIS builds, and
  dropped the one the image pins, so a fresh build failed. The image now also reads the repository's archive, which
  keeps every build: the same PostgreSQL 18.6 and PostGIS as before.

## 3.1.0 (2026-12-06)

Writes are held to each field's type: a value that doesn't fit its field is refused (422) instead of stored, and the
upgrade makes the values already stored fit. A field can hold a list of instance masks, each with its label, drawn in
the sample view and in the grid. Image metrics can be computed on the server, as a job started from Dataset Settings or
the SDK. The web app asks a read again after a network error; a mirror's images count as media at its primary; the
server's media cache no longer keeps a damaged copy of a picture; a dataset you may not open shows only its message.
Two migrations, `0046` (with the app stopped) and `0047`, and a compose change for the job runner (Upgrade notes).

### Upgrade notes

- **Stored values are made to fit their types** by migration `0046_stored_values_fit.sql`, applied with
  `scripts/apply_migrations.sh` with the app stopped (step 4 of [Upgrading](docs/UPGRADING.md#stored-values-made-to-fit-their-types-migration-0046)).
  A value that converts is converted where it lies; a field whose values another type takes as they are takes that
  type (a promoted one loses its index, and its display type and overlay are forgotten); a field no one type takes (a
  list among texts) is left as it is and named. The runner prints a line a field. It reads every sample, and rewrites
  only the rows that hold a value to convert; a read-only query in the upgrade notes lists beforehand what it will do,
  and another finds a field's stray values. Followers fetch a primary's repair at their next sync.
- **A third job lane** (`background`, for the image metrics job) by migration `0047_background_lane.sql`, which only
  widens the two lane checks; apply it with `scripts/apply_migrations.sh` as usual.
- **The job runner reads sample files now**: in `docker-compose.prod.yml` it gets the backend's storage settings
  (`STORAGE_TYPE`, `S3_BUCKET`, `S3_REGION`, one list for both services) and a quarter of the page's CPU weight: every
  service now says its CPU shares, 1024, and the job runner `JOB_RUNNER_CPU_SHARES` (default 170), in
  `docker-compose.try.yml` (what `npx freedomridge` runs) too. A deployment of its
  own that starts the job runner gives it the same storage settings as the backend, or every `s3://` sample of a
  dataset served by them counts as not readable. A deployment that computes metrics should set
  `JOB_RUNNER_MEMORY_LIMIT`: without it an image between the memory free and the most the runner can have waits two
  minutes before it is counted short of memory ([DOCKER_DEPLOYMENT.md](docs/DOCKER_DEPLOYMENT.md#cpu-and-memory)).
- **A primary's proxy configuration is rendered and loaded again** for a mirror's images to get the media limits
  (below): after the upgrade, `docker compose -f docker-compose.prod.yml up -d --no-deps --force-recreate nginx` on the
  primary ([Upgrading](docs/UPGRADING.md#primaries-and-followers)). The primary's release brings it; a follower that
  upgrades alone gains nothing from it. A primary behind a proxy of its own gives that path
  (`/api/follower/datasets/{id}/samples/{sid}/media`) its media limits there.
- A rename's or a clone's job judges what each of its units copies by the target's type, so a job asked for before
  this release whose source the upgrade gave another type fails at its next unit (that unit writes nothing; discard
  the job).

### Added

- **New: a request that adds samples may name the types of its fields** (`field_types`; the SDK's
  `add_samples(..., field_types=...)`, [SDK.md](docs/SDK.md#a-value-must-fit-its-fields-type)). A field with no type
  yet takes the one named, whatever the batch holds, so an importer's fields are typed alike in every batch, and
  naming `number` stores a CSV column's `"4"` as 4. `add_samples_from` and
  `python -m fridge.sync_between_instances` name the source's types with each batch, so a copy's fields have the
  source's types in whatever order its samples are written. The iNaturalist and OSV-5M demo importers name theirs
  with each batch, in place of retyping their fields after the import.
- **New: one field holds a list of instance masks, each with its label**
  ([SDK.md](docs/SDK.md#lists-of-instance-masks)), as a box field holds boxes: `[{"maskPath", "label", "id", ...}]`,
  written with the SDK's new `InstanceMask` and `InstanceMasks`, in place of a field per mask. The field is one row
  under Overlays with one eye, and `<field>.label` is a field of the sidebar, the filters and the query language. The
  sample view draws every mask in its label's colour (a box's colour for that label), in one canvas of the image's
  size, the smaller of two masks that overlap on top, and lists the masks in the properties panel, each with a dot
  that hides it and a mark when it cannot be drawn. Masks may each be a file of their own, or packed several to an
  8-bit gray picture, each with its `pixel_value`; the docs give a recipe for packing.
- **New: the grid draws these masks** in its cells, the picture the sample view shows at the cell's size, once each
  cell's image has loaded. A page asks for at most 16 mask files at once, the cells on the screen first, each file
  once a cell; the files are decoded and painted in background workers, so loading masks makes no long pause.
  Scrolling with masks on is heavier than with them off (each cell's masks are a canvas the browser composes): on a
  large screen full of cells a scroll step can take up to about a tenth of a second. A cell with a
  mask it does not draw (its file could not be loaded, its element cannot be drawn, or it is packed where the browser
  cannot read packed pictures exactly) shows one small mark, whose hover text counts them by kind. A sample opened
  over a grid still loading goes first: the grid waits until the sample's masks are drawn. A version's grid, the
  version page's own included, draws the version's lists.
- `InstanceMask` refuses (`ValueError`) an `id` that is neither text nor a whole number and a `pixel_value` that is
  no whole number from 1 to 255: masks the app would mark as ones it cannot draw.
- **New: a box with a mask.** `Detection(..., mask_path=...)` writes a box that names its mask's picture; the box
  field stays a box field in everything, and the sample view draws each box's mask in its colour, under the boxes.
- **New: `element` in the media route.** `GET /api/samples/{id}/media?field=<field>.maskPath&element=<id>` answers
  the file of the mask of that list whose `id` is `<id>`. A mirror passes it to its primary, so a mirror shows these
  masks only when its primary runs this release ([FOLLOWERS.md](docs/FOLLOWERS.md)).
- **New: image metrics as a job on the server** ([DATASET_MANAGEMENT.md](docs/DATASET_MANAGEMENT.md#image-metrics),
  [SDK.md](docs/SDK.md#image-metrics-here-or-on-the-server)). Dataset Settings > Image metrics (a new tab), `POST
  /datasets/{id}/image-metrics` or the SDK's `compute_metrics(on_server=True)` start a run that computes the eight
  numbers (brightness, blurriness, contrast, entropy, salt_and_pepper, saturation, pct_underexposed, pct_overexposed)
  for the dataset's images and objects, each from its own file, read as the app shows it with the dataset's storage
  configuration: no Python and no direct file access are needed. Progress and Cancel are in the Jobs indicator; the
  sidebar shows the new fields with their ranges when it ends. By default a run fills in what is missing and never
  overwrites a number that is there; "compute again for all" overwrites. Videos and audio files are never read; a file
  that is no image, missing, refused, too large for the server or out of the server's reach is left alone and counted
  (an image whose computing takes its process down or outlasts a step, or whose read does, is computed again alone, and
  counted if it fails there: it never fails the run; an object whose bytes alone are more than the server's memory
  can hold is not read at all), and the run's result names the first twenty of each. An image that needs more memory
  than is free while the server is busy waits for it, two minutes an image (not counting while a map fit runs on the
  server; the tab says it is waiting for memory), and is then counted as short of memory, for a later run; one whose
  header shows it is larger than the image reader takes is counted at once, never waited for. One run a dataset at a
  time, which
  any user with edit level may cancel; while it is unfinished, a rename or a clear of one of the eight fields, or a
  rename or clone onto one, is refused (409). It runs in a new job lane, `background`, so no other job of the dataset
  waits for it, and computes at the lowest CPU priority within a memory budget. A mirror refuses it: run it on the
  primary, and the numbers arrive with the next sync (every number written is a change the mirrors sync).

### Changed

- **A change in what a write accepts: a value must fit its field's type**
  ([SDK.md](docs/SDK.md#a-value-must-fit-its-fields-type)). A field keeps the type its first write gave it. A value of
  another kind is converted where nothing is lost (into a number field, a text written as a plain decimal number:
  `"4.50"` is stored as 4.5; into a yes/no field, `"true"` and `"false"`) and refused where something would be. A
  refused request writes nothing and answers 422 `value_does_not_fit`, naming each field at fault with its type, how
  many values and one sample; the SDK raises `fridge.FieldTypeError`, a `requests.HTTPError` with `.fields`.
  **Writes that passed before are refused now.** The commonest, from CSV files: `""` sent to a datetime field was
  stored, and is refused. Retrying won't pass: change the field's type, or clear the field, or fix the data. An
  importer that sends batches has written the batches before the refused one. Before, such a value was stored, a
  statistics refresh listed it, and from then on every add of the field failed with `invalid input syntax for type
  json`; a number field's listed values now hold numbers only. Also: a value sent back as the sample stores it is
  not judged, so a sample can still be saved; a bulk set job is judged when it is asked for, and its request gives a
  new field its type; of two writes that first give a field a type at once, one gets a 409 that the SDK retries; a
  rename or a clone with `overwrite` is refused (422 `overwrite_does_not_fit`) when a value the target keeps doesn't
  fit the type it takes; a type change by hand is refused while a bulk job on the dataset is unfinished; a quality
  score is refused into a field that exists and isn't a number field; a bulk job's units judge what they write, and
  one that meets a field given another type meanwhile fails the job, which can only be discarded.
- **A type change by hand converts what converts, or is refused**
  ([SDK.md](docs/SDK.md#a-value-must-fit-its-fields-type)). `set_field_type` and Dataset Settings > Fields now keep the
  rule for what is stored: a value that converts to the new type is converted (texts like `"4"` to numbers), and a
  value that neither fits nor converts refuses the change (422 `type_change_refused`, with the count and one sample),
  nothing changed. Before, it changed the record and rewrote nothing, so a text field declared a number kept its
  texts, a way into the fault above. To `unknown` it is refused while the field holds a value (clear it instead). A
  change with values to convert on a dataset of more than 1,000 samples runs as a job that converts first and changes
  the type last; until it
  ends the field takes no other write (a 409 the SDK waits on), and writes of other fields go on. The settings page
  shows the refusal's reason, and while such a job runs, that it does.
- **A version restore ends with every stored value fitting its type**, as the upgrade leaves a database (Upgrade notes): its
  answer adds `repaired` and `left`. A restore that would change an indexed field's type, or bring back a value its
  index refuses, answers 409 `restore_needs_index_removed` before anything changes.
- **Changed: with any overlay on, a grid cell's image still loads lazily and is asked for again when a load fails**,
  as with none on. With an overlay on it loaded at once, on screen or not, and one failed load left it blank.
- A single mask (`{"maskPath": ...}` in a field) is read, listed, coloured and drawn as before. A list of
  `{"maskPath", "label"}` stored before this release, which was read as classifications (text badges), is now drawn as
  masks; the dataset's fields read it as a masks list after its first write or a full statistics refresh.
- **The SDK computes image metrics with numpy and Pillow only.** `fridge.compute_image_metrics` gives the same numbers
  as before, bit for bit, without OpenCV; the `metrics` extra installs nothing more (it stays a valid name).
- **`compute_metrics()` on the caller's machine follows the server's rule**: it skips a sample none of whose eight
  keys is missing (before: any sample with `brightness`), writes only the keys a sample lacks (before: all eight, over
  a typed `brightness`), and refuses with `fridge.FieldTypeError` before reading an image when one of the eight fields
  exists with another type (before: it wrote numbers into a text field).
- **Every read the web app makes is asked again after a network error.** Most of the app already asked a lost read
  again 3 times over 7 seconds; the rest failed at once and stayed failed until a reload. Now the grid's pages, the
  map's fits (to the selected samples, to a region, to a drawn polygon, Zoom to Data), the embeddings map's lookups,
  the searches, a concept's step buttons, Find Duplicates, Sparse Sample, the export, the tag dialog's counts, the
  count before a version is reverted, the Saved Views list and the stage editor's query text are asked again as the
  rest of the app is: after no answer, a body cut short, a 5xx or a 429, up to 3 more times after 1, 2 and 4 seconds;
  any other 4xx is an answer. A read no longer wanted (the grid's view changed, a fit's polygon deleted) is not asked
  again, and a late answer for it is dropped: a polygon deleted while its extent was asked for never moves the map.
  Nothing of a failure a later try mends is shown or written to the console. A long action (promoting a field, a
  concept, a field's type) follows its job through lost polls, 5xx and 429 answers until the job ends; only the job's
  end or another 4xx fails it, so a server restarting while its job runs no longer fails the action. The sample view's picture
  and the duplicate and concept thumbnails are asked for again as a grid tile is (3 more times after 0.8, 2 and 5
  seconds), and the thumbnails then show the grid's "Unavailable" tile instead of a broken picture; the heatmap, the
  single mask and the class probabilities take the same tries. A request that writes is never asked again. This gets
  through a few seconds without the server, not a release (about half a minute): through a release the app shows
  errors as before and a reload mends it.

### Fixed

- **A mirror's images count as media at its primary** ([FOLLOWERS.md](docs/FOLLOWERS.md#reaching-the-primary)). A
  mirror asks its primary for an image it can't read itself, and the primary's proxy counted those requests under the
  general API limit (50 a second, 150 at once, the rest refused at once). A dense grid on a mirror asks for hundreds of
  thumbnails within seconds: the primary refused about two thirds of them, tiles stayed blank for seconds or ended
  "Unavailable", and the mirror's own sync was refused meanwhile. The proxy now gives those requests the
  primary's own media limits (`ops/nginx/media.conf`: 200 a second, up to 3,000 waiting their turn, 512 connections),
  and every other request a follower makes keeps the general limit. All of one mirror's viewers, and any other client
  at its address, share one budget at the primary. A mirror sends at most 100 image requests at once a backend worker,
  so with up to 5 workers it stays under the 512 connections.
- **A mirror passes a busy primary's refusal on as a refusal.** When the primary answers an image request with 429 or
  503, the mirror answers with the same status, `Cache-Control: no-store` and a `Retry-After`: the primary's when it
  is a whole number of seconds from 1 to 300, otherwise 10. Before, it answered 502. It keeps nothing of the refusal,
  as before. The SDK waits out a 429 and asks again by itself, but not a 503.
- **A picture or a mask could be kept empty or cut short in the server's media cache**
  ([Upgrading](docs/UPGRADING.md#the-media-caches-damaged-files-310)). When a browser left while the server was
  sending it an image from S3 (a page closed or scrolled on, a network change), the copy the server keeps of it could
  be saved empty (a mask, a small picture: up to 128 KiB) or cut off at a whole number of MiB (a larger picture), and
  was served that way from then on until the cache dropped the file: a broken picture ("The source image could not
  be decoded"), or failing thumbnails. A mirror could keep such a file from its primary. The copy is now ended by the
  answer itself however the answer ends, and kept only when its size on disk is the object's length. An empty file
  found in a cache is read again from storage, and a copy whose size is a whole number of MiB is checked against
  storage's length before it is used: files already damaged heal on their first read. A stop or a restart no longer
  leaves temporary files behind in the cache, and a browser leaving early no longer makes a later request for another
  image fail with 502.
- **A dataset you may not open, or one that doesn't exist, shows only its one message.** Its panels are refused too,
  and a refusal that came back before the dataset's own showed for a moment: the grid's panel with "Access denied for
  this dataset", a line about a job and a Retry button that could not help, the histogram's and the map's Retry, the
  duplicates' failure, "Count unavailable" in the top bar. A panel now shows a failure of its own only once the
  dataset itself has answered; until then it shows that it is loading. On a dataset you can open, a panel's failure
  shows as before. The panels ask for what they need as they did, at once.

## 3.0.0 (2026-11-27)

A major version: the server and the SDK must both be 3.x, and the upgrade starts from 2.14.0. Filters now read one
way everywhere: a sample with no value for a field never matches a comparison of it, `is null` means no value for
every list, and the new `is empty` and `is not empty` find an empty list; a list field kept in a column of its own can
hold never set apart from `[]`. These change what some existing filters find (Changed). Also: the sidebar lists a
field's values whichever kind of row has the field, a drawn polygon may be at most 10 turns of the globe wide, and the
demo importers write one field per fact. One migration, `0045`.

### Upgrade notes

- **Upgrade from 2.14.0: the migrations before it are squashed into a new baseline**
  ([From a release before 2.14.0](docs/UPGRADING.md#from-a-release-before-2140)). `0001` to `0044` are now one baseline
  schema, 2.14.0's, which the ledger records as `baseline_2.14.0.sql`. On a 2.14.0 database `scripts/apply_migrations.sh`
  first records it in place of the ledger's 45 rows (the 1.0.0 baseline and its 44 migrations), changing no table, then
  applies the migrations since. A database from an older release is refused before anything changes, and
  `/api/health` answers 503 saying so: upgrade it to 2.14.0 first, then to this release. A backup taken before 2.14.0 is
  restored with the 2.14.0 checkout first. The launcher (`npx freedomridge`) upgrades a folder from 2.14.0 only and
  otherwise says to run `npx freedomridge@2.14.0` first.
- **Upgrade the SDK with the server.** A 3.x server refuses a 2.x SDK (426, naming the version to install), and the
  3.x SDK refuses a 2.x server: run `pip install "freedomridge==3.0.0"` on every machine that uses the SDK against an
  upgraded server, compute workers (`python -m fridge.worker`) included. A primary and its followers talk through the
  follower API, not the SDK, and are still upgraded one at a time, in either order
  ([Upgrading](docs/UPGRADING.md#primaries-and-followers)); the list field item under Changed says what a follower on
  2.14.0 shows meanwhile.
- One migration, `0045_list_columns_hold_never_set.sql`, applied with `scripts/apply_migrations.sh` (step 4 of
  [Upgrading](docs/UPGRADING.md)). It changes no row: it takes the default off each list column, waiting at most 2 s
  for a lock; if it gives up, nothing has changed: run step 4 again.

### Added

- **New: `is empty` and `is not empty`, and `is null` means no value for every list in a field**
  ([FILTER_QUERY.md](docs/FILTER_QUERY.md#no-value-and-an-empty-list)). `is null` finds the samples with no value for
  a field: no key, or `null`, a field never looked at. An empty list written in a field is a value (looked at, nothing
  found), which `detections is empty` finds; `detections is not empty`, its `NOT`, finds the samples whose
  `detections` has a value that isn't an empty list, and a sample with no value matches neither. So every sample is in
  exactly one of `is null`, `is empty` and `is not empty`, and `detections.label is null` reads as the item above says.
  A list of labels has no key to look for, so `detections.label exists` and `not exists` now answer as its
  `is not null` and `is null`, on one sample as through the page's wrapping: on one sample `not exists` showed the
  samples with a detection that has no label, and `exists` didn't show an empty list. `segmentation.labels exists` and
  `not exists`, which matched no sample, answer the same way.
  The filter text, the JSON filters (`is_empty`, `is_not_empty`), every reader of a filter, the app's query builder,
  the SDK (`s.detections.is_empty()`, `detections__is_empty=True`) and the assistant take them. `is empty` reads any
  metadata key sample by sample, and is refused (400) on the built-in fields, `location` and a path through a list:
  `detections.label is empty` names `detections is empty` instead. **Tags don't change**: a sample with no tags has no
  value for `tags`, so `tags is null` still finds the untagged samples, and `tags is empty` finds the same ones; the
  same holds for `@local.tags`. A list field kept in a column of its own answers as a list in a field does (the next
  item). Nothing saved is rewritten. An older
  server, or a mirror on an older version, refuses a filter with the new tests (400 `Unknown filter operator`), except
  on `segmentation.labels`: there it answers `is empty` and `is not empty` with no sample and no error. A patch search
  a primary relays to a mirror on an older version is refused there with any of them. A mirror on an older version
  reads `detections.label is null` the old way until it is upgraded. On a dataset without
  objects of a million samples the new tests measured 0.87 to 1.10 times the absence test of the same field, and
  `detections.label is null` 0.44 times its time before (a count: 230 ms where it was 525 ms).

### Changed

- **A change in behaviour: a sample with no value for a field never matches a comparison of that field, and never
  matches the `NOT` of one, on every dataset and through every reader** ([FILTER_QUERY.md](docs/FILTER_QUERY.md#operators)).
  Only `is null` and `not exists` find it. Before, three places kept the samples with no value, and now show fewer
  rows:
  - on a dataset without objects, and in any filter read on one sample (the SDK, the API without the page's wrapping,
    a version's query), `colour != "red"`, `colour not in (...)` and `NOT (colour = "red")` kept the samples with no
    `colour`, or a `null` one; a `NOT` around several fields kept the samples missing any of them;
    `not concept "x" > 0.62` (the Concepts panel's exclude) kept the samples the concept has no score for, a sample
    added since the concept was last scored included; `detections.label != "car"` kept the samples with no
    `detections` and those whose detections have no label, and the `NOT` of an element match the samples with no
    list;
  - an excluded place (`location not within`, a map region or a drawn polygon excluded, `NOT (location within ...)`)
    kept the samples with no location, and an excluded lasso the samples with no point on its map;
  - `tags not in ("rejected")` (and `tags != ...`, `NOT (tags in ...)`) kept the samples with no tags, and so did the
    same test of a list field kept in a column of its own and of `@local.tags`.

  An empty list written in a field is a value, so a `NOT` shows its sample: `detections.label != "car"` and the `NOT`
  of an element match keep a sample whose list is empty. A sample with no tags has no value for `tags` (and the same
  holds for `@local.tags`): every sample holds them, the empty list until a tag is written. A list field kept in a
  column of its own is a list in a field like any other, and can now hold no value apart from `[]` (the item on list
  fields below). To keep the old meaning, write the samples with no value out:
  `colour != "red" OR colour is null`, `tags not in ("rejected") OR tags is null`, `location not within "US-KS" OR
  location is null`. The filter text now takes `location is null`, `is not null`, `exists` and `not exists` for that.
  `detections.label is null` (and the same test of any list of labels) now shows the samples with no list, a `null`
  one, or detections none of which has a label, and `detections.label is not null` those whose list is empty or holds
  a label: the samples a comparison of the labels can show (the next item). `is null` showed the samples with a
  detection that has no label. A value of another kind than the one compared is still a value: `n != 2` keeps a
  sample whose `n` is the text `"abc"`. **Saved views, links and the dataset's default view are not rewritten**: they
  keep their filters and read them by the new rule, so one that used `!=`, `not in`, an excluded region or a concept's
  exclude may show fewer samples. A mirror on an older version reads the old way (including a patch search its
  primary relays to it) until it is upgraded. The assistant's tools follow the same rule; `concept_preview`'s `remove`
  keeps only the scored images at or below the cut on every dataset. The SDK's filter of a similarity result
  (`sort_by_similarity(...).filter(...)`) is read by the server now, in one request for the results' ids (one per
  1,000 results), and shows what the same filter shows anywhere, in the results' order with their distances. Before,
  it read the filter in Python: it compared `tags` as a whole list, read only the first part of a `NOT`, and read
  `distance`, which is no field of the dataset and is refused now (`NotImplementedError`: compare `sample.distance` in
  Python). On a dataset without objects of a million samples the readings this changes measured 0.87 to 1.21 times
  their time before (a count of `NOT (a = x AND b = y)`: 82 to 98 ms). On a dataset with objects of a million rows an
  excluded lasso now has to find which rows have a point on the map: about 0.15 to 0.45 s more per reading, the first
  page 0.14 to 0.66 s where it was 0.02 to 0.30 s. An excluded region or drawn polygon there measured up to about
  twice its time before on some readings.
- **A change in behaviour: a list field kept in a column of its own can hold no value apart from the empty list**
  ([SDK.md](docs/SDK.md#list-fields-in-a-column-of-their-own), [FILTER_QUERY.md](docs/FILTER_QUERY.md#operators)).
  Such a field (`dataset.create_array_field(...)`, `POST /api/datasets/{id}/array-fields`, the owner's
  `inferred_tags`) is now read as a list in a field: never set is no value, `[]` is a value (looked at, nothing found).
  - **A sample written without the field holds no value for it, where it held `[]`.** `null` is taken for it where it
    was refused (422): on a new sample it is never set, on an update (`PATCH`) it unsets the field. The columns lose
    their default (migration `0045`, a change of the catalog only, a few milliseconds whatever the table's size; it
    waits at most 2 s for its lock behind a long query, and if it gives up the upgrade stops with nothing changed:
    run it again); `tags` and `@local.tags` keep theirs and don't change at all.
  - **What comes back:** the samples query, a version's rows, a mirror's sync and the assistant's samples give a field
    never set as `null` under its name, and `[]` for the empty list. The SDK's sample gives `None`
    (`sample.inferred_tags or []` treats the two alike), never writes back a `None` it read, and leaves a `None` field
    out when it adds a sample. The app's sample view leaves a field never set out. The app's CSV export writes an
    empty list as `[]` where it wrote an empty cell, for a list in the metadata too; no value, and tags with none,
    stay an empty cell.
  - **Filters:** `inferred_tags is null` and `not exists` find the samples never set, `is empty` those holding `[]`,
    `is not null` and `exists` both; `inferred_tags not in ("car")` and `NOT (inferred_tags contains "car")` show the
    samples whose list is there, empty or not, without `car`. Until now they were read as tags are (an empty list was
    no value). The sidebar now offers its "(no value)" tick for such a field, for the samples never set.
  - **Rows written before keep `[]`**: a sample that held `[]` holds it still, so a `NOT` shows it and `is empty`
    finds it, and `is null` doesn't. No row is rewritten by the upgrade.
  - **Adding a sample again** with `on_duplicate="update"` and without the field keeps its list, whatever the other
    samples of the request name; it got `[]` when another sample of the same request named the field. `null` for the
    field unsets it, as on an update (the SDK's `add_samples` leaves a `None` out, so through it the list is kept).
    (A metadata key left out is still removed: a list field is a field of the dataset, not a key of the sample's
    metadata.)
  - **Adding a field another dataset made first** makes the dataset's samples from before never set: their `[]`, the
    old default, is set to no value before the field is the dataset's (lists with elements are kept). Within the call
    for a dataset of up to 1,000 samples; otherwise in a job (`list_field_registration`), during which the field isn't
    listed, a write that names it gets a 409 with `Retry-After` and `X-Job-End-Seconds` (the SDK keeps retrying until
    then), and a version can't be restored. On a table of 2.1 million rows of about 950 bytes, a million samples took
    215 s and wrote 10.9 GB of WAL, and the table and its indexes grew 1.18 GB (space reused later, not given back);
    100,000 samples took 22 s, 1.5 GB, 0.14 GB. A dataset that had the field under an older version, lost it and adds it
    again gets the same: its empty lists from before become never set.
  - **A version's restore** writes a list field only where the version had it as the dataset's: one the dataset added
    since is never set afterwards (a version made before versions recorded the dataset's fields counts a field as the
    dataset's when it was added before the version). Before, a restore wrote every list column of the server and kept a
    list written since. **Every reading of a version takes a list field the same way**
    ([SDK.md](docs/SDK.md#list-fields-in-a-version)): the status of which version the dataset is at, the diff of the
    live samples against a version and its lists of changed samples, the compare of two versions (each by what it had),
    and a version's samples as browsed, queried, filtered and counted. So after a restore the diff against the version
    restored is empty, where it could count samples modified by a list column the dataset doesn't have; and after a
    dataset adds a field another dataset made first, no version from before reports its samples modified, where every
    sample whose `[]` became never set was, and the version's rows give the field as `null` where they gave `[]`. A list
    column the dataset neither had at the version nor has now is no longer compared, nor given back with the version's
    rows.
  - **Mirrors and older SDKs:** the primary sends `null` for never set; a mirror on an older version stores `[]` for it
    until it is upgraded. An older SDK reads `null` as `[]`: its `save()` writes back every list it read, and its
    `add_samples_from` copies never set as `[]`, so a script on an older SDK that loads and saves samples, or copies a
    dataset, turns never set into `[]`: **upgrade the SDK with the server.** The SDK against an older server leaves a
    never-set field out when it adds a sample (that server stores `[]`); unsetting a field there gets its 422.
    `python/fridge/sync_between_instances.py` now sends `[]` and leaves never set out (it dropped both). A sync from
    FiftyOne written outside this repository should do the same: send `[]` for an empty list and leave out a field that
    is `None`.

  On a million samples with such a field (half never set, a quarter `[]`, a quarter with elements) in a table of two
  million, the first page and the count of `not in`, `NOT (... contains ...)`, `is null`, `is not null` and `is empty`
  measured 0.86 to 1.15 times their time before (counts 170 to 190 ms), and an ingest of 10,000 samples without the
  field 0.90 times (3.4 s where it was 3.7 s). Adding 10,000 samples again with `on_duplicate="update"` (in requests of
  1,000, every second sample or every one naming the field, all there already or none) measured 1.02 to 1.05 times (2.6
  to 3.0 s); a request in which samples send `null` for the field takes one statement more (every second of 10,000
  samples there already: 3.7 s, where 2.9 s naming a list). On a version of 100,000 samples with two such fields, the
  status, the diffs, the lists of changed samples and the version's pages, queries and counts measured 0.75 to 1.07
  times their time before.
- **A change in behaviour: a drawn polygon may be at most 10 turns of the globe wide (3,600 degrees), where 2.14.0 took
  60** ([SDK.md](docs/SDK.md#geospatial-filtering)). A `geo_polygon` (or its exclusion) whose longitudes span more than
  3,600 degrees is refused with a 400 that names the limit; one spanning exactly 3,600 degrees is answered. No view
  reachable in the app holds that much: the map keeps the world at least as tall as itself, so a view spans about its
  width over its height in worlds (measured at the least zoom: 0.7 in the map's panel of a 1920 x 1080 window; 11.5
  only with the map alone in a 3840 x 600 one, at a zoom reached by code). A saved view, link or script with a polygon
  wider than 10 turns now gets the 400.
- **The demo importers write one field per fact, under Freedom Ridge's names** (`examples/`: COCO, Open Images,
  iNaturalist, KITTI). They copied the source's own columns beside the fields made from them, so a dataset showed the
  same fact twice or three times: COCO's 0/1 `iscrowd` beside the boolean `is_crowd`, its license number twice, Open
  Images' five flags as 0/1 numbers and its class codes (`/m/0k4j`) beside the class names, its whole image list
  (`OriginalURL`, `Thumbnail300KURL`, `OriginalMD5`, ...), iNaturalist's latitude and longitude beside the map
  location, KITTI's frame fields copied onto every object. Now:
  - flags are booleans: COCO's `is_crowd`; Open Images' `is_occluded`, `is_truncated`, `is_group_of`, `is_depiction`,
    `is_inside` (the source's -1, unknown, is no value); KITTI's `occluded` is a word (`none`, `partly`, `largely`,
    `unknown`);
  - classes go by their names only, and a list's items keep their own facts (a COCO pose: its joint names and which
    are seen; an outline: the `annotation_id` of its detection), not the source's whole record;
  - captions are one searchable text, a caption per line, in `captions` (no `caption_text` or `narratives`); an
    image's classes are the native list columns `class_names` (and COCO's `supercategory_names`), no longer repeated
    as the metadata lists `classes` and `supercategories`;
  - an image's credit is `attribution` (where the source names an author), `license`, `license_url` and `source_url`;
    the source's file names, its own numbers for an image's license, annotation and category, and its paths are not
    copied;
  - an object holds its own fields only (its image's are read through it by an image filter), and no tags: the
    importers tagged each image with its split and each object with its label, which `split` and `label` hold;
  - image totals that recount the objects (Open Images' `IsGroupOf_count` and the like; KITTI's `num_easy`,
    `num_occluded_0`, `truncation_mean`, ...) are gone; KITTI keeps `num_cuboids` and `num_dontcare`, which no object
    row gives.

  The masks are unchanged here (`instance_mask_000` and the rest, one per field). A dataset imported before keeps its
  fields until it is imported again; saved views of it that name a field that's gone find nothing for that field.
  iNaturalist keeps `scientific_name` beside the `species` label: a single classification's label can't be filtered
  for an exact value or typed ahead in the sidebar, a string can.

### Fixed

- **The sidebar lists a field's values whichever kind of row has the field, and says so when it can't list them**
  ([FILTER_QUERY.md](docs/FILTER_QUERY.md#a-fields-values)). On a dataset with objects:
  - a field only objects have (the `label` of the Open Images, COCO and KITTI demos) suggested no value as you typed
    in the sidebar, its list of values was empty, and its range was the whole dataset's, objects with no image
    included, labelled as kept. On the images' grid it now lists the values of the objects whose pair with their
    image meets the filter, read as the grid reads it: with `label = "car"` applied, `occluded` offers the cars'
    values, not a truck's in the same image. On the objects' grid a field only images have lists the values of the
    images of the objects shown. A field both kinds have lists the values of both (before: the grid's own kind's
    only), `tags` among them. An object with no image is listed on the objects' grid, never on the images'. The number
    beside a suggestion counts the rows that have the value among the rows read: objects, not images, for an object's
    field on the images' grid; images, each once, for an image's field on the objects' grid.
  - with fast mode off, a selection waiting to be applied (a lasso drawn on the objects' map, a brushed set, a drawn
    polygon, ticked grid rows) emptied the lists of values: it was sent beside the grid's reading as a test of the
    image. It is read inside it now, as the grid reads it once applied.

  On every dataset:
  - a field whose values are nearly all different (a URL, a path, an id) opened a blank picker when its values could
    not be counted within 2 s, and so did a term most of them hold (`flickr`). The server then reads the values of up
    to a thousand of the view's rows without counting them, within 1 s of its own: having read every row, it answers
    as the count would; otherwise it offers some of the values, without numbers. The picker says which: "Could not
    search all values in time: these are some of them. Type to search; Enter filters by what you typed." with the
    values, "Could not search all values in time. Type a value and press Enter to filter by it." with none, and "No
    value for this view." for a complete list with nothing in it ("No matches" with a term). Enter takes the typed term
    whenever the answer was not complete. The query builder's picker is the same one.
  - equal counts among the suggestions come in the order of the value, byte by byte, where no order was defined. The
    values are counted bytewise too, with the same values and counts: a term every value of a million holds took
    0.9 s, where it took 4.4 s.
  - a suggestions request the page gives up (a keystroke later) is stopped on the server, as the sidebar's lists'
    requests already were. Ten keystrokes in two seconds on a field of three million different values kept 15 to 17
    database processes busy at their peak, each statement running to the end of its 2 s; now one statement at a time
    (3 processes with its parallel workers), and the last answer comes as soon as before (3.9 s).

  Four changes on a dataset without objects too:
  - the picker of a field with an applied rule offers the values the view has, those that still show rows when
    ticked; it offered every value of the field (with `split = "train"` applied, `split` offered `test`, and ticking it
    showed nothing);
  - a brushed set, a drawn polygon or a lasso waiting to be applied narrows the picker (fast mode off), as it narrowed
    the list. Ticked grid rows don't: the grid doesn't filter by them, so a value outside them still shows rows. The
    picker still opens on the field's list (with rows ticked, their values) and asks the server for a term that list
    doesn't hold;
  - a request with no kind (a script calling `POST /api/datasets/{id}/fields/{field}/autocomplete` with a filter)
    keeps the field's own rule in its filter, where it was left out;
  - a range the view has no value for is no range: `min` and `max` are null and the sidebar shows "No compatible range
    available", where the dataset's range was answered, labelled as kept. The dataset's range is kept only where the
    reading ran out of time or failed, or where fast mode didn't compute the field for the filter.

  The route's answer keeps its shape (`{"values": [{"value", "count"}], "exhaustive"}`); `exhaustive: false` may now
  come with values that carry no count. Not changed: the histogram panel of a field the other kind has, and the "(no
  value)" tick. Measured on a dataset shaped like the Open Images demo (41,620 images, 291,586 objects) and on one of
  200,000 images and 800,000 objects: an object's field's suggestions on the images' grid take 0.06 to 0.16 s and
  0.13 to 0.41 s, a typed term 0.05 to 0.10 s and 0.13 to 0.25 s, within the 2 s (before, the same request sent with
  no filter at all, which reads every row: 0.14 s and 0.35 s, typed 0.10 s and 0.26 s); `tags` on the images' grid,
  which now reads the objects' tags too, 1.2 to 1.9 times its time before for the suggestions (with nothing filtered
  0.04 s became 0.06 s, and 0.10 s 0.17 s; 0.57 s at most), within the 2 s, and 1.0 to 1.2 times for the opened list,
  within the 5 s; an opened field's list or range 0.05 to 0.70 s under fast mode's 5 s, its gates unchanged; with fast
  mode off the whole sidebar on the larger dataset 0.7 to 2.0 s, where it answered the objects' fields with the kept
  values before (0.6 to 2.2 s); with fast mode on, the sidebar of the demo's shape with nothing filtered 0.36 s (0.22 s
  before), since its objects' fields are now read. With nothing filtered, an object's image is read from the object
  alone (its `parent_id`), not looked up. The requests this doesn't mean to change (with no kind, an image's own field,
  every request on a dataset without objects, up to three million samples) measured 0.93 to 1.14 times their time
  before.

## 2.14.0 (2026-11-25)

This release adds an AI assistant: Claude Code and other MCP clients answer questions about a server's datasets
through thirteen read-only tools at `/mcp`, reading as the person using them, and an administrator's client can read
the server's status, background jobs, backups and index advice through four more. It is off until an administrator
switches it on. Also new: named regions as a filter, a text form for concept filters, and a description and unit for
each field. On a dataset with objects the page now reads a filter on an image together with its objects, which
changes what some filters find (Changed). Eleven migrations: one removes the metadata keys named `tags` or
`media_type`, which are refused from now on; the others touch no sample.

### Upgrade notes

- Eleven database migrations, `0034_regions.sql` to `0044_field_kinds.sql`, and changed database functions, applied
  with `scripts/apply_migrations.sh` (step 4 of [Upgrading](docs/UPGRADING.md)). The first eight add empty tables and
  columns and touch no rows. `0041` builds two indexes on the jobs table, about a second per million jobs, while job
  writes wait. `0042` is the next item; `0043` changes only the field list (the item after it). `0044` adds three empty
  tables and the triggers that fill them (the item on which kinds of sample have a field), and restore recovery covers
  them too.
- **Each dataset is examined once after the upgrade, in the background.** The job runner reads every sample of each
  dataset once to note which fields images and objects have (job `field_kinds`, "Updating which kinds of sample have
  each field", one dataset at a time per lane): about 13 seconds for a dataset of a million images and four million
  objects, 2 seconds for a million images. Nothing waits for it, and until a dataset's turn every field counts as seen
  on both kinds (its filters read as before, its fields answer `on_images` and `on_objects` true). A dataset made after
  the upgrade is followed from its first sample. A statement that writes samples with the triggers disabled (`ALTER
  TABLE samples DISABLE TRIGGER USER`, `session_replication_role = replica`, as some import recipes suggest) and adds or
  removes metadata keys must also run `DELETE FROM dataset_field_kinds_state WHERE dataset_id = ...` for the datasets it
  wrote, in the same transaction, so that they are examined again.
- **Metadata keys named `tags` or `media_type` are refused, and the stored ones are removed for good.** Such a key
  names a sample's own field, so it was stored but never listed, filtered or shown. A script that writes one (an
  upload, an edit, a bulk edit, a rename or clone onto the name) is now refused with an error that names the key
  (`metadata key(s) ['tags'] name sample columns`). `0042_protected_metadata_keys.sql` removes the stored keys from the
  samples that carry them, and a revert to an older version doesn't bring them back: **the values are gone.** It
  prints a line for each dataset, with the keys it removed and from how many samples; with such keys it runs with the
  app stopped, as step 4 has it, and refuses while anything else is connected. A field renamed or cloned onto one of
  the names, which earlier releases allowed, goes too (on a dataset that is no mirror): the field list shows the
  sample's own `tags` and `media_type` again, counted from the samples by the statistics job once the app is up, with
  the description, unit and private mark written about the name kept, and the migration names any index left over
  that key for you to remove (`DROP INDEX CONCURRENTLY`). To see beforehand
  which datasets carry such keys:

  ```sql
  SELECT d.id, d.name, count(*) FILTER (WHERE s.metadata ? 'tags') AS tags,
         count(*) FILTER (WHERE s.metadata ? 'media_type') AS media_type
    FROM samples s JOIN datasets d ON d.id = s.dataset_id
   WHERE s.metadata ?| ARRAY['tags', 'media_type'] GROUP BY d.id ORDER BY d.id;
  ```

  To keep the values, give them another key before upgrading, a name no sample uses yet (here `old_tags`; the same for
  `media_type`), and register it as a field (`list` instead of `string` where the values are lists). A mirror's
  samples are left out: a mirror refuses the change, and its values are kept on its primary, where the same statement
  keeps them.

  ```sql
  BEGIN;
  UPDATE samples SET metadata = (metadata - 'tags') || jsonb_build_object('old_tags', metadata->'tags')
   WHERE metadata ? 'tags' AND dataset_id NOT IN (SELECT dataset_id FROM mirrors);
  INSERT INTO dataset_fields (dataset_id, field_name, field_type)
  SELECT DISTINCT dataset_id, 'old_tags', 'string' FROM samples WHERE metadata ? 'old_tags'
  ON CONFLICT (dataset_id, field_name) DO NOTHING;
  COMMIT;
  ```

  A dataset version saved before the upgrade counts the samples the migration cleaned as modified when compared with
  the dataset, also after a revert to it: a version keeps a fingerprint of each sample's metadata, the removed key
  included. Save a version after upgrading: the dataset then shows as at that version.
- **Metadata keys named `id`, `dataset_id`, `filepath`, `created_at` or `last_modified_at` are refused on edits too.**
  They were refused only when samples were added. A script that sets one in an edit of a sample, a bulk edit or a
  quality score's field, or as a field's new name in a rename or clone, is now refused with the same error, and nothing
  is written. Stored ones stay, with no migration (a stored `created_at` can be the only copy of an original date), and
  a sample that carries one stays editable: `sample.save()` may send the key back with the value it has, and the key
  can be removed.
- **A stored key named `id`, `dataset_id`, `filepath`, `created_at` or `last_modified_at` is no longer a field.**
  `0043_reserved_names_never_fields.sql` changes the field list only: the metadata fields an older release registered
  under those names go back to the sample's own field (what was written about the name, its description, unit and
  private mark, is kept), and the statistics of those names are counted again from the samples once the app is up.
  The stored values stay in the samples' metadata. It reads and writes no sample, so it takes moments; it prints a line
  for each field it changed, naming any index left over that key for you to remove (`DROP INDEX CONCURRENTLY`).
- The job runner loads the region boundaries by itself on its first start after the upgrade: its image now carries
  the boundary file (40.7 MB more). The load takes about half a minute on a desktop computer, a few minutes on a
  small server, and adds 151 MB to the database. A development checkout runs `python -m backend.regions fetch` once
  ([Upgrading](docs/UPGRADING.md#a-development-checkout)).
- The assistant ships off, and an upgraded server keeps it off; existing datasets stay open to it once it is on. Its
  administration tools have a switch of their own, also off.
- **What switching it on means:** the server calls no AI service and needs no key, but each person you let in can have
  their own AI client read what they can already see in their datasets and send it to that client's AI service
  (Anthropic for Claude Code). Who may use it, closing a dataset and keeping a field's values back narrow it; it never
  writes, deletes or shares ([docs/ASSISTANT.md](docs/ASSISTANT.md#what-switching-it-on-means)).
- Before switching it on, set `FRIDGE_PUBLIC_URL` in `.env` to the server's public address (`.env.example`; the
  production Compose file passes it on): the assistant's links start with it. Without it they start with the first
  `ALLOWED_ORIGINS` entry, which must then be the public HTTPS origin.
- The bundled nginx routes `/mcp` to the backend, unbuffered. nginx reads its configuration when its container
  starts, so after step 4 recreate it: `docker compose -f docker-compose.prod.yml up -d --force-recreate nginx` (the
  site is away for a second or two). If you keep your own web server in front, route it too
  ([Docker deployment](docs/DOCKER_DEPLOYMENT.md#your-own-web-server-in-front)).
- The server has a new dependency, the official MCP SDK (`mcp` 2.3), in the images.

### Added

- **An AI assistant, through an MCP server at `/mcp`** ([docs/ASSISTANT.md](docs/ASSISTANT.md)).
  - **What it reads.** Its tools call the API in process as the person using it, so it sees what they can open, at
    their level, and changes nothing. It speaks the Model Context Protocol (revisions 2026-07-28, 2025-11-25 and
    2025-06-18, streamable HTTP) and keeps nothing between requests, so any backend process answers any request.
  - **Who may use it.** It is off on every server until an administrator switches the MCP server on in the new
    **Settings → Assistant**, which also says who may use it: by role (as shipped, administrators only), by group,
    and by a person's own answer, which decides first; a guest or a demo account never may (`GET`/`PATCH
    /api/admin/assistant`, `PUT`/`DELETE /api/admin/assistant/groups/{id}` and `.../users/{id}`). A guest is refused
    by the server, not only for having no tokens; the setting for guests is kept for the chat in the app. `GET
    /api/auth/me` says whether its user could use it now (`?fresh=1` reads the switch from the database, as the API
    Tokens page does when it opens). Each request checks that afresh (403, saying why).
  - **What it may not read.** A dataset's manager can close it to the assistant in Dataset Settings → Access
    (`assistant_closed` on `PATCH /api/datasets/{id}`, carried by every answer that describes a dataset): its tools
    then refuse it however they come to it and leave it out of lists, and nothing changes outside the assistant.
    **New datasets start closed to the assistant** makes datasets created afterwards closed. Someone with edit can
    tick **Keep this field's values from the assistant** under a field in Dataset Settings → Fields: a tool never gets
    one of its values, and may not compare it, range it, sort by it or summarise it (the API refuses such a request
    made for a tool, with words that say what works instead). **The assistant may read samples' fields** (off as
    shipped) decides whether it reads samples' own fields.
  - **Connecting.** An AI client opens `/mcp` with an **MCP token**, a new kind on Settings → API Tokens
    (`"scope": "mcp"`), offered to a person who may use the assistant (Settings → Assistant links there once the MCP
    server is on); after making one the page shows the address, the header and Claude Code's `claude mcp add`
    command. An MCP token opens `/mcp` and nothing else: every other route refuses it as a token that doesn't exist,
    and `/mcp` takes no other token and no browser session. A request from another origin is refused.
  - **The tools.** `list_datasets` and `describe_dataset` (a dataset's samples and object rows, and its fields with
    their meaning, type, counts, ranges and examples of their values, from the statistics the server keeps,
    `complete: false` where they aren't up to date). `make_view` and `refine_view` keep each step of a conversation as
    a working view (a handle, its person's only, kept 30 days after its last use) with its exact count and a link that
    opens it in the app: a `?q=` link when it can be written as text, else a `?w=` link for the person.
    `field_values` counts a field's values in a view and keeps the whole list for filtering by it (up to 10,000
    values) and for the person's CSV download; `field_summary` gives a number's or a date's range, quantiles and
    histogram, or a text field's commonest values; `get_samples` gives a page of samples with their links. Every
    number is over the view's images, never its object rows, as the dataset's page shows them. `find_place` gives the
    regions a name could mean, each with the filter text that keeps its samples; `list_concepts` and
    `concept_preview` say exactly how many of a view's images a concept's cut keeps or removes, with the images
    nearest the cut for a whole dataset; `search_similar` finds the images of a view most like some words or samples,
    as a working view whose last stage can be turned around to remove them; `list_saved_views` and `open_saved_view`
    open a saved view as a working view, its stages worded by the server and its link the view's own.
  - **Limits.** Each server process runs at most 4 tool calls of one person at once and 16 in all
    (`FRIDGE_ASSISTANT_CALLS_AT_ONCE`, `FRIDGE_ASSISTANT_CALLS_PER_PROCESS`; the next is answered "busy" at once), a
    call at most 60 seconds, after which its work is cancelled, and a request of at most 256 KB. Every statement run
    for a tool has a 45-second limit, so a slow count answers `too_slow`. One person keeps at most 2,000 views and
    500 lists, one view at most 50 stages and 50,000 list values. Filter text is at most 20,000 characters, and an
    error's message is cut to 2,000, so every answer stays small whatever its arguments.
  - **What is quick and what is slow.** `describe_dataset` marks each field `indexed`, and the instructions tell the
    model that a filter on an indexed field with `=`, `in` or a narrow range is quick at any size, while
    `field_values` and `field_summary` read every sample of the view whatever the field, so it narrows a large view
    first. Those two now count the view and then read its samples once (twice for a number's or a datetime's summary)
    instead of three and eight times, and look the field up without reading the samples: on 4 million samples
    `field_values` takes about 2 s instead of 10 to 26, a number's summary 5 to 9 s instead of 37 to 49. A summary
    whose second read runs out of time still answers its first read's numbers, each exact, with a `note`; `too_slow`
    says what ran out and what to do, names the fields of a filter that are not indexed, and no longer advises an index
    where one would not help ([docs/ASSISTANT.md](docs/ASSISTANT.md#what-is-quick-and-what-is-slow)).
  - **Administration tools** ([docs/ASSISTANT.md](docs/ASSISTANT.md#administration-tools)). `system_status`,
    `backup_status`, `list_jobs` (background jobs across every dataset, failures first) and `index_advice` (the index
    advisor's last review: overlapping, possibly unused, suggested and needed indexes) read for an administrator what
    Settings → System status shows, and change nothing: each answer links to the page where the administrator acts.
    They are listed and answer only to an administrator who may use the MCP server, while **Administration tools** is
    on in Settings → Assistant (off as shipped; `admin_tools` on `GET`/`PATCH /api/admin/assistant`), read again at
    every request. Their answers are built from named facts: the names of datasets and of their indexes with the
    indexes' sizes (closed datasets too), usernames, error messages and the backup folder reach the AI client; never a token, password, storage key, email or IP address,
    host name, hash, or a path outside the backup folder. A job's messages are kept back when a dataset it is about
    (a follower's sync: its link's mirrors) is closed to the assistant or has a private field, or when it belongs to no
    dataset and its kind isn't one known to be about none (a restore isn't: it reads every row its index covers); an
    index's definition when it holds a constant (a quoted text or a number) the server doesn't write itself, unless it
    is one of schema.sql's own holding only constants schema.sql's statement for it holds. New route
    `GET /api/admin/jobs/all` (administrators): every job of the server by state, kind, dataset and window (the window
    bounds the jobs that have ended; a queued or running job is listed however old), with counts by state and the
    kinds present, never a job's result but a backup's own file, size and tables.
  - **The call log.** Every tool call is logged (who, tool, dataset, when, how long, the outcome; never the arguments
    or the result) for 30 days: administrators read it under Settings → Assistant, **Recent calls**, and at
    `GET /api/admin/assistant/calls`.
  - **New routes for the person:** `GET /api/assistant/views/{handle}` and `GET /api/assistant/lists/{handle}/csv` (a
    value a spreadsheet would run as a formula is written with a leading apostrophe). **`w=` links** open a working
    view in the app: `/datasets/<id>?w=<handle>` opens its filters as chips, as a `view=` link does, for the person
    whose conversation made it; the address then shows the page's own `q=` or `f=` link, and Copy link never writes
    `w=`. Anyone else, an expired or unknown handle, or a view of another dataset is told why, and the dataset opens
    without those filters ([DATASET_MANAGEMENT.md](docs/DATASET_MANAGEMENT.md#links-to-a-filter-a-view-or-a-sample)).
  - **Along the way:** asked with `?stale=true`, each field of `GET /api/datasets/{id}/schema` that the statistics
    measure carries `stats_stale` (changes to the samples wait to be counted for it), and asked with `?values=false`
    it reads no samples (media_type's, tags' and an indexed field's lists of values are left out). The aggregate route
    takes `distinct_count`, orders ties by value, and reads a datetime as seconds since 1970 in its numeric
    aggregations. It answers the operations on one field from one read of the filtered samples, in parallel workers
    and without sorting whole sample rows to disk, a list of any length still coming back whole (the SDK's `aggregate`
    too), and takes two more: `with_value`, the samples that have the field, and `histogram` (`bins`), the buckets
    `POST .../histogram` gives over the values `bounds` counts (a number field's numeric text included, which the
    histogram route leaves out).
    `GET /api/views/{slug}` answers a private view its caller may not see as missing before anything else, as it
    always did for a person. Migrations `0036_assistant.sql` (three small tables and `datasets.assistant_closed`,
    false on every existing dataset), `0037_mcp_tokens_and_assistant_calls.sql` (the token kind and the empty log
    table), `0038_assistant_working_views.sql` (two tables and `assistant_settings.sample_fields`),
    `0040_assistant_admin_tools.sql` (`assistant_settings.admin_tools`) and `0041_jobs_across_datasets.sql` (two
    indexes of the jobs table, for `GET /api/admin/jobs/all`).
- **Named regions, and a filter for the samples in one** ([docs/REGIONS.md](docs/REGIONS.md)). They come with the
  install: the job runner's Docker image carries Natural Earth's 1:10m states and provinces (version 5.1.1, public
  domain), checked against a pinned SHA-256 when the image is built, and the job runner loads them by itself when it
  starts on a database that has never loaded them, so they are ready a few minutes after a new server's first start.
  A source checkout downloads the file once with `python -m backend.regions fetch`. The server never downloads by
  itself, and never loads a set again once it is loaded. Settings → System status shows what is loaded and how, and
  its **Load** button (`POST /api/admin/regions/load`) loads the set again: from the file that came with the release
  when the server has it, else a background download checked against the pinned SHA-256; a server with no internet
  and no file loads one with `python -m backend.regions load <file> --set natural-earth-admin1`. That gives 251
  countries, 4,596 states or provinces and 313 groups of them, keyed by ISO code (`US-KS`, `US`) or by country and
  group (`US:midwest`). `location within "US-KS"` then keeps the samples located in Kansas and
  `location not within "US-KS"` removes them, in filter text, links, the SDK's `dataset.query()` and the API
  (`geo_region`, `geo_region_exclude`), with islands and holes exact. The text takes a name too
  (`location within Kansas`); one that several regions share, or a region the server doesn't have, is a mistake with
  suggestions, never a filter that matches nothing. `GET /api/regions?search=` finds regions by name, and
  `GET /api/regions/{key}` gives one's bounding box and an outline to draw. In the app a region filter is a chip that
  names the region ("In Kansas, United States of America"), however it came (typed text, a link, a saved view), and a
  click turns it into "Not in Kansas" and back. While it is applied the map outlines the region, dashed when excluded,
  across the antimeridian too, and applying one moves the map to the samples inside as drawing a polygon does. Views
  with region chips are written as `?q=` links. Migration `0034_regions.sql` adds the empty region tables, and
  `0039_region_sets_bundled.sql` records a set loaded from the file that came with the release (`loaded_from`
  `bundled`).
- **A concept filter has a text form**, so a view that keeps or hides samples by a concept's score is a readable
  `?q=` link and can be typed in a filter card's Query box or `dataset.query()`: `concept "equipment" > 0.62` keeps
  the samples whose score passes (`>`, `>=`, `<` or `<=`), and `not concept "equipment" > 0.62` hides them, as the
  Concepts panel's show only and exclude do. Without a comparison, `concept "equipment"` takes the concept's saved
  threshold. Copy link and the address now write such views as `q=` instead of the encoded `f=`; a concept part opens
  as the panel's chip, and old `f=` links keep opening. `concept` is a keyword only before a concept's name, so a
  field named concept is written as before. An unknown concept name is an error that suggests the close names, so a
  link naming a deleted concept says so ([filter query language](docs/FILTER_QUERY.md#concept-scores)). A saved
  view's stage that is one concept test, such as one `create_view(query=...)` saves, opens as the panel's chip too.
- **A description and a unit for each field** ([SDK](docs/SDK.md#field-descriptions),
  [REST](docs/DATASET_MANAGEMENT.md#describe-a-field-edit)). Someone with edit in a dataset says what a field means
  and its unit under Dataset Settings → Fields, with `dataset.set_field_description(field, description, unit)`, or
  with `PATCH /api/datasets/{id}/fields/{field}/description`. The filter sidebar shows a field's description on its
  name, on hover or keyboard focus, and every field of the schema and field-stats answers carries `description`,
  `unit`, `description_source` (`"set"`, `"default"` or null) and `values_private`. The server describes by name only
  the fields it makes itself, the ones every dataset has (`id`, `filepath`, `created_at`, `last_modified_at`, `tags`,
  `media_type`), until someone writes their own. The SDK describes the fields it computes, when it computes them:
  `compute_metadata()` and `compute_metrics()` give each field a run wrote a value of its description and unit
  (brightness, blurriness, entropy and the rest, each as it is computed), as the user running them, where the field
  has none of its own, and warn instead when the server refuses. A run that skipped a sample because it already had
  its values describes nothing, as those values may be the user's own, and neither is a field described that a
  sample the run didn't write it for already holds. Nobody describes a field by guessing from its name: a field of
  your own called `brightness` has no description until you write one. `fridge.COMPUTED_FIELD_DESCRIPTIONS` holds
  the SDK's texts, to describe a dataset computed before. A mirror takes its primary's descriptions with its field
  settings, and a version saves them with the field types. `values_private` marks a field whose values
  aren't given to the assistant (above). It is each server's own, never versioned or synced, and outlives the field:
  a private field that goes and comes back is still private. Migration `0035_field_descriptions.sql` adds three
  columns to `dataset_fields` and touches no rows. A follower still on 2.13 receives the primary's described built-in
  fields as rows it ignores; each new one queues one pass of statistics there that finds nothing to measure.
- **A copy can give its samples new paths, for media that moved**
  ([Paths, and when media moves](docs/SDK.md#paths-and-when-media-moves)). A sample's path can't be changed once it
  is added; `dataset.add_samples_from(source, path_prefixes={"/media/usb/photos": "/data/photos"})` copies the samples
  into another dataset with the start of each path replaced, at a folder boundary (the longest start that fits wins), and
  the same start replaced in every text value of the metadata, at any depth, so masks, heatmaps and extra media
  fields follow. A copy that stops part-way resumes when run again: samples are matched by their new path. The copy
  is refused before it writes anything when the rule would give two samples the same path, with an example; the
  answer gains `rewritten`, the number of samples added with a new path. The source is a dataset, a view of one or
  a version's view, whose samples are copied as the version holds them; anything else is refused before anything is
  read. The docs now say how each kind of path is read (relative to `FRIDGE_DATA_ROOT`, full local inside it,
  `s3://`), why relative paths are the better choice for local media, the three ways to handle media that moved, and
  that a field marked private must be marked again on the copy before the assistant is used on it.

### Changed

- **On a dataset with objects, a filter is read on an image together with its objects, and on an object together
  with its image** ([FILTER_QUERY.md](docs/FILTER_QUERY.md#on-a-dataset-with-objects)), in both grids and their
  counts, the top bar's count, the sidebar, the histogram, the map, Sparse Sample, the export, Select All, bulk edits
  by filter and the assistant. The page read a filter on one row at a time, so it asked images about the objects'
  fields and objects about the images'. Now:
  - a filter over a field of the images and a field of the objects finds the pairs: `colour = "red" AND label =
    "car"` shows the red images that have a car, and on the objects' grid their cars (it found nothing). Tests joined
    by `AND` are met with the same object;
  - on the images' grid `label != "car"` shows the images whose objects are labelled and none is a car (it showed
    the images with a labelled object that isn't a car);
  - a `NOT` over several fields needs all of them, and no longer brings an image back through its objects;
  - `is null` no longer shows every row of the other kind: on the images' grid `label is null` shows the images in
    which no object has a `label`, and on the objects' grid `colour is null` the objects whose image has no `colour`
    either;
  - for a field both kinds have, a negation hides a row when either it or its partner has the value;
  - `NOT (location within …)`, `location not within` inside an `OR`, and an exclusion sharing a filter card leave out
    an image inside the place whatever its objects, as the exclusion standing alone does;
  - a hiding test of a built-in field (`id not in (...)`, as the page sends for rows unticked in a selection and for
    the duplicates panel) hides the row it names even when another row meets the rest of the filter, and a duplicate
    hidden by the collapse no longer comes back through its objects;
  - a `null` value no longer counts as a value for a negation: `colour != "red"` leaves out an image whose `colour`
    is `null`.

  A dataset without objects, and a filter sent without the page's wrapping (the SDK), read as before. A patch search
  relayed to a follower ([FOLLOWERS.md](docs/FOLLOWERS.md)) is filtered by the follower's own server, which takes the
  page's wrapped filter: a follower on an older version reads it the old way until it is upgraded.
- **On a dataset with objects, every reader of the filter skips a kind of row for a field that kind has never had**
  ([FILTER_QUERY.md](docs/FILTER_QUERY.md#what-the-server-skips)). The server notes which fields images and objects have
  been seen with, in the same transaction as every write that adds one, and clears a note in a check the job runner runs
  after the statistics are next counted, once a kind's last value is gone; the check reads samples without holding
  writes back (they wait only for two one-row changes to the record) and finishes on a dataset of any size. The grids'
  pages and counts, the top bar's count, the sidebar, the histogram, the aggregates, autocomplete, the map, Select all,
  sparse sampling, the export, bulk edits by filter and the assistant then ask no row about a field its kind lacks (the
  map's clusters for an image field on the images' grid 1.0 s to 0.1 s, its extent 0.7 s to 0.1 s; the histogram for
  `label != "car"` there 6.7 s to 2.4 s). On a million images with four million objects, against the reading above: the
  objects' grid's `label != "car"` first page 1.5 s to 0.3 s and count 1.3 s to 0.3 s; the images' grid's `NOT (colour =
  "red" AND label = "car")` first page 3.2 s to 0.01 s and count 4.1 s to 1.3 s; a place on the objects' grid 0.7 s to
  0.05 s; an image field on the images' grid 0.18 s to 0.01 s. The images' grid's count of an object field is slower
  (0.95 s to 1.3 s; its first page 0.27 s to 0.03 s): the database now joins the objects to their images where it looked
  each image up in a hashed list. No answer changes. Writes cost a little more: a bulk update of 10,000 samples with 5
  KB of metadata each takes about 10% longer when it changes values only and about 23% longer when it adds or removes a
  key; with 50 KB each, about 2.5% and 7%. The field-stats answers say for each field which kinds have it (`on_images`,
  `on_objects`, [Dataset management](docs/DATASET_MANAGEMENT.md#which-kinds-of-sample-have-a-field)).

### Fixed

- **A metadata key named `id`, `dataset_id`, `filepath`, `created_at` or `last_modified_at` is refused on edits, not
  only when samples are added.** An edit stored it, and it was registered as a field: its values went into the real
  field's statistics (a `created_at` of `1999-…` beside the real dates), or showed as a second `dataset_id` field. The
  seven names now have one rule on every route that writes metadata; an edit of one sample may send a stored one back
  with the value it has.
- **A stored key named like a sample's own field is not a field.** Keys stored before such keys were refused were still
  registered as fields: a stored `dataset_id` showed as a field of its own, stored strings went into the statistics of
  `created_at` and the others, the value search offered them, and a filter on `dataset_id` read them. Such a key is
  now never registered, by any write, a revert to an older version or a mirror's sync, and a filter, a histogram, a
  value search or a value count by the name (the assistant's `field_values` too) reads the sample's own field
  (`dataset_id` answers as if no sample had the key). A registration an older release left is not a field even before
  migration `0043` turns it back (Upgrade notes): the field list and the field routes by name (describe, promote,
  rename, clone, clear) answer as on a dataset without such keys. The values stay in the samples.
- **A metadata key named `tags` or `media_type` is refused instead of kept out of sight**, as `id`, `dataset_id`,
  `filepath`, `created_at` and `last_modified_at` already were when samples are added. The two are refused wherever
  metadata is written: adding samples (every `on_duplicate` mode), `PATCH`, both kinds of bulk-set, a field's new
  name in a rename or clone, and a quality score's field; removing such a key still works. Migration `0042` removes the
  stored ones, and a field renamed or cloned onto one of the names, so the field list shows the sample's own field
  again (Upgrade notes). The SDK shows the server's sentence, and `fridge.sync_between_instances` leaves such keys out
  of a copy from an older server, saying how many samples had one.
- **A CSV from the Export dialog can't run a formula in a spreadsheet.** A cell that starts with `=`, `+`, `-`, `@`,
  a tab or a carriage return (a metadata value such as `=HYPERLINK(...)`, put there by whoever supplied the data) was
  written as it was, and a spreadsheet opening the file ran it as a formula. A text that would start a formula, the
  header's too, is now written with an apostrophe in front, which a spreadsheet shows as text, as the assistant's value
  list download does: at the start of a cell (after any leading spaces or double quotes, and for look-alike signs such
  as `＝` too), and also after each `;`, tab or line break inside one, where a spreadsheet that reads the file with `;`
  (Excel in much of Europe) or tabs begins a new cell. A program reading the file sees those apostrophes, and ordinary
  text is touched too: `range 3; -5 to 5` becomes `range 3;' -5 to 5`, a list `["a", "=b"]` becomes `a;'=b`, and
  `a;-5` becomes `a;'-5`; a text made only of numbers (`-5`, `-5;3`) gets none. Every text cell, the header's too, is
  now in double quotes, and a number is written bare: a spreadsheet that reads the file with `;` takes a line with no
  `;` for one cell, with the comma as its decimal mark, so a number followed by an unquoted text could read as one
  formula ([DATASET_MANAGEMENT.md](docs/DATASET_MANAGEMENT.md#export-samples-as-csv)).
- **"Select all" in the Export dialog also ticks a field the dialog lists after the click.** It ticked only the fields
  listed at that moment, so a field the page's field list brought later (the list was still loading, or a bulk edit
  added the field while the dialog was open) stayed unticked, the count didn't show it, and the file lacked its column.
  After "Select all" every listed field is ticked, a later one when it appears, until a field is unticked or Reset is
  pressed; from then on the ticks are the ones you set, as before. The file is otherwise as it was.
- **A place excluded from a filter card's Builder tab is kept out on a dataset with objects**, as one excluded from
  the Query tab is. The Builder tab saves `location not within "US-KS"` as the one rule of a group: the same filter
  and the same "Not in Kansas" chip, which the page and the assistant now link to the objects as they link the bare
  one, so the images inside the place no longer come back through objects that have no location.
- **Text that reads as a number but is too large for one is text.** A value such as the hex id `0347677e05719710`
  matched the aggregate route's number pattern and overflowed when cast, so `count_values` (which orders ties by
  number) and every number operation failed with a 500 on a field holding one. It is now counted and listed as the
  text it is, and the number operations pass over it, as the histogram route already did.
- **A page of samples that runs out of time answers as its count does.** `POST /api/datasets/{id}/samples/query`
  answered a statement that ran out of time while it fetched the page's rows with a 500 ("Internal query error"),
  where the same timeout in its count was answered as a timeout (504 under a request's own time limit, a guest's or the
  assistant's). The page now answers as the count does, and the assistant's tools say `too_slow` instead of failing.
- **A panel layout a person arranged is kept.** A dataset page opened on the layout from the last visit and, under a
  second later, wrote over it with the default panels, so an arrangement lasted one visit. The layout is now saved
  only when a person changes it (a split, a close, a panel's type, a divider). A stored layout the page can't read
  opens the default layout, where every wrong shape but text that isn't JSON crashed the page into "Something went
  wrong".
- **A revoked API token is no longer listed.** On Settings → API Tokens a token's card stayed, with its Revoke
  button, after Revoke succeeded, and tokens revoked elsewhere (an administrator's revoke, a password change or reset
  with "also revoke") stayed listed. The page now lists the tokens that still work and removes a card at once; a
  Revoke that fails says so on the card. `GET /api/tokens` is unchanged and still answers revoked tokens, marked
  inactive.
- **A tab whose session ended reaches the sign-in page.** After an administrator deactivated an account, that
  person's open tab showed "Loading..." for good on a reload, or an empty page; a tab left open after signing out in
  another one showed "No datasets yet". The app now reads the server's "Account is inactive" as the end of the
  session, and asks who is signed in at each navigation inside the app, so the tab goes to sign in; signing in again
  lands on the page the person was on. A request that merely fails (the network, a server error, a page the person
  may not see) sends no one to sign in.
- **A link whose request fails is kept, not lost.** Opening a `q=`, `view=` or `w=` link, a request the browser
  dropped is asked again (up to three times), and one that still fails (the network, a server error) no longer opens
  the dataset without the link and rewrites the address: the page says so, with **Try again** and **Open the dataset
  without it**, and the link stays in the address, so a reload opens it again. A link that is refused (a view that
  doesn't exist, text the dataset can't take) is told as before.
- **"Zoom to Data" fits data either side of longitude 180.** For samples in Fiji, or in Chukotka and Alaska, Zoom to
  Data, the fit to selected samples and the fit after a region or a drawn polygon is applied all zoomed out to the
  whole world. `POST /api/datasets/{id}/map_extent` now answers a box across the antimeridian, with `w` greater than
  `e` as GeoJSON writes it (west 177.4, east -178.2), when the samples fit in half the globe that way, and the map
  fits it. Data anywhere else, and data spread round the globe or over continents that don't fit in half of it across
  180 (the United States, Europe and Australia; the United States and China), gets the box and the view it always
  got. A program that reads this route should expect `w` greater than `e`
  ([MAP_REQUIREMENTS.md](docs/MAP_REQUIREMENTS.md)).
- **A polygon drawn on the map across longitude 180 holds the samples on both sides**, and one drawn on a repeated
  copy of the world the samples under it: they held only those west of the line, or none. A `geo_polygon` whose
  longitudes all lie from -180 to 180 selects what it did; one wider than 60 turns of the globe is refused (400). A
  value that is not a list of `[longitude, latitude]` points (text, a GeoJSON object, an entry that is no point, a
  coordinate that is no finite number) is refused with a 400 that says what the filter takes: it ended in a server
  error, and an object silently kept every sample. A ring of fewer than three points, such as three equal points, is
  no polygon and keeps every sample, as `null` and a list of fewer than three points do, instead of a server error. A
  coordinate may be text that reads as a number. A mirror on an older version reads a relayed polygon the old way
  until it is upgraded.
- **A number too large for a double in filter text is an error, not a 500.** `score > 1e999` (and the same in `in`,
  `between` or a concept's threshold) parsed to infinity, which the parse route then failed to send. It is now
  `'1e999' is out of range for a number`, with its line and column. A concept filter sent as JSON with a threshold
  that isn't a number a double can hold (a 400-digit integer, text, a list) was a 500 too, and is now a 400; so is
  one of infinity or NaN, which JSON readers accept and which kept every sample or none.
- **A filter naming a concept that isn't the dataset's is refused, not silently all or nothing.** A concept filter
  whose concept was deleted, never existed, or belongs to another dataset kept every sample (exclude) or none (show
  only), with nothing said; value suggestions (autocomplete) dropped it, and a bulk edit was accepted and failed
  later. Every reader of filters now answers 400, `Concept 12 doesn't exist; it may have been deleted` (`... doesn't
  exist in this dataset; ...` for another dataset's), and a bulk tag, set or delete naming one is refused when it is
  submitted, with nothing queued; another dataset's concept is refused this way even while it is being rescored. This
  adds the `require_dataset_concepts` database function and changes `require_concept_scores`, which
  `scripts/apply_migrations.sh` applies in the standard upgrade steps. An `f=` link, a saved view or the default view
  holding such a stage opens without it and says so (the default view once in each browser, until its filters
  change), and a saved view that lost one offers **Update this view**. Filters the browser kept from an earlier visit
  still hold such a stage, and the grid then shows the server's message until its chip is removed.
- **`id contains` is a filter, not a server error.** `{"field": "id", "operator": "contains", "value": "12"}` failed
  with a 500 wherever a filter is read (samples, counts, the map, selections), a bulk edit using it was accepted and
  failed later as a job, and the filter text refused the `id contains "12"` its own formatter writes. It now keeps
  the samples whose id, written in decimal, contains the text; text that isn't digits matches nothing.
- **The assistant's `describe_dataset` reads the samples once.** One call counted or scanned the dataset's samples
  seven times; it now sends one statement that counts, and takes the values of `tags` and `media_type` from the kept
  field statistics. Its answer is the same; while changes wait to be counted those two lists are the kept ones,
  marked `complete: false`.
- **The filter docs say what `not` keeps on a dataset with objects.** [FILTER_QUERY.md](docs/FILTER_QUERY.md) said a
  negated concept keeps the samples the concept has no score for. That holds on a dataset without objects; on one
  with objects a negation of one field or score keeps only the rows that have it, and the docs now say so, with the
  cases that aren't guarded (a `NOT` around several fields or around a place, a place exclusion inside an `OR` or
  sharing a filter card with another test). The server is unchanged.
- **A search by words that can't load the text model says so (501), not 500.** On a server with no internet for
  the model's first download, the app's search by words, a text concept, and the assistant's `search_similar` answer
  that the text model could not be loaded and that a search by samples still works; the details go to the log. A
  failed load is remembered for a minute in each process, so searches in that minute don't each try it again.
- **Bad filter values answer 400, not 500, on three sample reads.** The grid's page asked for without its count, a
  page of chosen fields (`samples/query` with `fields`) and the GET sample list caught every query error as a 500
  "Internal query error". A data error (any class-22 error: a value that can't be cast, a number out of range, a
  concept that isn't the dataset's) now answers 400 "Invalid input: …", as the other reads do.
- **Changing a sample's path says it can't, instead of being ignored.** `sample.filepath = ...; sample.save()`
  returned normally, wrote the sample's other changes and kept the old path; it now raises a `ValueError` ("filepath
  can't be changed", with what to do instead) and sends nothing. A `PATCH` of a sample whose body carries a
  different `filepath` answered 200 and is now refused (422) with nothing written; the sample's own path sent back is
  still accepted. The docs that called an object's path its image's, or every local path absolute, are corrected.
- **`add_samples_from` keeps objects with their images.** It copied each object's `metadata.parent_id` as it was:
  the id of its image in the source. On the same server every copied object was left without an image (listed as
  unlinked, and removed by default by "delete objects with no image" once the source was deleted); copied to
  another server, an object could be linked to an unrelated image of the target, and deleted with it. The copy now
  writes the images first and gives each object the target's id of the image at its image's path (after
  `path_prefixes`), or null when the target has no image there; the answer's `objects_without_image` counts every
  object it added without an image, whenever the copied view holds objects. Samples that aren't objects keep their `parent_id`. Objects copied by an
  earlier version are skipped by a new copy as already there: delete them in the copy
  (`copy.filter(media_type="object").delete_samples()`) and copy again
  ([details](docs/SDK.md#paths-and-when-media-moves)).
- **A sample's heading without a location is read back, and copied.** An upload or an edit can set a heading on a
  sample with no location, but `POST /api/datasets/{id}/samples/query`, which the SDK reads samples with, carried
  the heading only inside `location`, so it never came back and `add_samples_from` dropped it. Such a sample's row
  now has `heading` beside its null `location` (`sample.heading` in the SDK); a sample with a location carries it
  inside `location` as before.

## 2.13.2 (2026-11-18)

2.13.2 updates the production nginx to 1.31.9 for the nginx advisories of 18 November 2026. No migrations: the
standard upgrade steps (`pull` fetches the new nginx image and `up` recreates the nginx container).

### Fixed

- **nginx 1.31.9** in `docker-compose.prod.yml` (was 1.31.8), for CVE-2026-123007 and CVE-2026-123633 (HTTP/2,
  which the production config turns on), CVE-2026-118899 (reading a request body over TLS 1.3) and the other
  advisories nginx fixed in 1.31.9 and 1.30.7. The development and try-it setups don't run nginx.

## 2.13.1 (2026-11-17)

2.13.1 keeps a dataset's shares until its deletion finishes, so the manager who started a deletion can still follow,
cancel and resume it, and updates Next.js to 16.4.6 for two cache advisories. No migrations: the standard upgrade
steps.

### Fixed

- **Next.js 16.4.6**, for GHSA-mfr8-8qww-v76h and GHSA-vc7v-qv4w-wrv8 (moderate: information leaking across root
  params through `'use cache'` and `unstable_cache`, neither of which Freedom Ridge uses). `next build` now refuses
  16.4.3, so building 2.13.0's frontend from source fails; 2.13.1's builds again. Release images aren't affected.
- **A dataset keeps its shares until its deletion finishes.** Deleting a dataset removed its shares with users and
  groups among its first tables, long before its samples. On a large dataset, the manager who started the deletion
  then lost the dataset while it was still being deleted: it left their list, and they could no longer open it,
  follow or cancel its deletion, or resume it once it had stopped (cancelled or failed); only an administrator
  could. The Groups section stopped listing it for its groups too. The shares now go with the dataset row itself,
  the deletion's last step. Until then a user or group with a share in the dataset can't be deleted: the answer
  (409) names the dataset, by name and id, and says to resume or finish its deletion first. A deletion under way
  when you upgrade finishes as before; one that had already removed the shares still needs an administrator if it
  stops.

## 2.13.0 (2026-11-16)

2.13.0 lets one server serve several teams: user groups, and a level for each share of a dataset (view, tag, edit
or manage), checked on every write to it. Nobody loses access in the upgrade, but power users gain six actions
that were admin-only, and a dataset made global from now on starts at view; read the upgrade notes. A dataset's
default image field is now set in Dataset Settings, not by whoever last picked one. One migration, which touches
no samples.

### Upgrade notes

- One database migration, `0033_access_levels.sql`, applied with `scripts/apply_migrations.sh` (step 4 of
  [Upgrading](docs/UPGRADING.md)). It adds groups, a level on every share of a dataset and the everyone level of a
  global dataset, and takes a moment: it touches only users, datasets and their shares, never samples.
- **Nobody loses access.** Existing shares and dataset owners become edit shares, and datasets already global when
  you upgrade get the everyone level edit, so nothing changes for them.
- **A dataset made global after the upgrade starts at view**, including one created global from the SDK or the API
  (`Dataset(name, is_global=True)`, `POST /api/datasets` with `"is_global": true`), which before this release let
  every power user edit it. Pass `everyone_level="edit"` to keep it editable by every power user:
  `Dataset(name, is_global=True, everyone_level="edit")` or `client.create_dataset(..., everyone_level="edit")`
  (`"everyone_level": "edit"` with the API); for a dataset that exists, `set_everyone_level("edit")` or Everyone's
  level in Dataset Settings.
- **Power users gain six actions that were admin-only**, wherever they have edit, which after the upgrade is every
  dataset shared with them and every dataset that was already global: delete a sample, bulk delete, delete
  embeddings, delete unlinked objects, revert to a version, and change the dataset's display settings (description,
  media fields, colours, the default view). **Deleting samples that no version holds can't be undone except from a
  backup. Nor can a revert's deletion of the samples added since the version**: its undo snapshot brings back their
  fields and tags, not their embeddings, map positions, hashes or concept scores. An admin who doesn't want every
  power user to have these lowers a global dataset's everyone level, and its existing shares, to tag or view (in
  Dataset Settings, or with `Dataset.set_everyone_level` and `Dataset.grant_access` from the SDK).
- **A dataset's `owner_id` no longer gives access by itself.** The migration gives each owner an edit share, and
  creating a dataset gives its creator one; removing that share removes their access, as for anyone else.
- Shares, groups and everyone levels belong to each instance: they aren't synced to followers, and a follower's
  mirrors keep their own.

### Added

- **User groups and access levels per dataset** ([Authentication](docs/AUTHENTICATION.md#access-levels)). A dataset
  is shared with users and with groups, each at a level: **view** (browse, filter, search, export, compare versions,
  save and share views), **tag** (add and remove sample tags: the `tags` field only, and a mirror's own `@local.tags`),
  **edit** (add, change and delete samples, fields, embeddings and concepts; versions and revert; display settings;
  anyone's public views) or **manage** (who has access and at what level, visibility and the everyone level, the
  name, deleting versions and the dataset). A user's level is the highest of their own share, their groups' shares
  and a global dataset's everyone level (view, tag or edit); a guest has view at most, and an administrator manage
  everywhere. Every write to a dataset checks the caller's level there, so the SDK and API tokens follow it too, and a
  refusal answers 403 `This needs <level> access to the dataset`. Administrators create groups and choose their
  members under Settings → User Management; a manager shares the dataset in the Access section of Dataset Settings.
  `GET /api/datasets` and `GET /api/datasets/{id}` answer the caller's `access_level`. Levels don't separate the
  files samples point at: local files under `FRIDGE_DATA_ROOT`, and a bucket several teams share under different
  prefixes, can be reached from any of their datasets; a bucket per team, with a storage configuration limited to the
  team's datasets, is separated ([Authentication](docs/AUTHENTICATION.md#files-are-not-separated-between-teams)).
- **The SDK shares datasets with groups and at a level** ([Python SDK](docs/SDK.md#sharing-a-dataset)):
  `Dataset.grant_access(user_id=None, *, group=None, level=None)`, `revoke_access(user_id=None, *, group=None)`,
  `list_access()` with `everyone_level` and `group_grants`, `set_everyone_level(level)` and the `access_level`
  property, with the same calls on the client. `grant_access(user_id)` without a level still makes an edit share and
  leaves an existing share's level alone, so existing scripts work unchanged. `Dataset(...)` and
  `client.create_dataset(...)` take `everyone_level`, and `to_patches` and `sync_between_instances` give the dataset
  they make the source's everyone level.
- **The Groups section shows where each group has access** (Settings → User Management): each group lists the datasets
  it is shared with and its level in each, as links, with a dataset being deleted marked. Levels are still changed in
  the dataset's own Access section. **Several members are added at once**: Add members opens a list of the active
  people who aren't in the group, filtered as you type, and one press adds everyone ticked.
- **The dataset's default image field is a setting** (Dataset Settings → General, under Media Fields): "Grid opens on"
  and "Sample view opens on", saved with the other display settings and needing edit. Both View selects mark the
  default.

### Changed

- **Sharing a dataset is a manager's, no longer only an administrator's**: the access list, granting (up to manage)
  and revoking, visibility and the everyone level, the name, deleting a version, deleting the dataset and resuming
  its deletion need manage in the dataset. Creating a dataset, its storage configuration, patch-vector imports and
  index reviews stay an administrator's.
- **Stopping, resuming or discarding a job** takes manage in its dataset, or being the user who started it while they
  still have the level it needs; anyone with edit stops a map re-fit. A patch-vector import and a mirror's sync stay
  an administrator's. Changing, sharing or deleting another user's public view takes edit in its dataset.
- **A compute worker claims a dataset's jobs, and keeps them, only while its owner has edit there**, no longer view: a
  job's result is a write to the dataset. A worker whose owner drops below edit loses the job at its next heartbeat,
  upload or completion, as when the owner's access is removed.
- **Choosing an image field in a grid or in the sample view no longer changes the dataset's default**, for anyone,
  administrators included: it changed it on every pick an administrator made. The choice is your own, and the
  browser remembers it for that dataset, as it remembers the grid's sort; choosing the default again goes back to
  following the default.

### Fixed

- **The dataset page opens when the browser refuses storage** (site data blocked, some private windows): it showed
  "Something went wrong", from the embeddings panel and the panel layout reading storage unguarded. Nothing is
  remembered there, and everything else works.

## 2.12.1 (2026-11-13)

2.12.1 adds a setting for deployments that would rather keep filter text out of the address bar:
`FRIDGE_LIVE_ADDRESS=off` makes the dataset and snapshot pages leave their address as 2.11 did, while links and Copy
link still work. On by default. The README shows the live demo. No migrations: the standard upgrade steps.

### Added

- **A setting switches the live address off: `FRIDGE_LIVE_ADDRESS=off`.** The address of a dataset's page names
  the filters (field names, values, class names, map region coordinates), so 2.12.0 put that text in browser
  history and whatever it syncs to, in the server's and proxies' access logs on each reload, and in screenshots.
  With the setting off, the address stays `/datasets/<id>` and a version's snapshot page keeps its path alone.
  Back, Forward and a reload still restore the filters and the open sample, which each history entry keeps in the
  browser; Copy link and a view's link copy whole links as before, and a link still opens, its parameters then
  leaving the address. It changes only the address: an opened link is still requested once with its parameters,
  and the snapshot page's search still goes in the URL of its samples request, so access logs have those either
  way. The frontend reads it when it starts (`docker-compose.prod.yml` and `docker-compose.try.yml` pass it on);
  unset, the address follows the page as in 2.12.0. When the frontend can't be asked, the pages treat the setting
  as off.

## 2.12.0 (2026-11-13)

2.12.0 puts a dataset page's state in its address. The address follows the applied filters, the grid's sort and the
open sample, so copying it, bookmarking it or refreshing the page lands on the same view, and Back and Forward step
through applied filter changes and opening and closing a sample. A version's snapshot page keeps its search, saved
view, page and open sample the same way. Copy link stays, and still says why when a state can't be linked; while the
screen holds one (a big Select All), the address names no filters. No migrations: the standard upgrade steps.

### Added

- **The address of a dataset's page follows its filters and the grid's sort**. Each applied filter change
  puts the page's own link to the filters in the address (`?q=` text when every chip can be written so, else `?f=`,
  `?view=<slug>` while a public view is applied as it was saved), and a sort change rewrites it without a new
  history entry. A bookmark, a reload or the address pasted elsewhere opens the same filters and sort, and Back and
  Forward step through the filters with their addresses. A reload reopens the entry it is on, drafts included, and
  no longer applies the default view over a page that had none. Filters no link can hold (a big Select All, an
  expired selection's chip, over 6,000 characters) leave the filters out of the address, which keeps only the
  sort and the sample open: it never names filters that aren't on screen. The filter text is in the address, so
  it is kept in browser history and in server and proxy logs.
- **The address also holds the sample whose view is open** (`sample=<id>`). Opening one is a history entry,
  next and previous change it without new ones, Back closes the view and Forward opens it again, and a reload or the
  address pasted elsewhere opens the same sample. A `sample=` link keeps it in the address while its view is open.

- **The address of a version's snapshot page holds what it shows.** The search, the saved view (by the name the
  version recorded), the page and the open sample are in the address (`search=`, `view=`, `page=`, `sample=`), so a
  bookmark, a reload or the address pasted elsewhere opens the same samples; a version doesn't change, so the link
  shows the same for as long as the version exists. Back and Forward step through searches, views, pages and
  opening a sample. Closing a sample goes back to the entry before it was opened, and Previous and Next stay on one
  history entry. A Compare link keeps its parameters through all of it. An address naming a sample that isn't on
  its page says so. The search text is in the address, so it is kept in browser history and in server and proxy
  logs.

### Changed

- **A link replaces the filters in the entry it opens.** The filters the browser kept for the dataset are no longer
  one Back away after a link opens: the address there says the link's filters, and Back leaves the dataset. A link
  that can't be opened (a view that's gone, a field that no longer exists) still says why, and the address then
  shows what the dataset opened on. Copy link writes `?view=<slug>` for a public view applied as it was saved.

### Fixed

- **Copy link no longer leaves an unhandled error in the browser when it can't make the link** (a temporary or
  expired selection, or a link too long). It says why, as before; when the browser had already refused the clipboard
  write, the refusal was also reported as an unhandled promise rejection (in the console, and as an error overlay in
  development).

## 2.11.3 (2026-11-13)

2.11.3 makes zooming and panning a sample with a segmentation mask fast again: the mask is painted once and the view
scales it, where every pan and zoom step repainted it. A follower's sync error names a slow connection to its primary
when that is the cause, instead of suggesting a faster disk. No migrations: the standard upgrade steps.

### Fixed

- **Zooming and panning a sample with a segmentation mask shown is fast again.** The mask was painted again on every
  pan and zoom step, pixel by pixel at the displayed size, looking each pixel's class colour up anew, so moving around
  a large masked image crawled while heatmaps and other overlays stayed smooth. It is now painted once from a table
  of its class colours and stretched onto the image as before, and the view scales it; it is painted again only when
  the mask, its colours, its opacity or its hidden classes change. Hovering a mask whose shape differs from its image's
  names the class under the cursor; it read the wrong pixel before.

- **A follower's sync error names a slow connection to the primary when that is the cause.** A step that spent most
  of its time limit reading from the primary had a second or so left to write, and its error then read "took longer
  than 1 s to write here", suggesting a faster disk. It now says how long the reading took and what time was left.

## 2.11.2 (2026-11-12)

2.11.2 fixes followers that stopped syncing for good after their primary took in a large batch: a sync step that took
more than 5 seconds to write was cancelled and retried the same way forever, for samples and, found on the way, for
vectors and map coordinates. A follower now writes new samples about seven times faster, writes each step in a
transaction of its own with a deadline, and runs one sync of a primary at a time. While a slow step runs (at most 10
minutes), creating a dataset on that follower answers 503 and field changes and deletes wait. It also brings back the
index lookups the image grid used for a selection or a search's results before 2.11.0. No migrations: the standard
upgrade steps. A follower stuck on this resumes at its next sync after upgrading.

### Fixed

- **Two syncs of one primary can no longer run at once on a follower.** A sync was queued only when none was waiting
  or running, but two requests at the same moment (the once-a-minute schedule and a tag sent to the primary, say)
  could each queue one, and the second could start while the first ran. Both then wrote the same copies, which can
  fail a copy with a duplicate-sample error. Now the second waits for the first to finish; the jobs list shows it as
  waiting for that primary's running sync. Syncs of different primaries still run side by side.

- **A follower no longer stops for good when a step of its sync takes more than 5 seconds to write.** Its steps
  wrote their rows inside the job queue's own publication, which has 5 s: two blocks of new COCO samples (8,192, with
  their vectors) took longer on a desktop, every retry rebuilt the same step, and the copy stopped there with "Operation
  exceeded its database time budget" until someone noticed. A ranking of a large map, or 2,000 changed vectors written
  into a mirror's own vector indexes on a small server, would stop it the same way. Now the steps that write samples,
  vectors and map coordinates (while copying and from the feed), and the step that ranks a map, write in a transaction
  of their own and commit the job's progress in it: each statement may take 120 s and the whole step 10 minutes (a
  ranking 25 minutes). Two blocks that take longer are written one at a time for the rest of that sync; one block, a
  step of vectors or a ranking that does is shown as the mirror's error on the Primaries page, by name, and tried again
  on a later sync. The follower's other steps (its settings and shared views, the feed's page acknowledgements, and
  resuming into a copy kept after a primary restore) still write within the 5 s.

- **A follower writes a large batch of new samples about seven times faster.** After its primary took in thousands of
  samples at once, the follower inserted the new ones, then matched each to the primary's sample by comparing it with
  every other new one: 45 s for a batch of 8,192 COCO samples, measured. It now asks once which samples it already
  has, gives each statement only its own rows, and matches them in one pass: 7 s for the same batch. The rows
  written are the same.

- **The image grid, the top bar's count and the sidebar show a selection or a search's results quickly again.**
  Since 2.11.0 the images of a list of samples (the images listed and the images of the objects listed) were found
  by reading every image of the dataset. For a list of up to 1,000 samples they are found by index again. Measured
  on copies, with JIT off as in 2.11.1, the count takes:
  - COCO (5,000 images): 0.1 ms instead of 7 ms for 25 samples, 2.3 ms instead of 9 ms for 1,000;
  - Open Images (41,620 images): 0.1 ms instead of 84 ms for 25 samples, 3.6 ms instead of 84 ms for 1,000.

  A longer list is read as before. The rows are the same.

## 2.11.1 (2026-11-12)

2.11.1 fixes the slowdowns 2.11.0 brought to the public demo and one older one: the object grid after Find Similar or
a selection, datetime fields without an index, a dataset page's coverage counts, and the server pausing for the first
map reduction after a start. The app's database connections no longer compile queries (JIT), the production compose
file passes `FRIDGE_MEDIA_RENDERS`, and the SDK gains `dataset.count()` and `add_samples(..., replace_tags=True)`. No
migrations: the standard upgrade steps. The first searches after the restart are slower while caches warm; run one
search on each dataset after upgrading.

### Added

- **`dataset.count()` and `len(dataset)`** give the number of samples in a dataset, as `dataset.all().count()` did.
- **`add_samples(..., on_duplicate="update", replace_tags=True)`** makes an existing sample's tags exactly the ones
  sent, removing the others, tags added in the app included. Tags are still merged by default. The API takes it as
  `"replace_tags": true` next to `"on_duplicate": "update"`, and refuses it with any other mode. With a server older
  than this, the SDK raises after the write, saying the tags were merged.

### Changed

- **The server no longer compiles queries to machine code (JIT) before running them.** PostgreSQL compiled any query
  it estimated to be costly, again at every run, and the app's filters often look costly while running in
  milliseconds: in production, the object grid's count took 651 ms, 539 ms of it compiling, and 21 ms without. No
  query measured ran faster with JIT. The app's own connections (the API and the job runner) now turn it off;
  scripts and other clients of the database keep the server's setting.

### Fixed

- **The object grid shows a selection or a search's results quickly again.** Since 2.11.0, when the object grid
  showed the results of Find Similar, or any other list of samples, its count and its page read every object of the
  dataset, and PostgreSQL first compiled each of them to machine code (JIT) because it overestimated their cost. Both
  now find the listed objects and the objects of the listed images directly. Measured on copies, the database
  answers each of them in:
  - COCO (37,000 objects): 0.1 to 0.2 ms instead of 0.2 to 0.3 s;
  - Open Images (304,000 objects): 8 to 15 ms instead of 0.3 to 0.4 s.

  The rows are the same.

- **Datetime fields without an index are read once a sample again** by the sidebar's and `/stats`' earliest and
  latest values, a grid sorted by such a field, and `/aggregate`'s values. Since 2.11.0 each read the field's text
  for every one of the dozen times the instant rule names it, and for a sample with large metadata (stored
  compressed, such as an image with many detections) each read decompresses all of it. Measured on copies of COCO,
  KITTI and iNaturalist: the sidebar's bounds take 0.14 s instead of 1.3 s on COCO's 5,000 images (0.09 s instead
  of 0.5 s on KITTI, 0.22 s instead of 0.33 s on iNaturalist), and a newest-first page 0.29 s instead of 0.82 s on
  COCO. On a dataset with small metadata a sorted page can take a few milliseconds longer (iNaturalist: 0.12 s
  instead of 0.10 s). The answers are the same. Filters on such a field still read it a few times a sample.

- **The first Run UMAP reduction after the server starts no longer stops the app for about 5 seconds.** The server
  loaded the UMAP library on the loop that answers every request, so until it had loaded (about 5 s, measured), no
  page, filter or sign-in got an answer. It now loads in the background with the fit, and the longest wait measured
  for another request during a first reduction went from 5 to 10 s down to about 0.2 s.

- **A dataset page opens without waiting seconds for its coverage counts.** The counts of samples with each vector
  field (the "N of M embedded" signal and the grid's missing-vectors warning) folded every vector row's field name
  with a regular expression and joined each row to its sample: about 5 seconds on a million vectors, every time a
  dataset page opened, longer on the public demo while guests' requests queued. They now count each stored field
  once and only fold a patch field's tiles: about 0.6 s on the same dataset, with the same numbers.

- **`FRIDGE_MEDIA_RENDERS` works in the production compose file.** `.env.example` documents it (how many thumbnails,
  crops and overlays each backend process renders at once), but `docker-compose.prod.yml` didn't pass it to the
  backend, so setting it did nothing. Unset, each process still renders as many as it has CPUs.

- **The database image builds again.** `Dockerfile.db` pinned PostgreSQL 18.6 but took the newest PostGIS, and the
  newest (3.7.0+dfsg-1.pgdg12+2, built for PostgreSQL 18.7) needs a server function 18.6 lacks: a fresh build's
  database refused to load PostGIS ("undefined symbol: heap_datum_check"). PostGIS is now pinned with the base, to the
  build 2.11.0's released image has. An image built from an earlier release's `Dockerfile.db` since that PostGIS was
  published (2026-11-11) has the same fault: rebuild it from 2.11.1; the database's data is untouched.

## 2.11.0 (2026-11-11)

2.11.0 gives each object sample its image in a column of its own, `samples.parent_id`, so deleting an image
deletes its objects, the image and object grids link through it, and objects whose image is gone can be found and
deleted. Dates and times in metadata compare as the moments they name, however they are written, and indexed datetime
fields are rebuilt on the moment. A lasso drawn before its map was laid out again keeps filtering and warns instead of
being dropped, a bulk delete refuses it, and a saved view can be updated with the current filters. Index builds run one
at a time on the server. It also fixes the Edit User dialog dropping a typed password, and histogram, sort and SDK
datetime bugs. Six migrations; two of them need the app stopped (about a minute for a few hundred thousand objects).

### Upgrade notes

- **Stop the app before the migrations.** Six database migrations, applied with `scripts/apply_migrations.sh` (step 4
  of [Upgrading](docs/UPGRADING.md); see [Upgrading to 2.11.0](docs/UPGRADING.md#upgrading-to-2110)). `0029` and
  `0030` refuse to run while anything else is connected to the database, as `0021` did; the other four take a moment.
  - `0027_map_layouts.sql` adds a small table for each embeddings map's layout id, and `0028_view_updated_at.sql` a
    column saying when a saved view's filters last changed, with the trigger that stamps it; neither changes a row.
    Every map keeps the layout it has: a lasso saved before the upgrade counts as drawn on it.
  - `0029_object_parent_column.sql` gives every object sample its image in a new column. It checks the free disk first
    and prints its progress. It links about 13,000 objects a second on a large table (3.2 million in 4 minutes,
    measured) and indexes them again (7 s for 3.2 million); other samples cost only the new indexes, about 0.6 s a
    million. If it fails or is interrupted, nothing has changed and it can run again.
  - **`0029` deletes the object samples whose image no longer exists**: those whose `metadata.parent_id` is an id no
    sample has any more, in any dataset. Their vectors go with them, and followers delete them too. It prints, per
    dataset, how many it deleted, and how many objects it kept with no image because they name another object or a
    sample of another dataset, have a `parent_id` that isn't a sample id, or have none. On a follower, a mirror's
    objects aren't deleted: they go when the primary deletes them.
  - `0029` stops, naming it, if an array field is already called `parent_id`: copy that field to another name and
    delete it, then upgrade. A follower of a primary on 2.10.x or older that has an array field named `parent_id`
    refuses that dataset and says to rename the field on the primary.
  - **`0030_object_parent_key.sql` adds the key that deletes an image's objects with it**. It checks every object's
    image in one pass: 2.3 s for 3.2 million objects among 4 million samples, measured. An object whose image was
    deleted after `0029` linked it (a database that ran `0029` and then deleted images before `0030`) is deleted, and
    counted, as `0029` deletes its orphans; on a mirror, or in a dataset being deleted, it is kept with no image.
  - `0031_metadata_instant.sql` adds one function, `metadata_instant_v1`, the rule that reads a datetime field's text
    as an instant, and changes no rows. `0032_datetime_index_rebuilds.sql` builds and drops no index: it marks each
    indexed datetime field not indexed and queues its rebuild, so it takes seconds.
- **Once the app is up again, run `VACUUM (ANALYZE) samples;` in psql once**: every object `0029` linked leaves an old
  row version behind until then.
- **Indexed datetime fields are rebuilt in the background.** They now compare as moments, so their indexes, built on
  the stored text, are rebuilt on the moment. Until its new index is built, a field shows
  **Rebuilding** in Dataset Settings → Indexes, and filters, sorts and bounds on it give correct results without the
  index (slower on a large dataset). The rebuilds run smallest dataset first, and Background jobs shows each as a
  field index build ([Upgrading](docs/UPGRADING.md#upgrading-to-2110)).
- **One index build at a time on the server, field indexes before vector indexes.** A `CREATE INDEX CONCURRENTLY`
  waits for every other one's snapshot, even on another table, so a field index built during an hours-long vector
  index build waited it out and could fail on its one-hour budget. Now every index build (promote, the index advisor's
  Index, `build_ann_index`, the rebuilds, a restore of a removed index) is started only when no other one runs: one
  queued meanwhile waits unstarted, holding nothing, so its dataset's other jobs run, and Background jobs and the
  Indexes tab say what it waits for. The rebuilds go field indexes first (minutes) and vector indexes after (hours). A
  field rebuild on a dataset with an unfinished rename, clone or clear (a stopped one too) waits for it, shown as
  waiting with the job named, instead of failing every day. Creating an array field (and a follower adding its
  primary's) is refused with 409 and `Retry-After` while an index build runs, instead of waiting it out: the SDK
  retries it for up to two minutes, and a follower's sync waits and tries again.
- The API no longer answers 409 `map_refitted` to a filter holding a lasso drawn before its map was re-fitted: it
  filters by it. An SDK script that relied on that refusal gets the samples the polygon selects on the current map.
- **Followers:**
  - **Upgrade followers soon after their primary.** A shared view, and a relayed patch search, is evaluated by the
    server that runs it. Until a primary and its followers all run this release, the same filter on a datetime field
    whose values carry offsets or mixed spellings (`T` or a space, `Z` or `+00:00`) can count differently on each
    side, and one on `last_modified_at` matches nothing on a server still on 2.10.x. Nothing breaks and no protocol
    changes; the answers agree once both are upgraded. A follower rebuilds its own datetime indexes after its upgrade,
    as a primary does.
  - A new lasso still records the map's model (`model_id`) beside its layout, in 2.11 only, so followers on 2.10 or
    earlier keep answering relayed searches that hold one (they refuse a lasso without it on a re-fitted map). 2.12
    stops writing it: upgrade followers to 2.11 or later before their primary takes 2.12.

### Added

- **A lasso warns when its map was laid out again after it was drawn.** A lasso now records the layout of the map it
  was drawn on. When the map is laid out again, by a re-fit, Run UMAP reduction, or an upload of coordinates that
  moves its points, the lasso's chip turns amber ("This map was laid out again after this selection was drawn. It may
  select different samples now. Redraw it or remove it.") and a toast says so once. That covers applied chips, the
  draft, saved views, the default view and links. Lassos saved before this release warn once their map is first laid
  out again.
- **Update this view.** When the filters you opened from a saved view (in Saved Views, as the dataset's default view,
  or from its link) differ from it, its owner or an admin can replace the view's filters with them: Saved Views offers
  "Update this view", after a confirm naming the view. Its name, link and sharing stay, and a default view stays the
  default. A stale lasso's chip says so ("…then use Update this view to save it.") when you may. Anyone else, and a
  mirror's copy of a view on its primary, is offered only saving the filters as a new view. If someone changed the
  view's filters after you opened it, the update is refused ("This view changed since you opened it") rather than
  written over theirs, and Saved Views offers to open it again or save yours as a new view. The API is
  `PATCH /api/datasets/{id}/views/{view_id}/content` with the new `content` and the `updated_at` you read (409
  `view_changed` when it moved; without it the last writer wins). Views now return `updated_at`, which the database
  sets whenever a view's filters change, whoever changes them: an update, a version restore, a mirror's sync.
- **Finding and deleting object samples with no image.** An object whose `parent_id` names no image of its dataset
  is still accepted (its image may come in a later request, and links it then); what stays unlinked can now be seen
  and removed. `POST /api/datasets/{id}/objects/unlinked` counts them by kind (its image is gone, it names a sample
  of another dataset, it names another object, its `parent_id` isn't a sample id, it has none) and returns the
  filter that shows them; for someone who may edit the dataset it first links the objects whose image is there.
  `POST /api/datasets/{id}/objects/unlinked/delete` (admin) deletes the kinds named, by default only the objects whose
  image is gone, as a bulk delete job whose result counts them; never on its own, and refused on a mirror. The SDK
  has `dataset.unlinked_objects()`, `dataset.unlinked_objects_view(kinds)` and
  `dataset.delete_unlinked_objects(kinds)`. In the app, the Objects grid says "⚠ N objects have no image" when there
  are any; clicking it shows them, and an admin can delete those whose image is gone from there.
- **`last_modified_at` can be filtered**, like `created_at`: in the filter card, the query language, links and
  views, and by its histogram's bars. It was read as a metadata key, so a filter on it matched nothing. The sidebar
  shows its date slider on a dataset small enough to compute every field; on a larger one its bounds would mean
  reading every sample on each visit (no index covers it, and one would slow every edit).

### Changed

- **A bulk delete by a filter holding a lasso drawn on an earlier layout of its map is refused.** Deleting samples,
  or a field's vectors, by such a filter (the API, or the SDK's `delete_samples` and `delete_embeddings` on a view)
  answers 409 (code `stale_lasso`) naming the map, and is checked again as the job runs: if the map is laid out again
  after the delete was submitted, the job fails and deletes nothing more. Redraw the lasso, or remove it. Tagging and
  metadata edits by such a filter go ahead and name the maps in their answer (`stale_lassos`); the SDK warns
  (`fridge.StaleLassoWarning`), as it does when a query's filter holds one, and the app's tag dialog says so, with
  the count, before applying.
- **A re-fitted map no longer removes a lasso drawn on it before.** The lasso was refused and dropped, from the bar,
  from a saved view as it opened, and from the scatter's draft. It now stays and keeps filtering, on the new map, with
  the warning above, until you redraw or remove it.
- **The `parent_id` field can't be renamed or cleared, and no field can be renamed or copied over it, on a dataset
  with object samples** (409, saying why): every object would lose its image at once. Writing one sample's
  `parent_id` (a PATCH, a bulk set) re-points that object and stays allowed. A dataset without objects is unaffected.
- **The filter sidebar no longer lists `parent_id`** and computes nothing for it, on either grain. It is still a
  field: the query text, the stage editor's field search, links and the SDK filter on it, and the sample modal shows
  it with the other metadata.
- **An object sample's image is kept in a column of its own, `samples.parent_id`.** Triggers fill it from
  `metadata.parent_id` on every write when that names an image of the same dataset, whichever of the object and its
  image is written first, and leave it empty otherwise. `metadata.parent_id` is still what clients write and read.
  `parent_id` can't be the name of an array field any more.
- **The image and object grids are linked through that column.** When a filter, a selection or a lasso on one grain
  carries over to the other (the object grid showing the objects of the matching images, the image grid the images
  of the matching objects), and when the object grid is ranked by an image search, an object's image is read from
  `samples.parent_id`. The rows are the same; a count visits each row once instead of searching every partner for it:
  on 3.2 million objects, counts that ran past a minute take 1 to 2 s, and the grids' pages are as fast or faster. A
  filter for images with a matching object, sent without a grain, no longer returns an object that another object
  names as its parent: it isn't an image. A filter on the field `parent_id` still reads `metadata.parent_id`.
- The index advisor lists `idx_samples_parent_id` as needed, and never offers to remove it: the trigger that links
  objects to an image when it arrives reads it.
- **Deleting an image deletes its object samples**, whatever deletes it: one sample's delete, a bulk delete, a
  version restore that removes the samples added since, a dataset's deletion, and a delete in psql (a database key
  on `samples.parent_id`). Their vectors, map points and hashes go with them, and followers and statistics are told
  as for any delete. The counts name them: the single delete answers `objects_deleted`; a bulk delete's result has
  `objects_deleted` beside `deleted_count` (the samples it targeted), and job history says "1,200 samples deleted,
  and 9,840 objects with their images."; a restore's `samples_removed` includes them, and so does the count the
  app's revert asks with. A bulk delete deletes an image's objects even when its filter or `excluded_ids` left them
  out, and counts them in `objects_deleted`. Objects that name no image (a junk `parent_id`, an image of another
  dataset) are never deleted this way. An image with objects can't be moved to another dataset. An object written
  while its image is being deleted is refused with a 409 that the SDK retries; written again, it has no image. The
  key makes adding objects slower: through `add_samples`, 11% for 3,000 objects and 16% for 50,000 (measured on a
  small table); in plain SQL on 4 million samples, about 5,400 a second instead of 7,000. Deletes take about 13%
  longer. Adding images costs nothing more.
- A follower's mirror keeps the objects its primary keeps when the primary deletes their image (a primary on 2.10.x
  or older keeps them; a 2.11 one deletes them, or re-points them): its sync clears their `metadata.parent_id` before
  it deletes the image, so they keep their sample ids and `@local.` fields.
- **Find unlabeled regions** (object grain) reads the objects of the images it finds from `samples.parent_id`, through
  its index, to leave out the regions already labeled.
- **Dates and times in metadata compare as moments.** On a field declared `datetime` (and a mirror's own
  `@local.` datetime fields), filters, sorts, the histogram, the sidebar's bounds, `/stats`, the SDK and the query
  language compare the moment a value names, not its text: `2026-01-01T10:00:00+02:00` is the same moment as
  `2026-01-01T08:00:00Z`. A value written without an offset is UTC, and a date alone is midnight UTC. What you
  stored is shown as you stored it. Before and after, on the KITTI importer's Berlin-time values
  (`2011-09-26T13:02:45.123456+02:00`), `captured_at >= 2011-09-26T12:00:00Z` matched that sample (the text
  `13:02` sorts after `12:00`) and now doesn't (it is 11:02:45 UTC). Data written in UTC, or without offsets,
  gives the same answers as before, except:
  - **A date means a whole UTC day**, for `=`, `!=`, `<=`, `>` and now `in` too: `in (2026-01-01)` matched only
    the text `2026-01-01` and now matches that whole day. A value with an offset belongs to its UTC day:
    `2026-01-01T23:30:00-05:00` is in `= 2026-01-02`. To filter by local days, store local time as its own
    field ([Dataset management](docs/DATASET_MANAGEMENT.md#dates-and-times)).
  - **A range on a datetime field needs a date and time:** `captured_at > soon` is refused (400) instead of
    comparing text. Equality with text that isn't a date still compares text, so `captured_at = unknown` finds
    a stray `unknown`.
  - **Samples whose value isn't a date and time** (`2026-02-30`, `n/a`, a number) never match a range, sort
    after every datetime with the samples that have none, and count as missing in the histogram.
- **An indexed datetime field is indexed on the moment it names**, not its text, so range filters, sorts and
  bounds on it use the index. Dataset Settings → Indexes now lists datetime fields too.
- **Sorting by a datetime field puts the samples without one last, oldest or newest first.** An indexed field's
  pages still come from its index; an unindexed field's newest-first page reads the written dates first and
  computes moments only for the samples near the page.
- **The sidebar's date slider sends only the end you moved.** An end left at its limit adds no bound, so newer
  samples, or ones within a fraction of a millisecond of the limit, are no longer cut off, and a handle dragged
  back to its end reaches it. Its dates are UTC and say so. The filter card's date picker is labelled UTC (a
  value without an offset is UTC) and shows a value written with an offset as its UTC time. The histogram says
  "UTC" with a datetime bar's range, and its axis shows dates instead of epoch seconds.
- **The SDK sends a `datetime` without a time zone with the machine's offset.** In metadata and in filter values, a
  Python `datetime` with no time zone now goes with the offset of the machine running the script, so it names the
  instant the script meant (a date and time written without an offset means UTC). This changes what a script
  writes. On a machine in Chicago in January, `metadata={"captured_at": datetime(2026, 1, 15, 10, 30)}` was stored
  as `"2026-01-15T10:30:00"` and is now stored as `"2026-01-15T10:30:00-06:00"`. A `datetime` with a time zone, a
  `date` and text are sent as before, and values already stored don't change. To store clock time without an
  offset, pass it as text.
- **`created_at` and `last_modified_at` follow the rule every datetime follows.** A value means the UTC day, minute
  or second it was written to, whatever its offset, for `=`, `!=`, `in` and `not in` too:
  `created_at = 2026-01-01T10:00+02:00` and `last_modified_at in (2026-01-01)` matched nothing, as the stored moments
  carry fractions of a second. A value written with a fraction is still that exact moment.
- **A datetime filter's chip shows its time.** A bound with a time of day is shown in UTC, to the precision it
  was written (`captured_at ≥ 2026-01-01 08:00 UTC`); it showed the date alone, so `08:00` and `20:00` read the
  same. A bound written with an offset is shown at its UTC time.
- **A new metadata field is a datetime only when its values are written the one way the database reads them**
  (`YYYY-MM-DD`, then optionally `T` or a space, `hh:mm`, `:ss`, a fraction and `Z`, `±hh`, `±hhmm` or `±hh:mm`).
  For example, a new field whose values are written `2026-01-01T10` (an hour without minutes) was typed
  `datetime` and is now `string`; so are `2026-01-01T1000`, `2026-01-01T24:00:00` and a comma fraction, which
  Python's parser read but the database can't. Fields already registered keep their type.

### Fixed

- **An object whose `metadata.parent_id` is a number beyond 2,147,483,647 no longer makes the image or object grid
  fail** while a filter links the two grains.
- **A histogram bar of a time-named field typed text no longer stages a filter that can't match it.** Such a field
  (`seen_at` whose first value was `unknown`) keeps time bars, but its filters compare text, so a click staged the
  bar's edges as numbers. Its bars now say to declare the field a datetime (Dataset Settings) to filter by them.
- **Renaming or clearing a field whose index is being rebuilt removes its old index.** The index on its text,
  named for the old field, stayed behind; a renamed field is now rebuilt under its new name. The background
  (bulk) rename and clear refuse such a field until its rebuild is done.
- **Sorting by an indexed number field puts the samples without a value last from largest first too.** They
  came first, because the index holds them there. The page is still read from the index, in two parts: the
  samples with a value, then the rest by id.
- **A histogram bar's filter returns exactly that bar.** A datetime field's bars cover whole microseconds and
  are labelled with their first and last one, so the `>=` and `<=` a click stages match the bar's samples; float
  edges drifted a microsecond. `created_at = infinity` counts as missing instead of failing the histogram.
- **Datetime bounds are the earliest and latest moments**: the sidebar's (filtered or not), `/stats` and the
  bounds kept at ingest compared text, so a value with an offset could be the wrong end.
- **The histogram of a datetime field no longer fails on a value that isn't a date and time.** A field typed
  datetime holding `2026-02-30` or `2026-01-01 n/a` made its histogram fail with an error 500; such values now
  count as missing. `24:00` and a leap second (`:60`) are no longer binned as the next day or minute but count as
  missing too, and a value without an offset is binned as UTC whatever the database's time zone setting.
- **A `datetime` or `date` anywhere in an SDK request no longer fails with "Object of type datetime is not JSON
  serializable"**: a filter value (`dataset.filter(captured_at__gte=date(2026, 1, 1))`, a filter dict a script
  builds), values for `set_values`, `set_values_per_sample`, `lookup_samples`, `client.update_sample`,
  `client.bulk_set_metadata` or `client.add_samples`. It is sent as metadata is.
- **An admin's password reset in the Edit User dialog can no longer be lost.** The new password had its own Reset
  button, and **Save Changes** (or Enter in the field) closed the dialog without it, so the user kept their old
  password and nothing said so. The dialog now has one button, named for what it does: **Save Changes**, **Reset
  Password** when only a new password is typed, or **Save and Reset Password**. A typed password is reset first; if
  the server refuses it, nothing else is saved and the dialog says why.

## 2.10.0 (2026-11-11)

2.10.0 makes versions keep more of what a dataset was: who made each one, its public saved views and the view it
opened on, and, for history brought in from another system, the date and author it had there. Reverting in the app
puts the dataset back to exactly the version after saying what it will delete, and reverting or deleting a version
now takes an admin. Vector index rebuilds go one at a time, smallest first, with Retry in the jobs list. Media from
S3 is streamed and renders are bounded. Deactivating an account revokes its API tokens, and a password change makes
revoking them a choice. It also frees a deletion stuck on a default view and fixes selections across grids, views
whose count fails, the map across the antimeridian, field names that read as operators, and a follower's copy on an
out-of-range `parent_id`. Four migrations, each instant.

### Upgrade notes

- Four database migrations, applied with `scripts/apply_migrations.sh` (step 4 of [Upgrading](docs/UPGRADING.md)),
  each instant: `0023_stuck_deletion_default_view.sql` changes two database functions and no rows;
  `0024_version_saved_views.sql`, `0025_version_created_by.sql` and `0026_mirror_primary_versions.sql` add nullable
  columns, so they rewrite no table.
- **Reverting a dataset to a version, and deleting a version, now take an admin.** A power user's revert or
  delete, from the app, the API or an SDK script (`dataset.revert(...)`, `client.delete_version(...)`), gets HTTP
  403. Nothing else about versions changes: everyone with access to the dataset, guests included, can still list,
  browse and compare its versions, and making one still takes a power user.

### Added

- **Versions record the dataset's public saved views:** each view's name, description, filters, link and owner
  when the version is made. The snapshot page lists them under **Saved view** and shows the samples a view held at
  that version (`GET .../versions/{id}/samples?view=<name>`; in the SDK, `VersionView.list_views()` and
  `load_view(name)`). A public view added, removed or given other filters since a version is a change since it,
  and the diffs report `view_changes`. A revert puts the recorded views back, making a view deleted since again
  with its link when that is still free. Private views are never recorded or touched. A version made before this
  release recorded no views, and says so.
- **Versions record who made them:** the username of whoever creates one, or reverts for a revert's undo point,
  shown in the Versions tab and on the snapshot page. A version made before this release shows as made by unknown.
- **History brought in from another system keeps its dates and authors.** `create_version(created_at=...,
  created_by=...)` dates a version from when it was made there (with a UTC offset, not in the future) and records
  the author it had there. Without `created_by` the author is unknown, not whoever brings the history in. The SDK
  checks the server recorded both, so a server from before this raises instead of dating the version today.
  A stated date or author is a claim, so such a version also records who made the request (`imported_by`), and
  the app shows "by ada, imported by richard".
- **A revert can restore the dataset's settings** (`restore_settings`; a second checkbox in the app): its
  description, media fields, segmentation classes and colours, and the view it opens on, as the version recorded
  them; not its name. Off by default. A version that recorded no settings refuses it before anything changes.
- **A version records which view the dataset opened on.** The default view is recorded with the saved views, by
  name, so a settings restore finds it again after the view was deleted and made again.
- **A mirror's Versions tab says how many versions its primary keeps.** Versions aren't mirrored: they stay on
  the primary, and those a mirror lists are its own ([FOLLOWERS.md](docs/FOLLOWERS.md)).

### Fixed

- **A selection made in one grid no longer shows in a grid of the other grain.** With an Images grid beside an
  Objects grid, a Select All of more than 50,000 objects ticked every tile of the Images grid and showed its count
  there, an image unticked there was counted against the objects, and Tag there tagged the objects. A selection now
  belongs to the grain of the grid it was made in: only grids of that grain show it, and Tag and Export act on it
  there. The other grid says how many are selected in another panel, and a pick in it starts a new selection.
- **A view whose count fails can still be scrolled to its end.** When counting a view failed (on the public demo,
  a guest's 30-second limit on a large dataset), the grid stopped at its first 200 rows and said "Counting…" for
  good, with no way to count again. It now says the count is unavailable, keeps loading rows as you scroll, down
  to the last one, and offers Retry. The total above the filters says "Count unavailable" too.
- **A field whose name starts with `exclude_` or ends with `_min` or `_max` filters itself.** The sidebar read such
  a name as an operator on another field: ticking `blurry` under a field named `exclude_reason` filtered on
  "`reason` is not blurry", which matched every image while the chip said the filter was applied. Sidebar picks
  saved in the browser before this release are read as they were then.
- **Upgrading: step 4 stops every service but the database and nginx.** [Upgrading](docs/UPGRADING.md) stopped the
  backend, the job runner, the backup service and the frontend before the migrations, and left the `worker`
  service running. 2.9.0's vector migration refuses to run while anything else is connected, so the instruction is
  now the one that needs no judgement about each service: stop `backend job-runner worker backup frontend`, in the
  three guides that give the command.
- **A signed-in user can no longer tell which samples, views and jobs exist in a dataset they can't open.** An
  image request (`/api/samples/<id>/media`), deleting a view by its id, and reading, cancelling, resuming or
  discarding a job answered 404 for an id that doesn't exist but 403 for one in a dataset the caller can't open, so
  the ids of that dataset's rows could be probed. Both now answer the same 404. Nothing changes for a user who can
  open the dataset, and a dataset's own id still answers 403.
- **A dataset whose deletion is stuck on its default view is freed by resuming its deletion.** A dataset deleted
  before 2.9.0 while it had a default view stayed "being deleted": the deletion failed when it reached the view, at
  every resume, and the dataset's row refused every change, so 2.9.0 couldn't free it. **Resume deletion** (an
  admin, on the dataset's page or the dataset list) now finishes it, a stopped mirror's too. The deletion may make
  the one change that removing the view makes to the row, clearing its default view, and nothing else; outside the
  deletion the row still refuses it.
- **A selection that can't be kept across a reload says so.** An applied big Select All (the server keeps it for 2
  hours) and an applied selection of over 50,000 samples were dropped at a reload or Back, and the grid showed
  more samples with no word why. Their chip now stays, greyed and marked expired, and filters nothing: select the
  samples again, or remove it. It is never sent to the server or kept in a saved view, and Copy link copies
  nothing while one is shown and says why. A dataset that opens with one doesn't open on its default view, so the
  count is the whole dataset's. Until the page reloads or Back is used, the selection filters as before.
- **The map shows both sides of the antimeridian.** A view across longitude 180 (over Fiji, the Aleutians or the
  Pacific) left out every sample east of it, with no message, and after panning on to a repeated copy of the world
  the map was empty although the data was there. Both sides are shown now, at every zoom: a bubble on the
  antimeridian counts the samples on both sides of it, and a click on it zooms to them. A map region drawn across
  the antimeridian still selects only the samples west of it, and one drawn on a repeated copy of the world selects
  none.
- **Vector index rebuilds after an upgrade go one at a time, smallest first.** After 2.9.0's migration every rebuild
  was queued at once. Background jobs listed dozens of "Building ANN index" jobs, the waiting ones showed
  "QueueContended … retrying later" with their attempts counting up, and a large dataset's build could go before
  small ones. Now:
  - One build is queued at a time, the field with the fewest vectors first.
  - A dataset busy with another job (a map re-fit, a bulk edit) is skipped rather than holding up the rest.
  - A rebuild that fails is tried again a day later instead of being dropped.
  - A job that waits for another says how long it has waited, instead of looking failed.
  - A build no longer reads every vector to learn the field's dimension: that took over an hour on 3.7 million
    vectors under load, before the build began. Mixed dimensions are refused before the build starts.
- **Retry a failed vector index build from the jobs list.** A failed or cancelled "Building ANN index" job shows
  its field and a **Retry** for power users and admins, until a later build of that field is waiting, running or
  done.
- **A follower's copy no longer stops on a `parent_id` past the integer range.** Ingest accepts any `parent_id`,
  and the copy failed with "out of range for type integer" on a number such as `99999999999`, at every retry. Such a
  number names no sample, so it's copied as no parent, like a negative one. A follower stuck on this recovers at its
  next sync after the upgrade, since the batch is retried; there's nothing to do.
- **A version delete that the server refuses says so.** The Versions tab ignored the answer, so a guest's Delete
  ended silently with the version still listed. Making a version and deleting one are now disabled in the app
  for a role that can't do them, with the reason as the tooltip.

### Changed

- **Deactivating an account revokes its API tokens for good** ([AUTHENTICATION.md](docs/AUTHENTICATION.md#api-tokens)).
  Its tokens stopped working while it was inactive and worked again once it was reactivated. Deactivating now
  revokes them all in the same step, follower and worker tokens included, and reactivating the account doesn't
  bring them back. The Edit User dialog says so under **Active Account**, and after saving it says how many tokens
  were revoked and how many of them were follower or worker tokens; `PATCH /api/users/{id}` answers
  `revoked_tokens`. An account deactivated before this release keeps its tokens until it is saved inactive again
  or an admin revokes them (`DELETE /api/users/{id}/tokens`).
- **Revoking the API tokens is a choice when a password changes** ([AUTHENTICATION.md](docs/AUTHENTICATION.md#roles)).
  This changes 2.9.0's behaviour. An admin reset no longer always revokes: it asks, ticked by default (**Also revoke
  their API tokens** in the Edit User dialog). Unticked, the user is signed out and their tokens, follower and
  worker tokens included, still work, and the dialog says so before and after. `POST /api/users/{id}/reset-password`
  takes `"revoke_tokens": false` for that; without the field it revokes, so an older client resets as 2.9.0 did.
  Changing your own password can now revoke your tokens too: **Also revoke my API tokens**, unticked by default,
  also in the change asked for at the first login (`"revoke_tokens": true` in `POST /api/auth/change-password`).
  It then says how many tokens were revoked and how many of them were follower or worker tokens.
  `reset_admin.py --keep-tokens` keeps the admin's tokens; without it they are revoked, as before.
- **Images and videos from S3 are streamed.** A full-size image or a video from a bucket not yet in the server's
  cache was read whole into memory before the first byte went out, so a few large ones at once, or many at once
  on the public demo, could use up the server's memory. It now goes out a megabyte at a time as it arrives, with
  the same headers, and into the cache as before, the rest of it too when the viewer leaves early. Finding out
  whether an S3 PNG or TIFF is 16-bit reads its header, not the whole file. Local files were already streamed.
- **Thumbnails, crops and overlays render a few at a time.** Each needs the whole image in memory, so each backend
  process renders as many at once as the machine has CPUs (`FRIDGE_MEDIA_RENDERS` sets another number; it is per
  process, so the server as a whole renders the number of processes times it) and the others wait their turn: a
  cold grid fills in a little more slowly under load, and none is refused. Cached thumbnails don't wait. No size
  limit is added.
- **Reverting takes an admin; it took a power user.** An exact revert deletes the samples added since, which
  deleting samples already took an admin to do, and a revert can now also rewrite or remove public saved views
  and restore the dataset's settings. In the app the button is disabled for anyone else and says why.
- **Deleting a version takes an admin; it took a power user.** A deleted version can't be brought back, and it is
  the record of what the dataset was.
- **Reverting in the app puts the dataset back to exactly the version:** samples and public saved views added
  since are removed, and deleted ones restored. The confirmation counts them first and says how many samples and
  views it deletes and restores, that deleted samples lose their vectors and hashes, and when one of the deleted
  views is the one the dataset opens on. Without the counts it doesn't ask and nothing is reverted. Unticked, the
  revert is **Restore sample data**, as before. **The API's and the SDK's revert defaults are unchanged**
  (`exact_membership=False`), so a script's revert doesn't start deleting samples.
- The SDK's `add_samples(on_duplicate="update")` docstrings say what it keeps: an existing sample's tags are
  merged, not replaced, and only the vectors and hashes given are replaced.

## 2.9.0 (2026-11-10)

2.9.0 gives each dataset its own partition of the vector table, with its own vector indexes, so a search plans and
locks that dataset's vectors only, and near-duplicates and uniqueness stay in their dataset. Its migration copies
every vector with the app stopped (about a minute per million). It also adds links to a filter, a view or a
sample, with Copy link; a follower's fields of its own on a mirror; and fixes from a review: datasets with a default
view can be deleted, media and thumbnails check access and buckets first, on-demand workers, the launcher, password
resets ending API tokens, versions, and number filters. Two migrations.

### Upgrade notes

- Two database migrations, `0021_embeddings_partitioned.sql` and `0022_local_fields.sql`, applied with
  `scripts/apply_migrations.sh` (step 4 of [Upgrading](docs/UPGRADING.md)).
- **Stop the app before the migrations** ([Upgrading](docs/UPGRADING.md#upgrading-across-290)). `0021` copies every
  vector into a table with one partition per dataset, so it refuses to run while anything else is connected to the
  database. It takes about a minute per million vectors (9.4 minutes for 9.7 million, measured), and needs free
  disk about the size of the vectors and their plain indexes, plus `max_wal_size` and a quarter again; it checks
  first and prints its progress. If it fails or is interrupted (a dropped ssh session: run it in tmux), nothing has
  changed and it can run again. If the database server itself crashes during the copy, the partial copy's files stay
  on disk until that database is dropped ([Upgrading](docs/UPGRADING.md#upgrading-across-290) says how).
- The vector (HNSW) indexes aren't copied. When the app starts it builds them again, one per dataset and field,
  smallest dataset first, and a dataset's similarity searches are exact until its index is built: on 3.7 million
  1,024-dimension vectors, 8 s warm and up to 90 s cold, for 2 to 6 hours until both of its fields' indexes are
  built. A guest's search there can hit its 30 s limit meanwhile. Every dataset and field a shared index served gets
  its own, a follower's mirrors and small datasets included.
- `apply_migrations.sh` now also sets the database's `plan_cache_mode` on every run (`database_settings.sql`): a
  restored backup doesn't carry database settings.
- `0022` adds two columns to samples with constant defaults, so it rewrites no table. It first stops, naming them,
  if an array field is already called `local_metadata` or `local_tags`, or a field's name already starts with
  `@local.`.
- **A metadata key starting with `@local.` is refused on every dataset now** (422 when samples are added or set).
  The prefix names a mirror's own fields. Other keys that start with `@`, such as `@timestamp`, are unaffected.

### Added

- **Links that open a dataset on a filter, a saved view or a sample.** `/datasets/<id>?q=split = train` opens the
  dataset on that filter, written in the query language (docs/FILTER_QUERY.md), one chip per `AND` part.
  `?view=<slug>` opens a saved view, `?sample=<id>` opens a sample, and `?sort=<field>&dir=desc` sets the grid's
  sort. Filters the language can't write (map regions, lassos, picked samples, searches, concepts) go in `?f=`,
  encoded with a version number: a link made by a version that reads it differently says so and opens nothing.
  The link's filters replace the ones the browser kept for the dataset, which are one Back away, and the dataset's
  default view isn't put on top. The address loses the link once it has opened, so a reload keeps later changes.
  A view the reader can't open, a filter with a mistake or a sample of another dataset is reported, and the
  dataset opens as it would without the link.
- **Copy link.** A **Copy link** button beside **Saved Views** copies a link to the applied filters and the
  grid's sort, each saved view has one for the view, and the sample view's adds the sample. The filters go in as
  query text when every chip can be written so and reads back the same, else encoded. The unapplied draft isn't in
  the link, and the message says so. A big Select All (the server keeps it for 2 hours) and a link over 6,000
  characters (about a thousand picked samples) copy nothing and say to save a view and copy its link instead. A
  link opens only for people who can open the dataset, or the view. Where the browser doesn't let the page copy,
  the link is shown to copy by hand.
- **Signing in goes back to the page asked for.** Opening a link while signed out, or a session expiring, goes to
  the login page and then back to that page, filters included. Only a page of this server is followed; anything
  else goes to the dataset list.
- **A follower's fields of its own on a mirror** ([FOLLOWERS.md](docs/FOLLOWERS.md#fields-of-its-own)). A follower
  can add labels, predictions, notes and tags to a mirror beside the primary's, named `@local.<name>`
  (`@local.weeds`, and `@local.tags` for its own tags), and can never change or remove the primary's. They filter,
  sort, colour a map, show on the grid and in a sample's view, and export like any field. The sidebar lists them
  under **On this server**, and the tag dialog offers **This server's tags**. The primary never sees them, and a
  re-read or resumed copy keeps them; after a primary restore, the question before resuming says how many of the
  samples it would delete have them. They're written through bulk-set, bulk-tag and the sample edit, or the SDK
  (`client.bulk_set_metadata(dataset_id, sample_ids=[...], metadata={'@local.weeds': 3})`), and read with
  `sample['@local.weeds']`.

### Changed

- **Each dataset's vectors are their own partition** of the embeddings table, with their own vector indexes
  (`hnsw_emb_d<dataset>_<field>`). A search plans and locks one dataset's vectors and indexes only: with shared
  indexes, every statement paid for every dataset's (up to 330 ms of planning at 3,000 indexes, and concurrent
  searches failing with "out of shared memory"). `build_ann_index` builds the index of the dataset it's called on.
- **An embedding field's dimension is fixed per dataset**, not across every dataset on the server.
- **Near-duplicates and uniqueness compare a dataset's samples with each other only.** Their neighbours came from
  every dataset with the same field name before.
- Deleting a dataset drops its vectors' partition once its rows are gone.

### Fixed

- **A dataset that has a default view can be deleted.** The deletion job failed when it reached the view, at
  every resume, and the dataset stayed "being deleted". The default view is now cleared when the deletion starts.
  A dataset already stuck that way isn't freed by this release (its row refuses every change while it is being
  deleted); that needs a later one.
- **Image requests no longer tell a signed-out caller which samples exist.** `/api/samples/<id>/media` answered
  "not found" for a missing sample, "sign in" for an existing one, and another "not found" for an existing
  sample whose asked-for field was empty, so sample ids and the presence of a field could be probed without an
  account. No image or value was returned. It now asks who is calling first, and checks access to the dataset
  before saying anything about the field.
- **Deleting a dataset no longer fails while a backup runs.** The deletion's last step removes the dataset's field
  indexes, which waits for every transaction reading the samples table. A backup holds that table for the whole
  dump, so the wait ran out, and each time counted as a failure: after the fifth the deletion failed with every
  sample already gone, and the dataset stayed "deleting" until an administrator resumed it. The step now waits for
  a running backup first, and waits out other long reads (a map re-fit's export) without failing.
- **On-demand compute workers: a power user's own worker no longer holds back a machine.** The job runner started a
  machine only when no compute worker was free, and counted every idle worker as free. A power user's worker takes
  only jobs on datasets its owner can access, so a re-fit of another dataset waited with no machine until it was
  cancelled 12 hours later. A worker now counts only for the jobs it can take.
- **On-demand compute workers: machines that can't work no longer start one after another.** When every machine
  failed the same way (an image that doesn't start, a server it can't reach), each one powered off or was ended
  and the next minute started another, until the job's 12 hours or the month's machine-hours ran out, while System
  status showed no error. After two machines in a row never connect, no more start until an admin saves the
  settings again, and the error says why. No machine starts either while the admin who saved the settings is
  deactivated or no longer an admin: the machines' workers use that admin's token.
- **On-demand compute workers: changing the region no longer loses track of a running machine.** The job runner
  looked at every machine in the region saved last. AWS doesn't know a machine's id in another region, so a machine
  started before the change looked gone: its record ended while it ran on, outside the time limits and the month's
  machine-hours. Each machine is now looked at and ended in the region it started in, and the settings page refuses
  to change the region or the AWS keys while a machine runs.
- **`npx freedomridge` sizes PostgreSQL for a laptop.** `docker-compose.try.yml` loaded the database settings tuned
  for a 32 GB server, among them 8 GB of shared buffers: more memory than a small Docker Desktop has to give, where
  the database may not start at all. It now starts with 512 MB of shared buffers, 16 MB of work memory
  and 256 MB of maintenance memory; `POSTGRES_SHARED_BUFFERS`, `POSTGRES_EFFECTIVE_CACHE_SIZE`, `POSTGRES_WORK_MEM`
  and `POSTGRES_MAINTENANCE_WORK_MEM` in the folder's `.env` give it more. Docker needs at least 4 GB of memory for
  it ([launcher/README.md](launcher/README.md)).
- **`npx freedomridge --dir` starts a separate installation.** Every folder ran as the same Docker Compose project,
  so starting a second folder replaced the first one's containers with its own, on the first one's database, and
  `docker compose ... down -v` from either folder deleted that one database. A folder other than `~/freedomridge`
  now gets its own project, named in its `.env`, with its own containers and database. `~/freedomridge`, and a
  folder an earlier launcher already started, keep the project and database they have. The launcher refuses to
  start a folder whose project's containers belong to another folder, and says which.
- **Upgrading stops the app before the migrations.** [Upgrading](docs/UPGRADING.md) applied the migrations while the
  old version still ran, and recreated its containers only afterwards. In between, the old API went on serving
  requests and the old job runner went on running jobs against the changed schema: the API checks the schema only
  in `/api/health`, the job runner only when it starts. Step 4 now stops the backend, the job runner, the scheduled
  backup and the frontend first, as [Docker deployment](docs/DOCKER_DEPLOYMENT.md) and [Deploy to AWS](docs/DEPLOY_TO_AWS.md) now do too.
  `npx freedomridge` already stopped the app before migrating.
- **An admin's password reset ends the user's API tokens** ([AUTHENTICATION.md](docs/AUTHENTICATION.md#api-tokens)).
  A reset signed the user out but kept their tokens, so a token copied by whoever had the account worked again as
  soon as the user chose a new password. `reset_admin.py` with a password left an admin's old tokens working at
  once. Both now revoke the account's tokens with its sessions, and an admin can revoke all of another user's
  tokens with `DELETE /api/users/{id}/tokens`. That includes the follower and worker tokens the account issued:
  followers that connect with one stop syncing until they are given a new token (Settings → Followers), and
  on-demand machines started under it end. The Edit User dialog says so under **Reset Password**, and after a
  reset it says how many tokens were revoked and how many of them were follower or worker tokens. Deactivating an
  account and changing your own password work as before.
- **A version's answers no longer change with the live dataset.** Filtering or aggregating a version on a label
  path such as `animals.label` read which fields are lists from the dataset as it is now. Once `animals` was
  cleared in the dataset, the same query on the unchanged version matched nothing; for a box field such as
  `vehicles` it happened after the next statistics refresh. A version is now read with the fields it stored.
- **A compute worker stops working on a dataset its owner can no longer access.** When an admin removed a power
  user's access to a private dataset while that user's worker was fitting one of its maps, the worker could still
  download the job's data, upload a result and keep renewing its lease until the job ended. Those calls now check
  the access again, as claiming a job does. The worker drops that job and goes on with others, and the job goes
  back to the queue. Nothing else changes.
- **A filter like `score = "1"` on an indexed number field matches the same samples everywhere.** On a number field
  with an index, the grid compares a number written as text with the stored numbers, so it finds `1.0`. Duplicate
  groups, sparse sampling, bulk tag, delete and set by filter, a follower's tag edits and version queries compared
  the text `"1"` and missed it. They now match what the grid matches. A field without an index still compares
  such a value as text.
- **Thumbnails and overlays stop when a dataset loses a storage bucket.** After an admin restricted a storage
  configuration to other datasets, the original images of a dataset that lost it were refused, but thumbnails,
  crops and heatmap overlays already made from them were still served from the cache to anyone with access to
  that dataset. The bucket is now checked before the cache is read. Nothing else changes.

### Removed

- **`backend/init_db.py`.** A leftover script from before migrations: run against an installation it dropped the
  dataset, sample, vector and field tables (and, by CASCADE, everything that refers to them) and then failed
  partway through the schema, so the data was gone and the
  database unusable. Nothing in Freedom Ridge called it: a new database is created from `backend/db/schema.sql`
  when its container first starts, and an existing one is upgraded with `scripts/apply_migrations.sh`.

## 2.8.0 (2026-11-10)

2.8.0 lets a follower resume into its copy after its primary is restored from a backup, instead of copying every
dataset again. It also fixes what a review found: similarity searches that came back short under a narrow filter,
the sidebar scanning a large dataset for an overlay type on every load, a big Select All's chip, a lasso after a
reload, unanswered launches of on-demand workers, array fields named after a samples column, object parents when
copying between instances, and SDK filters that ignored `and`, `or` and arguments that aren't conditions. One
migration.

### Upgrade notes

- One database migration, `0020_mirror_restores.sql`, applied with `scripts/apply_migrations.sh` (step 4 of
  [Upgrading](docs/UPGRADING.md)).
- A follower asks before resuming only when the restored primary runs this release too (it answers `match-keys`).
  A primary on an older release gets a new copy on its followers, as before.
- A large dataset whose statistics last ran before an upgrade added an overlay type (class probabilities, 2.4.0)
  gets a full statistics refresh in the background the first time its sidebar opens: about 20 minutes for 3.7
  million samples. Meanwhile the sidebar shows no fields of that type.

### Added

- **After a primary is restored from a backup, a follower asks before resuming into its copy**
  ([FOLLOWERS.md](docs/FOLLOWERS.md#when-it-stops)). Until now each copy stopped and a new dataset was copied, so
  what the follower had added (patch vectors computed on its own GPU, indexes, concepts, views, access grants) had to
  be made again. Now the copy of each dataset the primary still shares is held, and the primary's other datasets keep
  syncing. The follower matches the primary's samples to the copy's by file path, and by image hash where both have
  one, without changing anything. The copy's row on Settings → Primaries then shows the counts and asks: **Resume
  into this copy** keeps what this follower added on the matched samples, deletes the ones the primary no longer
  has (after a second confirmation), and copies the rest fresh. **Make a new copy** does what happened before.

### Fixed

- **A big Select All's chip no longer offers Exclude.** Above 50,000 samples a Select All is applied as one
  chip. Clicking it relabelled it "Exclude: …" while the grid, the count and the export stayed on the selected
  samples. The chip has no toggle now; chips of picked samples and of searches still switch between include and
  exclude.
- **On-demand compute workers: a launch AWS never answered keeps its machine.** When the request to start a
  machine timed out, the launch was recorded as refused, so a machine AWS had in fact started ran on with no record
  and no one to end it. The launch now stays open: the next minute finds the machine by its tag, or ends the launch
  after 15 minutes if there is none.
- **An array field can't take the name of a column samples already has.** `lon`, `lat`, `created_by_user_id` and
  `modified_by_user_id` were missing from the reserved names. Creating an array field by one of them (or following
  a primary that has one) changed no column and registered the name as an array field anyway. It is refused now.
- **A similarity search no longer comes back short when more samples match.** A search of up to 1,000 results
  walks the vector index within a budget of 200,000 vectors. Under a narrow filter it could reach the budget with
  matches left and answer with fewer results than asked, which looked the same as "nothing else matches". A short
  answer is now checked: the matches are counted, and when more match than came back they are ranked exactly,
  without the vector index. The check gets 5 seconds: under a narrow filter on a field with no index it would read
  the whole dataset (over a minute on 3.7 million samples). Past that the search answers with what the index found
  and its chip says "more may match". Patch searches still have the budget.
- **A lasso on a large embeddings map comes back whole after a reload or Back.** On a map shown as a sample of
  its points, a lasso selects every point inside it, on screen or not. After a reload, or Back and Forward, only
  the points that had been on screen were still selected, so Apply, Tag and Export acted on a part of the
  selection with nothing saying so. The lasso's outline is now kept with them.
- **SDK: `Dataset.filter()` refuses an argument that isn't a condition.** It skipped one without a word, so
  `ds.filter(s.reviewed)` or a dict filter selected the whole dataset. It raises `TypeError` now.
- **SDK: `and`, `or`, `not` and chained comparisons on filter conditions raise.** `ds.match((s.a > 1) and (s.b < 2))`
  kept only the second condition, and `0 < s.a < 1` only `s.a < 1`, because Python asks a condition for its truth
  value and every object is true. A bulk tag or delete then hit more samples than the filter said. A condition now
  raises `TypeError` there, and the message names `&`, `|` and `~`. Scripts that relied on the old behaviour were
  filtering on one clause.
- **Copying a dataset to another instance gives objects their image's new id**
  ([BACKUP_AND_MIGRATION.md](docs/BACKUP_AND_MIGRATION.md#option-2-dataset-sync-via-sdk-selective-works-across-different-instances)).
  `python -m fridge.sync_between_instances` copied an object sample's `metadata.parent_id` unchanged, so on the target
  it named whichever sample had the source image's id, or none, and parent and object filters selected the wrong
  samples. Each object now gets its parent's id on the target, also when the parent is copied after it or the object
  was copied by an earlier run. An object whose image isn't in the dataset gets no parent, and the run says how many
  there were. Datasets copied with an earlier release can be put right by running the copy again.
- **The sidebar no longer scans a large dataset for an overlay type on every load.** A dataset last measured
  before an upgrade added an overlay type (class probabilities, 2.4.0) had no cache for it, and the sidebar's scan
  gave up after 10 s every time ("Failed to discover `__probability_fields__` … statement timeout"). A scan that
  runs out of time now queues one full statistics refresh, which measures the dataset in the background and publishes
  every overlay cache. Until it finishes, the sidebar shows no fields of that type and doesn't scan for them.

## 2.7.0 (2026-11-10)

2.7.0 completes followers. A primary can run patch searches on the patch vectors a follower computed itself, a new
copy of a dataset resumes into its stopped mirror and keeps what the follower added there, stopping tells the
primary, and edits sent up say who made them. It also fixes what a review of followers found: restored followers,
bound tokens, media from a primary, large change logs, `TRUNCATE`, mirrors of many-field samples and long copies
holding up other mirrors. Five migrations.

### Upgrade notes

- Apply the migrations with the app stopped. `0019_follower_truncate_guard.sql` adds triggers to the sample and vector
  tables under a 2 s lock timeout, so on a busy server it fails quickly and has to be run again.
- Primaries and followers can be upgraded in either order ([Upgrading](docs/UPGRADING.md)): a 2.7.0 follower works
  with a 2.6.x primary, and a 2.6.x follower with a 2.7.0 primary. After a primary is upgraded, a follower restored
  from an older backup copies its datasets again (409), and a follower taken back to a release before 2.6.1 is refused
  until **Reset instance** on the primary (both under Fixed).
- Four database migrations, `0015_follower_fields.sql`, `0016_follower_searches.sql`, `0017_mirror_resume.sql` and
  `0018_follower_leave.sql`, applied with `scripts/apply_migrations.sh` (step 4 of [Upgrading](docs/UPGRADING.md)).
- One more database migration, `0019_follower_truncate_guard.sql`. From it, a `TRUNCATE` in SQL of the sample,
  vector, hash, map coordinate, field or view tables is refused while any dataset is followed or is a mirror.
  Nothing in Freedom Ridge truncates them; a script of your own that does should delete the rows instead.

### Added

- **Followers report the patch scales they hold themselves** ([FOLLOWERS.md](docs/FOLLOWERS.md#patch-scales-of-its-own)).
  A follower with patch vectors the primary doesn't have (computed on its own GPU, say) tells the primary which
  scales, at most every 10 minutes, and Settings → Followers shows them. The follower API is now `protocol: 2`. This
  is the first step to patch searches on the primary that run on a follower's patch vectors.
- **Patch searches on a follower's patch scales** ([FOLLOWERS.md](docs/FOLLOWERS.md#patch-scales-of-its-own)). On the
  primary, the sample viewer offers the scales a follower holds, and a patch search on one runs on the follower,
  which polls for them over its own connection: a small hosted primary can offer 8×8 patch search without holding
  the vectors. The results are the primary's own samples, as a local search shows them.
- **A follower's new copy of a dataset resumes into its stopped mirror** ([FOLLOWERS.md](docs/FOLLOWERS.md#when-it-stops)),
  when the same primary database shares it again (re-shared, the primary added again, or after a 409), keeping
  what the follower added there: patch vectors computed on its own GPU no longer have to be computed again.
  Samples gone from the primary go. A stopped copy can be kept as a separate copy instead.
- **Stopping tells the primary** ([FOLLOWERS.md](docs/FOLLOWERS.md#when-it-stops)). Stop following on a follower
  tells its primary, which stops keeping its change log for it: before, a follower that stopped held back the
  primary's log pruning until its admin removed it. Adding the primary again brings back what it followed, with the
  same options, resumed into its mirrors. Settings → Followers shows a follower that stopped, and what comes back.
- **Edits sent up say who made them** ([FOLLOWERS.md](docs/FOLLOWERS.md#edits-sent-to-the-primary)): a tag or view
  from a follower shows its maker there ("alice on lab"), display only.

### Fixed

- **Followers: a shared view's parent ids are translated** ([FOLLOWERS.md](docs/FOLLOWERS.md#what-a-mirror-holds)).
  Copying a shared view, either way, translated only `id`, so a filter on an object's parent (`parent_id`,
  `metadata.parent_id`) kept the other instance's ids and selected nothing, or another image's objects. A view
  with a range on sample ids (`id > 15`) now stays on the instance that made it, as a view with a concept does:
  each instance numbers its samples in its own order.
- **Followers: two adds of one primary at the same time make one link.** Adding the same primary at two addresses
  at once (a LAN address and a DNS name, say) could make two links, which shared one subscription there:
  one's acknowledgements pruned changes the other hadn't read. The second add now waits and is refused (409).
- **A follower restored from an older backup copies again instead of missing changes.** The primary prunes its
  change log up to what each follower has acknowledged, and a restored follower read the feed from its older
  cursor without being told those rows were gone. The feed now refuses a cursor behind the acknowledged one (409):
  the follower stops that copy and takes a new one, which resumes into the same mirror.
- **A follower token bound to an installation is refused when a call names no installation.** Before, such a
  call passed, so a second install could share the subscription. A follower before 2.6.1 never binds its token and
  isn't affected; one taken back to such a release is refused until **Reset instance** on the primary.
- **An image a follower fetches from its primary can't run as a page.** The follower passed on whatever content
  type the primary answered with, from its own address and without the sandbox and download rules its other media
  gets, so a primary could have served a page with script that ran as the person viewing it. Those answers, and
  the cached copies, now follow the same rules: only an image or a video is shown, and anything else downloads.
- **Deleting a followed dataset no longer stalls on its change log.** The log a follower hadn't caught up on was
  removed in one statement at the end of the deletion, which could run out of time on every try once the log was
  large. The deletion now removes it in batches, like the dataset's other rows.
- **`TRUNCATE` can't bypass followers.** Run in SQL on the sample, vector, hash, map coordinate, field or view
  tables, it skipped the change log followers read and the protection that keeps a mirror read-only. It is now
  refused while any dataset is followed or is a mirror, with a message that says what to do instead.
- **A mirror no longer stops when a sample gains more than 64 vector fields at once.** 4×4 and 8×8 patch tiles on
  one image are 80 fields: the follower asked the primary for all of them in one request, which the primary
  refused, on every retry. It now asks for them 64 fields at a time.
- **Map coordinates of a vector added to an already mirrored sample arrive with it.** When the same sync also
  re-read that sample's block, the coordinates were written before the vector was there and then dropped, so the
  sample was missing from the mirror's map until that part of the primary's map changed again.
- **Samples that swap filepaths on the primary keep their vectors on the mirror.** The mirror deleted the sample
  that held the path and made a new one without its vectors, and without anything the follower had added to it.
  It now keeps both samples and only changes their paths.
- **A long copy no longer holds up a primary's other mirrors.** A follower synced one mirror at a time, lowest
  first, until it had caught up, so a first copy of a large dataset (hours) kept every other dataset of that
  primary from syncing. The mirrors now take turns, a step each.
- **Changing a follower's options on Settings → Followers no longer undoes the change made just before it.** Each
  change sends all three options; one made before the page had reloaded the list sent the previous option's old
  value. The options now wait while a change is saved.

## 2.6.1 (2026-11-09)

2.6.1 fixes followers, from a review of the feature: a restored primary is detected and its followers copy again,
one failing mirror no longer holds up the others and backs off, a follower can change only tags on the primary, a
token is bound to one follower installation, and re-read blocks and big embedding jobs no longer make the follower
re-download vectors. Primaries and followers can be upgraded in either order. Two migrations.

### Upgrade notes

- Two database migrations, `0013_follower_restarts.sql` and `0014_follower_instance.sql`, applied with
  `scripts/apply_migrations.sh` (step 4 of [Upgrading](docs/UPGRADING.md)). Existing follower subscriptions keep
  their place.
- A primary's identity now names its database too. Primaries and followers can be upgraded in either order, and
  nothing is copied again: a follower before this release keeps following an upgraded primary (it detects
  restores once it's upgraded too).

### Fixed

- **Followers: restores are detected, and their subscriptions start again.**
  - A restore that drops and creates the database (as the AWS guide does) kept the cluster's identity, so
    followers carried on from cursors into a database that no longer matched. Sample ids reused by the restore
    could then put a follower's own data on other images. The identity is now the cluster's and the database's,
    so they get a 410 and copy again.
  - After a restore into a new cluster, a dataset's subscription waited forever on a start from the old
    database. It now starts again on the primary's own, as does one whose start was never set.
- **Followers: one mirror that fails no longer holds up the other mirrors of its primary.** Its error shows on the
  Primaries page, and it's tried again after a minute, waiting twice as long after each failure in a row, up to an
  hour. A vector field clash with a same-named field indexed at another
  size here says which field.
- **Followers: the `tags` option covers tags only.** A follower could change any array field of the primary's.
- **Followers: a shared view that uses a concept stays on the instance that made it.** Sent to the primary, it
  pointed at another concept there, or none, and the next sync then deleted it on the mirror.
- **Followers: a primary field that takes the name of one of the mirror's own replaces all of it at once,** its map
  too, for vector and hash fields. Before, the mirror's own values stayed on the samples the feed hadn't named yet,
  one field mixing two models, and those were then read-only.
- **Followers: a mirror's own vector fields can be deleted** (patch vectors imported there, say). Every delete on a
  mirror was refused.
- **Followers: one subscription, one follower instance.**
  - An instance refuses a second link to a primary it follows under another address.
  - The primary binds a follower's token to the first instance that uses it (by an installation id that a dump
    carries, so a restored or moved follower is still the same instance), and refuses it from another. **Reset
    instance** on the Followers page hands the token to a follower reinstalled from scratch.
  - Two instances on one subscription shared its acknowledgements, so the faster one's pruned changes the other
    hadn't read.
- **Followers: tagging samples on the primary no longer re-downloads their vectors.** A changed block (a bulk tag,
  say) made the follower fetch every vector of every field of its samples again: tens of GB for a large dataset.
  Now a re-read block brings only the vectors of samples new to the mirror; the feed's vector changes carry the
  rest. Writing a vector also no longer uses up an `embeddings.id` value for a row that already exists.
- **Followers: feed pages are bounded by their vector changes.** A large embedding job on the primary made pages
  of up to about a million changes, which the follower rewrote in its checkpoint on every step. A follower now
  asks for pages of at most 20,000 (`vector_limit`, in whole transactions); an older primary ignores it.
- **The embeddings panel no longer warns of a crash that didn't happen.** Searching (Find similar, say) before
  the scatter had finished loading remounted the panel, which took its own load marker for a crash: it dropped to
  a small sample and said the previous load may have run out of memory. Only a marker from another page load
  counts now, since a real crash always means a new page load.
- **Followers: only the primary's own refusal stops the mirrors.** It now says, with a code, when the follower was
  removed or its token deleted. Before, any 401 or 403, from a proxy say, stopped every mirror, and a new copy of
  each started once the primary answered again.

## 2.6.0 (2026-11-09)

2.6.0 lets a primary serve a followed dataset's images to its follower, an option off by default, and shows 16-bit
and float greyscale images (multispectral bands, thermal frames) instead of a white picture. The AWS guide shows how
to move an x86_64 server to Arm. One migration.

### Upgrade notes

- One database migration, `0012_follower_images.sql`, applied with `scripts/apply_migrations.sh` (step 4 of
  [Upgrading](docs/UPGRADING.md)): the followers' images option, off.
- Only for datasets with 16-bit or float greyscale images (see Fixed). Their white thumbnails stay in the server's
  caches until removed: delete the dataset's folder, `<dataset id>/`, under `FRIDGE_CROP_CACHE_PATH` and, if it
  has overlays, under `FRIDGE_COMPOSITE_CACHE_PATH`. A browser that already showed one may keep it until a hard
  refresh. Embeddings, hashes and image metrics computed for those images described a white image: compute them
  again (`compute_embeddings`, `compute_hashes(overwrite=True)`, `compute_metrics(skip_existing=False)`).

### Added

- **A primary can serve a followed dataset's images to its follower** ([FOLLOWERS.md](docs/FOLLOWERS.md)). With
  the dataset's new **Serve images** option on (Settings → Followers, off by default), a follower that can't read
  an image itself, on the primary's disk or in a bucket it has no credentials for, gets the image, thumbnail,
  crop or overlay from the primary and caches it. The primary serves only that dataset's samples, through a
  follower-only endpoint (`GET /api/follower/datasets/{id}/samples/{sample}/media`) with the usual media checks.
  The Primaries page shows the option on each mirror.
- **Moving an x86_64 server to Arm** ([DEPLOY_TO_AWS.md](docs/DEPLOY_TO_AWS.md#moving-an-x86_64-instance-to-arm)),
  without a dump and restore: PostgreSQL's data directory moves as it is, checked with `amcheck` on the demo's
  database. Copy `/data` to new disks with rsync while the server runs, then again after stopping it. Not onto
  a disk restored from an EBS snapshot, which loads each block lazily and stalls queries. Arm is now stated as
  supported and recommended in the deployment guides.

### Fixed

- **16-bit and float greyscale images** (a multispectral band or a thermal frame, saved as a 16-bit PNG or TIFF or
  a float TIFF) showed as pure white in grid thumbnails, crops and overlays, and search by image, image metrics,
  hashes, embeddings and 3D-object crops saw a white image too: converting to 8-bit RGB clipped every value above
  255.
  - Each such image is now stretched: its 0.5th to 99.5th percentile spans 0..255, so a 10-, 12- or 14-bit
    sensor's images are neither dark nor white, and a few hot pixels don't set the range. Each image gets its own
    contrast.
  - The full view of such a sample image is converted the same way, since a browser shows a 16-bit PNG by its top
    8 bits and most can't show a TIFF. Masks and heatmaps keep their raw values.
  - 8-bit images are converted exactly as before.

## 2.5.0 (2026-11-09)

2.5.0 runs on Arm: the release images are built for `linux/arm64` as well, the AWS module defaults to a Graviton
instance, and on-demand workers start Graviton machines. `npx freedomridge` runs a release on one machine with
Docker, and upgrades it. Models' weights are downloaded once, and follows don't chain. One migration.

### Upgrade notes

- One database migration, `0011_compute_launcher_arm.sql`, applied with `scripts/apply_migrations.sh` (step 4 of
  [Upgrading](docs/UPGRADING.md)). It changes the on-demand workers' default instance type, and the saved one if
  they were never turned on or used.
- On-demand workers need one more AWS permission, `ec2:DescribeInstanceTypes`, to pick the machine image for the
  instance type's architecture ([ON_DEMAND_WORKERS.md](docs/ON_DEMAND_WORKERS.md)). The Terraform module adds it.

### Added

- **Arm images.** The release images on ghcr.io are built for `linux/arm64` as well as `linux/amd64`, under
  the same tags, so Freedom Ridge runs natively on Arm servers (AWS Graviton) and Apple-silicon Macs. The
  release workflow builds each on a runner of that architecture and starts the try-it stack on both.
- **The AWS module defaults to a Graviton instance**, `t4g.large`: the same 8 GiB as `t3.large` for about 19%
  less. The Ubuntu image, and the CloudWatch agent the instance installs, follow the instance type's
  architecture, so an x86_64 `instance_type` works as before. An existing deployment is unchanged: the module
  never replaces or resizes a running instance. Moving one to Arm means a new instance.

- **`npx freedomridge`** ([launcher/README.md](launcher/README.md)): runs this release on one machine with Docker
  and Node.js. It puts the release's try-it Compose file in `~/freedomridge`, pulls the images, brings the
  folder's database up to the release with the release's own migrations, starts it and opens the app. Run with
  a newer version, it upgrades; it refuses a folder a newer release runs. `stop`, `status` and `logs`, and
  `--port`/`--api-port`, kept in the folder's `.env`. `docker-compose.try.yml` takes `FRIDGE_PORT` and
  `FRIDGE_API_PORT` for the same. The launcher is published to npm by the release tag, after approval, like the SDK.

### Changed

- **On-demand workers start Arm (Graviton) machines by default**, `r7g.2xlarge`: the same 8 vCPUs and 64 GiB as
  `r7i.2xlarge`, for less. Any instance type works, Arm or x86_64: the machine's Amazon Linux image follows its
  architecture, as AWS describes it.

### Fixed

- **Follows don't chain.** A mirror can no longer be shared with a follower of its own (`409`), and the Followers
  page no longer lists mirrors: an instance that wants the dataset follows its primary.
- **A model's weights are downloaded once.** When a model revision has only `pytorch_model.bin`, as the pinned
  patch model and the server's CLIP checkpoint do, transformers loaded it and then downloaded a second,
  safetensors copy in the background that it never loads: 1.2 GB in the model cache instead of 605 MB for CLIP
  ViT-B/32. The SDK and the server now turn that download off (transformers' `DISABLE_SAFETENSORS_CONVERSION`,
  unless it's set already). A cache that already holds the extra copy keeps it; deleting it is safe.

## 2.4.0 (2026-11-09)

2.4.0 adds follower instances: a second Freedom Ridge keeps read-only mirrors of the datasets a primary shares
with it, kept up to date from the primary's change log, and can send tags and views back. It also adds on-demand
compute workers, AWS spot machines started for a waiting map re-fit, and class-probability overlays. A deployment
that uses none of it needs only the four migrations, none of which rewrites a table.

### Upgrade notes

- Four database migrations, applied with `scripts/apply_migrations.sh` (step 4 of [Upgrading](docs/UPGRADING.md)).
  None rewrites a table; each waits at most 2 seconds for its locks, so if one stops with a lock timeout, run it
  again.
  - `0007_follower_change_log.sql`: the `datasets.followed` column, and the change log's tables and triggers.
  - `0008_followers.sql`: the followers' tables, and `api_tokens` accepting the `follower` scope.
  - `0009_mirrors.sql`: the follower side's tables, the checks that keep a mirror read-only, and the map
    coordinates' change log.
  - `0010_compute_launcher.sql`: the on-demand workers' settings (off) and the machines they start.
- Nothing else changes for a deployment that uses none of this. On-demand workers also need
  `JOB_RUNNER_PLACEMENTS=server` and AWS permissions ([ON_DEMAND_WORKERS.md](docs/ON_DEMAND_WORKERS.md)).

### Added

- **A change log for follower instances.** Every change to a followed dataset is logged with the transaction
  that made it, by triggers, whatever path made it:
  - samples inserted, changed or deleted, by block of 4096 ids, from the statistics trigger already on samples;
  - vectors and hashes, per sample and field;
  - map coordinates, by field and block, and a map's full re-rank;
  - its field registry, settings and saved views.

  A dataset nobody follows logs nothing, and a deleted dataset's log rows go with it.
- **Followers, on the primary** ([FOLLOWERS.md](docs/FOLLOWERS.md)).
  - Under Settings → Followers, an admin adds a follower instance (`POST /api/followers`), which gets its own
    account and a token that only the follower endpoints accept. The page shows each follower's last check-in,
    highlighted after a week of silence, and the changes held for it.
  - The admin chooses the datasets it follows, each with a `tags` and a `views` option (primary only, or both
    ways).
  - The follower copies a dataset, then reads what changed in commit order (`/api/follower/...`), and
    acknowledges what it applied, so the log is pruned.
  - Removing a follower deletes everything kept for it.
- **Followers, on the follower.**
  - Under Settings → Primaries, an admin follows a primary with its address and follower token.
  - The job runner syncs every minute: each dataset shared with this follower is copied into a read-only
    **mirror**, then kept up to date from the primary's feed.
  - Everything the primary sent is read-only here, enforced by the database. Vector fields only this instance
    has and their maps, statistics and local views stay its own.
  - The primary's maps are copied, logged by field and block, so a map view selects the same samples on both;
    the mirror re-ranks a map when the primary did.
  - With tags both ways, tagging a mirror is made on the primary as the follower's account. With views both
    ways, views shared with everyone on a mirror are made on the primary, marked with the follower's name.
  - Sample ids are translated, in object samples' `parent_id` and in views' filters.
  - Views that use a concept stay on the primary.
  - A mirror stops when the primary stops sharing it, removes the follower or is restored into a new database;
    it then stays as a read-only copy to keep or delete.
- **`python -m fridge.worker --exit-when-idle SECONDS`:** a compute worker exits once it has had no job for that
  long, an unreachable server included, so a machine started for some jobs can power off afterwards. The SDK
  docs show running a worker from the server's `backend` image with Docker.
- **On-demand compute workers** ([ON_DEMAND_WORKERS.md](docs/ON_DEMAND_WORKERS.md)), off until an admin turns
  them on under Settings → Compute Workers.
  - When a compute job (a map re-fit) has waited with no worker free, the job runner starts an AWS spot machine,
    or on-demand when AWS has no spot capacity. The machine runs the worker from this version's backend image
    and powers off, and so terminates, once the worker is idle.
  - Limits are times: machines at once, hours per machine, machine-hours a month. A job held back by one says
    which.
  - Each machine has its own worker token, revoked when it ends. Machines that AWS ended, that are over their
    time, or whose worker never came or went quiet are ended once a minute.
  - **Check with AWS** dry-runs a launch with the settings. The Terraform module attaches the AWS permissions
    with `on_demand_workers = true`.
- **Class-probability overlays** (docs/SDK.md, "Class probabilities"). A field holding a segmentation model's
  class probabilities per pixel (`fridge.ClassProbabilities`, one 8-bit grayscale PNG with the classes side by
  side) is drawn as one class per pixel with a rule: argmax, or thresholds in order of precedence with a
  fallback, including thresholds on a group of classes' summed probability.
  - The sample view changes the rule live, or shows one class's probability as a heatmap. **Save as default**
    stores the rule for everyone (anyone who may edit the dataset; `PUT /api/datasets/{id}/class-rules/{field}`).
  - The grid draws the default rule.
  - The SDK sets classes and colours with `dataset.set_field_classes` and the default rule with
    `dataset.set_default_rule` (`fridge.argmax_rule`, `fridge.threshold_rule`).
  - The rule is kept in `segmentation_config.class_rules` and follows `rename_field` and `clone_field` like class
    names and colours.

## 2.3.0 (2026-11-08)

2.3.0 adds what a follower instance needs first: one image's patch vectors computed without a server, and a
job that imports such vectors from Parquet files in S3, so no image has to be downloaded to get its patches.
There is no migration; the upgrade note concerns the job runner's environment.

### Upgrade notes

- `docker-compose.prod.yml` now also gives the job runner `STORAGE_ENCRYPTION_KEY`, which it needs to read
  a storage configuration's credentials for the import. It's the same variable the backend already requires,
  so a deployment changes nothing. A deployment with its own compose file should add it to the job runner.

### Added

- **One image's patch vectors without a server:** `fridge.compute_image_patch_vectors(image, scale="4x4")`
  returns the vectors `compute_patch_embeddings` stores for that image (16 × 512 float32 for `4x4`), with no
  client or network, so a batch job next to the images can compute them for a server to import.
  `fridge.load_patch_model()` loads the model, offline from a warmed cache. `PATCH_MODEL_ID`,
  `PATCH_MODEL_REVISION` and `PATCH_CROP_VERSION` say which vectors are interchangeable.
- **Import patch vectors from S3:** `dataset.import_patch_vectors(prefix)` (admin;
  `POST /api/datasets/{id}/embeddings/patches/import`) loads vectors computed elsewhere from Parquet files
  under an S3 prefix, as a resumable server job. Rows match samples by filepath, unmatched rows and unreadable
  files are counted with examples, and each tile position's search index is queued afterwards (docs/SDK.md,
  "Importing patch vectors computed elsewhere"). The bucket must be served to the dataset by a storage
  configuration.

### Changed

- `compute_patch_embeddings` loads its default model, `openai/clip-vit-base-patch32`, at a pinned Hugging Face
  revision, the one that has been current since 2024-02, so its vectors stay the same as those computed
  elsewhere.

## 2.2.0 (2026-11-08)

2.2.0 is the first release with published Docker images: a server upgrades by pulling them instead of
building, and anyone can try the app with only Docker. The map's Mapbox token is now read when the
frontend starts. There is no migration; the upgrade notes cover the switch to pulling images.

### Upgrade notes

- Step 3 of [Upgrading](docs/UPGRADING.md) now pulls: after `git checkout v2.2.0`, run
  `docker compose -f docker-compose.prod.yml pull` instead of `build --pull`. 2.2.0's images are the first
  on ghcr.io, so this upgrade can already pull them.
- Nothing changes for the Mapbox token: `NEXT_PUBLIC_MAPBOX_TOKEN` in `.env` keeps working.
- Once the server runs the pulled images, the images it built for earlier releases and Docker's build cache
  are unused. `docker images` lists the old ones by your Compose project's name (`<project>-backend` and so
  on); remove them with `docker image rm`, and the build cache with `docker builder prune -a`.

### Added

- **Release images:** each release publishes its Docker images to
  `ghcr.io/freedomridge/{backend,worker,db,backup,frontend}:X.Y.Z`, and `docker-compose.prod.yml` names them.
  An upgrade pulls them (`docker compose -f docker-compose.prod.yml pull`) instead of building on the server,
  which took about an hour on a small host and filled its disk with build cache. `build:` stays, so a
  revision that isn't a release still builds from its checkout.
- **Try it with only Docker:** `docker-compose.try.yml` starts a release's published images on one machine, at
  http://localhost:3000, with no domain, TLS, Python or Node (README, "Try it locally"). After pushing a
  release's images, the workflow starts it from them without logging in to ghcr.io and logs in as admin.

### Changed

- The map's Mapbox token is read when the frontend starts, from `MAPBOX_TOKEN` (`docker-compose.prod.yml` sets
  it from `NEXT_PUBLIC_MAPBOX_TOKEN` in `.env`, as before), instead of being compiled in when the frontend is
  built. Changing the token needs `docker compose -f docker-compose.prod.yml up -d frontend`, not a rebuild, and
  one frontend image serves any deployment. In development, `NEXT_PUBLIC_MAPBOX_TOKEN` in `frontend/.env.local`
  still works.

## 2.1.2 (2026-11-08)

2.1.2 puts the Python SDK on PyPI and fixes saving a version while data is coming in, index review
waiting for good, and the single-image view's Tag dialog. It needs only the standard upgrade steps
(no migration).

### Added

- **The Python SDK is on PyPI:** `pip install freedomridge`, or `pip install "freedomridge==X.Y.Z"` for a
  given release, from 2.1.1 on. The version messages of the SDK and the server name that command instead
  of an install from GitHub.

### Fixed

- **Index review:** **Review now** could stay on "Not reviewed yet" for good. A review that finished just as
  the page read its state showed as neither running nor done, and the page stopped checking. The state is now
  read at one moment.
- **Saving a version** right after an import or edit, or while data was coming in, could fail with "Dataset
  changed during snapshot creation". Every statistics refresh records its run on the dataset, and the snapshot
  took that for a change; with data coming in, one finished during every attempt on a big dataset. A snapshot
  now conflicts only when the dataset's settings change while it copies, and is then taken again, up to twice,
  as a restore is. A field renamed or retyped during the copy no longer restarts it either: like other field
  and sample changes made meanwhile, it's left out of the version.
- **Tagging from the single-image view:** the Tag dialog read the image's tags again after every read, so the
  list flickered until the server refused with "too many requests" (#10). It reads them once.

## 2.1.1 (2026-11-07)

2.1.1 moves to transformers 5 for its security fixes. Embeddings are unchanged, so nothing needs
recomputing, and it needs only the standard upgrade steps (no migration).

### Security

- The server and the SDK's embedding extras use transformers 5 (5.21 or newer; it was 4.57), which fixes six
  advisories CI had accepted for transformers 4 (PYSEC-2025-217, PYSEC-2026-2288, -2289, -2290, -3929 and -4174).
  Embeddings are unchanged, so stored ones stay valid: text and image search, `compute_embeddings` (with
  sentence-transformers, or Hugging Face models such as DINOv3) and `compute_patch_embeddings` give vectors that
  match transformers 4.57's to a cosine of at least 0.99997. 5.21 is the oldest 5.x whose image processor takes
  the server's query images.

## 2.1.0 (2026-11-07)

2.1 lets a compute worker fit a server's maps, lays out the dataset page's top bar again, and keeps a
field's class names and colours through a rename. It needs only the standard upgrade steps (no migration),
and a 2.0 SDK works with it. Two changes return different images than 2.0: excluding a map region now keeps
the images with no location, and a search keeps the applied filters unless you choose **whole dataset**.

### Added

- `python -m fridge.worker` fits maps: on a server whose job runner leaves fits to compute workers
  (`JOB_RUNNER_PLACEMENTS=server`), a worker claims a map re-fit's fit, downloads the exported vectors, runs
  the fit on its own machine and uploads the new coordinates, and the server swaps the map in. A server too
  small to fit its maps (such as a t3.large) can have them fitted on a desktop instead.
  - The fit sizes itself to the worker's free memory. An out-of-memory kill stops only the fit, which runs
    again on 75% of the points, down to the smallest useful fit.
  - A lost lease or a cancel stops the fit at once, Ctrl-C or SIGTERM gives the job back, and a transfer that
    fails for a moment is tried again. Install the SDK with the `embeddings` extra on the worker.

### Changed

- The dataset page's top bar is laid out again.
  - **Add Filter** and **Find similar** start the filter bar, before the chips they make, and the image count
    ends it. The dataset's name, its draft filters, Saved Views, Jobs, settings and fast mode share the row above.
  - **Each filter's card switches between Builder and Query.** Click a chip, or Add Filter, and edit the filter
    as a form or as text, such as a pasted list (docs/FILTER_QUERY.md). The bar always shows chips; the
    **Query** button is gone.
  - **Find similar** opens a panel: describe what you want, or upload or paste an example image, and choose how
    many of the closest images to show. With filters applied, it searches **within your filters** (they stay, as
    a chip beside the search's) or the **whole dataset** (the results replace them, as every search did before).
    A new search replaces the previous search. The search's chip offers **top N**, which runs it again. Find
    similar from images selected in the grid is unchanged.
  - **Draft filters** show one chip per sidebar field, saying what each one is, and each can be removed on its
    own.
  - The header's image-field dropdown is gone. The grid's **View** picker now also saves the field every grid
    opens on.
- **Excluding a map region or an embeddings lasso removes what is inside it and keeps everything else**, images
  with no location (or no point on that map) included. Excluding a map region used to drop the images with no
  location too.
- [SDK.md](docs/SDK.md) has a section on showing a model's predictions as mask overlays: one mask field per
  model version, named so that it says which model it is, its class names and colours, and removing it.

### Fixed

- An embeddings lasso's chip opened the field form, which could show only the field's name (such as `clip`). It
  now says which map the lasso was drawn on and, like a map region, a click toggles it between including and
  excluding its area (the new `embedding_polygon_exclude` filter operator).
- Clicking a text or image search's chip to exclude its results changed only its label. It now excludes them.
- On a dataset with objects, a `created_at` filter matched through an image's objects (or an object's image)
  compared the outer row's date instead of the object's (or image's) in similarity search, duplicate and
  hash-stats, sparse-sample and embeddings requests. It now compares the right row's date, so such a filter can
  match more images there.
- A renamed mask or label field kept no class names or colours: its `segmentation_config` entries
  (`mask_targets` and `color_scheme.fields`) stayed under the old name. `rename_field` now moves them to the new
  name and `clone_field` copies them. `clear_field` still leaves them, so a field cleared and written again keeps
  its class names and colours.

## 2.0.0 (2026-11-06)

2.0 removes old forms of the API that 1.x still accepted, and new images now appear on every map by
themselves. Read the upgrade notes: an SDK works only with a server of its own major version.

### Added

- The SDK and the server check each other's version.
  - Every answer from the server carries its release in an `X-Fridge-Version` header. The SDK raises
    `fridge.IncompatibleServerError` when the server runs another major version, naming both versions and
    how to install the SDK of the server's release.
  - Every SDK request carries `X-Fridge-SDK-Version`, and the server refuses an SDK of another major version
    with HTTP 426 and the same advice.
- Compute workers, second part: the server side of a compute worker's job.
  - A worker claims compute work, long-polling up to 25 s, and only for datasets its owner can access. It
    renews the job's lease with heartbeats, and completes, fails or releases the job. Each claim also counts
    as the worker's heartbeat.
  - A map re-fit runs as steps that each say where they run. The export, the swap and the ranks run on the
    server; the fit is compute work. A runner that doesn't take a step's placement hands the job back.
  - A worker can download a re-fit's exported vectors, with Range requests to resume, and upload its
    coordinates under its lease. The server checks them against their sha256, the exported rows and the
    export's order before swapping the map in. No model crosses: a model is a pickle, which runs code when
    loaded.
  - `python -m fridge.worker` doesn't run fits yet. Until it does, keep `JOB_RUNNER_PLACEMENTS` at its
    default (`server,compute`). With `server` alone, fits wait for a worker and are cancelled after 12
    hours, leaving the old map.

### Changed

- Map: new images on every map are placed by the server within seconds of arriving, from the 15 mapped
  images most like them (the densest group of them on the map), by a new background job, **Placing new
  points on the map**. Before, they waited for the optional projection worker or a
  `Dataset.project_pending()` run with a saved UMAP model, and appeared only where one of those ran.
  - It covers every whole-image map, re-fitted or made with `compute_visualization`. A field with no map
    yet gets nothing placed until its first fit (`dataset.map_state(field)["current_points"]` says how
    many points a map has). Patch maps aren't placed, as before.
  - While `compute_visualization` lays out a map again, placement on that map waits, so images ingested
    meanwhile land on the new layout. A script that dies holds placement up for at most ten minutes. Another
    writer of a full layout can do the same with `PUT`/`DELETE /api/datasets/{id}/embeddings/placement-hold`.
  - No map keeps a model: a re-fit no longer saves one, which took about as much disk as the exported
    vectors (tens of GB for millions of images). A model kept from an earlier re-fit is deleted when its
    map is next re-fitted.
  - Measured on 3.7 million images, 9 in 10 new images land within 1.3% of the map's width of where
    UMAP's own fit put them ([JOBS.md](docs/architecture/JOBS.md), "Placing new samples"). Placed images
    drift as a map keeps growing, so re-fit a map that has grown well past its fit.
- `Dataset.create_view()` makes a private view unless `is_public=True`, like `client.create_view()` and
  the app's Save View.

### Fixed

- Histograms of a view whose filter is long (a selection of more than about 8,000 samples, or a long `in`
  list) failed with `400 Invalid HTTP request received.`: the filter went in the URL, past uvicorn's 64 KB
  request line. The app and `view.histogram_values()` now send it in the body of
  `POST /api/datasets/{id}/histogram` and `.../histogram/preview`; the GET forms remain.

### Removed

- The projection worker (`scripts/umap_project_job.py`, the `umap-worker` service and its `umap` Compose
  profile), `Dataset.project_pending()`, and `compute_visualization(save_model_path=...)`: the server
  places new points itself. `python -m fridge.umap_worker fit` still fits every embedding field of a
  dataset, and no longer saves a model.
- The legacy S3 proxy `GET /media/s3/<key>`: it was admin-only, read an environment-variable bucket and
  couldn't check dataset access. Every image is served by `/api/samples/{id}/media`.
- The SDK's image loader no longer rewrites the old proxy forms `/media/s3/<key>` (with `S3_BUCKET`) or
  `/media/<path>` (under `FRIDGE_DATA_ROOT`). A filepath is `s3://bucket/key` or a local path: absolute as
  it is (an external drive at `/media/<user>/...` included), relative under `FRIDGE_DATA_ROOT`.
- `GET /api/datasets/{id}/map_points`, and `POST .../map_points` without `zoom` or `"points": true`. Both
  returned every located sample of the dataset at once, with no bound. The map sends its zoom; send
  `"zoom"` (clusters below 12, points from 12) or `"points": true` (every point, up to the cap).
- The single `embedding` of a sample (`Sample(embedding=[...])` and `"embedding": [...]` in
  `POST /datasets/{id}/samples`). It was stored as the `clip` field whatever model made the vector. Use
  `embeddings={"clip": [...]}` (any field name).
- The flat filter form `{"field": value}` (with lists and `{"min", "max"}` ranges) in the `filters` of
  `GET /datasets/{id}/samples` and the other filtered endpoints. Filters are a filter tree:
  `{"field", "operator", "value"}` or `{"logic", "filters"}`, as the app, the SDK and the query language send.
- The `file_date`, `date_min`, `date_max`, `brightness_min` and `brightness_max` query parameters of
  `GET /datasets/{id}/samples`, which filtered fixed metadata keys.

### Upgrade notes

- **Upgrade the Python SDK together with the server.** An SDK works only with a server of its own major
  version. SDKs before 2.0 neither send their version nor check the server's, so a 2.x server can't refuse
  a 1.x SDK: it fails wherever the API changed instead. Install the SDK from the server's release:
  `pip install "freedomridge @ git+https://github.com/freedomridge/freedomridge.git@v2.0.0#subdirectory=python"`.
- Three database migrations, `0004` to `0006`. Apply them with `scripts/apply_migrations.sh`, as step 4 of
  [Upgrading](docs/UPGRADING.md) describes. Each waits at most 2 seconds for its locks: if one stops with a
  lock timeout, run it again. 2.0 keeps 1.x's database baseline, so a database of any 1.x release upgrades
  straight to 2.0.0 (CI checks every one).
- Migration `0004_map_state_without_model.sql` lets a re-fitted map have no model file (a map fitted on a
  compute worker, which never brings one back). It only changes a check on `embedding_map_state`, and is
  applied like the others.
- Migration `0005_map_placement_history.sql` rebuilds two small indexes of the job history, so the new
  placement jobs stay out of a dataset's job history like statistics and are deleted after a day. While it
  builds them, job updates wait; the indexes cover the jobs table, which stays small because automatic
  runs are pruned daily (about 1,000 rows and 15 MB on a deployment three days in).
- Migration `0006_map_placement_hold.sql` adds a column to `embedding_viz_meta`, and is applied like the
  others.
- **If you ran the projection worker** (`--profile umap`), stop and remove its container before upgrading:
  `docker compose --profile umap rm -sf umap-worker` (or `docker compose up -d --remove-orphans` afterwards).
  The new Compose file no longer defines it, so an upgrade would leave the old container running from its old
  image, still projecting with saved models.
- Saved UMAP models (`<dataset>__<field>.joblib` in `FRIDGE_UMAP_MODEL_DIR`) are no longer read; delete
  them to free their disk. A script that called `project_pending()` after an ingest needs no step now; one
  that made a field's first map with `compute_visualization()` keeps doing so.
- No stored filepath needs rewriting unless it uses the old proxy forms, which the server stopped writing
  long ago. Check with `SELECT count(*) FROM samples WHERE filepath LIKE '/media/s3/%';`: it should be 0. A
  `/media/...` path that is a real file on disk (a mounted drive) keeps working. A `/media/<path>` in the old
  local proxy form (relative to `FRIDGE_DATA_ROOT`, not a real file) no longer resolves in the SDK's image
  loader (the app never served it): store the relative path instead.
- A script that fetched every location from `map_points` gets a 422: send the zoom, or `"points": true`, or
  page through `samples/query` for the `location` field.
- `Sample(embedding=...)` is a `TypeError`, and the API refuses `"embedding"` with a 422 that names the
  replacement, so an older client's vectors are never silently dropped.
- A flat `filters` object is now a 422 naming the tree form. `{}` still means no filter. The five removed
  query parameters are a 422 that gives the filter tree to send instead (for example
  `{"field": "brightness", "operator": ">=", "value": 0.3}`), so a script using them fails rather than
  getting the whole dataset.
- A script that relied on `Dataset.create_view()` sharing the view with everyone must pass `is_public=True`
  (a dataset's default view must be public).

## 1.4.0 (2026-11-06)

### Added

- A filter query language: filters written as text, checked against the dataset's own fields
  ([FILTER_QUERY.md](docs/FILTER_QUERY.md)), for example
  `serial in (103000752 103001025) AND split = train AND NOT (score < 0.2 OR note exists)`.
  - **Query** in the filter bar shows the current filters as text to read, copy, paste or edit, and
    Apply turns the text back into chips.
  - A list takes commas or any whitespace between values, so a pasted column of serial numbers works
    as is.
  - A mistake names its line and column, with a suggestion ("unknown field 'splt' (did you mean
    'split'?)"), and changes nothing.
  - Concept scores, map regions, lassos and selections have no text form and stay as chips.
  - The same text works in the SDK (`dataset.query(...)` and the new
    `dataset.create_view(name, query=...)`) and over HTTP
    (`POST /api/datasets/{id}/filter_query/parse` and `.../format`).
- Map: a click on a cluster bubble now zooms in until the bubble breaks apart. It fits every image
  the bubble counts, and always goes at least one zoom level deeper.
- Compute workers, first part: a worker token (`"scope": "worker"` in `POST /api/tokens`,
  `client.create_token(name, scope="worker")`), which only the new worker endpoints accept, and
  `python -m fridge.worker`, which registers a machine with the server and keeps it online.
  **Settings → Compute Workers** and `GET /api/workers` list workers (an admin sees all of them), and
  System status counts them. **API Tokens** makes a worker token (**Used by: a compute worker**).

### Changed

- Map: a cluster bubble takes in the individual points it is drawn over and counts them, instead of
  drawing them on top of it. Bubbles grow and shrink with the map between data loads, so a circle
  always covers exactly the points it counts.
- Map: the map fills its panel when the panel is resized (dragging a separator, splitting a panel).
  Before, it kept its old size, with a black strip beside it.

### Fixed

- Map: the clustered view slowed down after its first few uses on each database connection. From
  the sixth run, PostgreSQL could switch to a generic plan, about 9 times slower: 14 s instead of
  1.5 s on 3.75M samples at zoom 4.5.

### Upgrade notes

- **`dataset.query()` now uses the server's parser**, the same one as the filter bar. Existing
  queries keep working, `BETWEEN` and `LIKE '%x%'` included. Two things differ:
  - **A field the dataset doesn't have raises `ValueError`**, naming its line, its column and the
    closest field. Before, a misspelt field silently matched nothing (or, with `IS NULL`, everything).
  - **`AND` binds tighter than `OR`, as in SQL.** `a = 1 OR b = 2 AND c = 3` now means
    `a = 1 OR (b = 2 AND c = 3)`; the SDK used to read it as `(a = 1 OR b = 2) AND c = 3`. Add
    brackets to a query that relied on the old order.
- One database migration, `0003_compute_worker_tokens.sql`, which adds a column to `api_tokens` and
  two to `workers`. Apply it with `scripts/apply_migrations.sh`, as step 4 of
  [Upgrading](docs/UPGRADING.md) describes. It waits at most 2 seconds for its locks: if it stops with
  a lock timeout, run it again.
- **Docker:** `docker-compose.prod.yml` mounts the `umap_models` volume on the job-runner at
  `/models` (`FRIDGE_UMAP_MODEL_DIR`), and takes an optional `JOB_RUNNER_MEMORY_LIMIT` (its
  `mem_limit` and `memswap_limit`).
  - **Unset (the default):** there is no limit, and server-side map re-fits stay skipped, as before.
    No action is needed to keep today's behaviour.
  - **Set, for example to `24g`:** re-fits run inside that limit, and the fit is the kernel's first
    choice for an out-of-memory kill, so the runner survives one.
  - On a t3.large, leave it unset ([Deploy to AWS](docs/DEPLOY_TO_AWS.md)).

## 1.3.1 (2026-11-06)

### Fixed

- Restoring a version (**Restore sample data**, `POST /datasets/{id}/versions/{version_id}/revert`,
  `Dataset.revert()`) failed with 409 "Dataset changed during restore" whenever something else wrote
  to the dataset while it ran. That included the statistics refresh that the previous restore started,
  so two restores in a row could fail. The server now runs the restore again, up to three attempts in
  all, and returns the 409 only when every attempt is interrupted.

### Upgrade notes

- No database migration. Only the server changed; the web app and the Python SDK are the same as in
  1.3.0.

## 1.3.0 (2026-11-05)

### Added

- A dataset can have a default view: a public saved view the web app opens the dataset on, for
  example one whose concept filters hide black images or road photos. An administrator stars it in
  **Saved Views** (`default_view_id` in `PATCH /datasets/{id}`). Its filters show in the filter bar
  after a **Default view:** label with the view's name. **Clear All** keeps them, and **Show all
  images** removes them until the next Clear All. Only the app applies it: the API and the SDK still
  return every sample. The view must be public, and stays public while it is the default.
- CI checks the upgrade path: a database created by each 1.x release, upgraded with the current
  migrations, must match a fresh install. Contributors run the whole CI on their own machine with
  `scripts/ci_local.sh <commit>`.

### Upgrade notes

- One database migration, `0002_dataset_default_view.sql`, which adds a column to `datasets`. Apply
  it with `scripts/apply_migrations.sh`, as step 4 of [Upgrading](docs/UPGRADING.md) describes. It
  locks `datasets` and `views` for an instant and waits at most 2 seconds for those locks: if it
  stops with a lock timeout because something was using the tables, run it again.

## 1.2.1 (2026-11-05)

### Fixed

- `fridge.compute_image_metrics()` and `compute_metrics()` were slower in 1.2.0 than in 1.1.0 when
  several processes compute them at once, as an ingest does: 16 processes computed saturation for about
  38 images a second, against 78 with 1.1.0. Saturation is now computed a strip of rows at a time, which
  makes it about 520 a second, and an ingest with 16 worker processes went from 7.2 images/s to 8.9
  (8.0 with 1.1.0). The values are identical.

### Upgrade notes

- No database migration. Only the Python SDK changed; the server and the web app are the same as in
  1.2.0.

## 1.2.0 (2026-11-04)

### Added

- SDK: `dataset.delete_embeddings(field, sample_ids)` and `view.delete_embeddings(field)` delete one
  embedding field's vectors for chosen samples, and `dataset.delete_embedding_field(field)` deletes
  them for every sample, as resumable background jobs (`POST /datasets/{id}/embeddings/{field}/delete`,
  administrators only). Samples, metadata, the field's map, model record and search index stay. The
  cleared samples are listed by `missing("embedding", field=...)` for a refill. A view without a filter
  and a filter whose conditions have no value are refused rather than taken as every sample.
- SDK: `compute_embeddings(model_source="huggingface")` computes embeddings with a Hugging Face image
  model such as DINOv3 (`facebook/dinov3-vitl16-pretrain-sat493m`), using the model's own preprocessing
  and its pooled output. Install the `huggingface-embeddings` extra, which adds torchvision.
- The Docker deployment guide has a **Sizing** section: disk per sample, vector and search-index entry,
  RAM for search and for the job runner, and where heavy computation runs.
- `CLAUDE.md`, the known-issues list and three design records are now part of the published source.

### Changed

- Patch search and find-unlabeled use one search index per tile position once every position of the
  scale has one (`build_ann_index("clip_patch_4x4_r0c0")` and so on, 16 for `4x4`). On a 41,620-image
  dataset a search took 40–120 ms instead of 1–1.5 s; on a small server it was 15–30 s before. Results
  are approximate, like similarity search (top-50 recall about 0.99). Without the indexes, every patch
  is ranked exactly, as before.
- `fridge.compute_image_metrics()` and `compute_metrics()` are about 2.4× faster. The values are
  identical.
- Uploading vectors of another dimension to a field that has no vectors left but still has its search
  index is refused with 422 naming the index, instead of failing with a server error.
- Backup retention prunes only `freedomridge_*.sql.gz` dumps.
- Upgrading: how to clear Docker's old build cache after an upgrade.

### Fixed

- A new user's home page stayed blank after the required password change until the page was reloaded.

### Upgrade notes

- No database migration.
- For fast patch search, build the per-position indexes once per patch scale after upgrading, for
  example for `4x4`:
  `python -c 'from fridge import Dataset, connect; connect(); ds = Dataset.from_id(DATASET_ID); [print(ds.build_ann_index(f"clip_patch_4x4_r{r}c{c}")) for r in range(4) for c in range(4)]'`
  (`Dataset.from_id`, because `Dataset("name")` creates a dataset whose name is mistyped).
  Each index takes about as much disk as its vectors and covers every dataset with that field; on a
  workstation each took about 18 s for 55,000 vectors.

## 1.1.0 (2026-11-04)

### Added

- Storage configurations can be limited to chosen datasets (**Settings → Storage
  Configuration → Datasets → Only these datasets**); other datasets are refused their
  buckets. Configurations still serve all datasets unless limited. Migration
  `0001_storage_config_dataset_scope.sql`.
- SDK: `dataset.version(name)` returns a read-only view of a saved version that is queried like
  a `DatasetView` (`count`, `distinct`, `count_values`, `aggregate`, `filter`, `select_fields`,
  iteration), computed in the database against the version's stored samples.
- SDK: `dataset.add_samples_from(source)` copies samples from a dataset or view, with their
  metadata, tags, location, array fields, embeddings and hashes, adding only the ones the target
  lacks.
- SDK: `dataset.load_view(name)` turns a saved view into a `DatasetView`, combining its stages as
  the app does.
- SDK: `compute_embeddings(skip_existing=True)` embeds only samples that lack the field;
  `/datasets/{id}/missing` takes an `after_id` cursor.
- SDK: `fridge.compute_image_metrics(img)` computes the image-quality metrics
  `compute_metrics()` stores, for one image.
- SDK: `connect(timeout=...)` sets the default request timeout.
- The home page's New Dataset and Create Dataset buttons open a form to create a dataset
  (admins only; public #1).

### Changed

Two API responses change (the Bearer token and slim query entries below); scripts that relied on
the old behavior may need updating.

- An invalid or expired API token (`Authorization: Bearer ...`) is rejected with 401. Before, the
  request was served as anonymous, so a script with a bad token saw empty results instead of an
  error.
- A storage configuration that is added, changed or deleted applies to every backend worker on
  its next request. Before, other workers could keep refusing a newly added bucket ("Bucket not
  authorized for this dataset", **Unavailable** grid tiles), or keep using old credentials, for up
  to 15 minutes.
- When several configurations cover a bucket, a dataset's own configuration
  (`storage_config_id`) now comes first, ahead of another configuration whose bucket name matches
  exactly.
- Slim sample queries (`slim: true` with `fields`) return metadata values with their JSON types
  (numbers, booleans, lists) instead of text, and accept any key, including keys with `:`, which
  were dropped before. CSV export of such columns is no longer blank.

### Fixed

- Text search, prompt concepts and reverse image search no longer fail with a server error on
  Python 3.14: the CLIP text and image towers now load with their own configs (public #6).
- SDK: `Sample.heading` was always `None` for samples read from the server.

## 1.0.0 (2026-11-02)

The first public release.
