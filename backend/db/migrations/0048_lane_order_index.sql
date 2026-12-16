-- A dataset lane's jobs start in the order they were queued (docs/architecture/JOBS.md, "Claiming"): a job that never
-- started does not start while an earlier job of its lane is still going to. A claim finds each lane's first job that
-- holds its place, its head, and under the lane's lock asks again whether an earlier job holds its candidate back; the
-- Jobs panel asks the same for each waiting job it shows. This index answers both with one lane's never-started queued
-- jobs in the queue's order. Without it they walk the dataset's queued jobs of every lane (asked for each of 3,000
-- jobs of one dataset, 2,000 of them in another lane: 334 ms instead of 23 ms, measured).
--
-- Small: only queued jobs that never started, of a dataset. Built in the migration's transaction, which holds writes
-- to jobs for the build (one read of the table); it gives up after lock_timeout rather than queue behind a long
-- reader (the runner rolls the file back; run it again). No row is written.
SET LOCAL lock_timeout = '2s';

CREATE INDEX IF NOT EXISTS idx_jobs_lane_unstarted ON jobs(dataset_id,lane,available_at,created_at,id)
    WHERE state='queued' AND started_at IS NULL AND dataset_id IS NOT NULL;
