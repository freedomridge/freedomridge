-- A third job lane, 'background', for the image metrics job (backend/image_metrics.py; docs/architecture/JOBS.md,
-- "Lanes"): a run of hours holds up no other job of its dataset, and none holds it up. A job owns its dataset's lane
-- from its first claim to its end, so in the user lane a run would hold bulk edits and index builds, and in the
-- maintenance lane statistics and map placement.
--
-- Only the two lane CHECKs change, under the names a fresh install from schema.sql gives its inline CHECKs, so the
-- upgraded schema equals a fresh one. No row is written; the validation reads jobs (history included) and
-- dataset_job_lanes under the new constraints' lock.
SET LOCAL lock_timeout = '2s';

ALTER TABLE jobs DROP CONSTRAINT jobs_lane_check,
    ADD CONSTRAINT jobs_lane_check CHECK (lane IN ('maintenance','user','background')) NOT VALID;
ALTER TABLE jobs VALIDATE CONSTRAINT jobs_lane_check;
ALTER TABLE dataset_job_lanes DROP CONSTRAINT dataset_job_lanes_lane_check,
    ADD CONSTRAINT dataset_job_lanes_lane_check CHECK (lane IN ('maintenance','user','background')) NOT VALID;
ALTER TABLE dataset_job_lanes VALIDATE CONSTRAINT dataset_job_lanes_lane_check;
