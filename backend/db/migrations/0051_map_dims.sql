-- The layouts setting of a dataset (datasets.map_dims: '2d', '3d' or 'both'), and the nine numbers that mark a flat
-- map (embedding_layouts.flat_projection): one whose x and y are a view of its 3D places.
--
-- A dataset that is there gets 'both' where one of its maps has a 3D layout, else '2d'. Only the run that adds the
-- column does this, so running the file again leaves a setting somebody has changed since. A follower of a dataset
-- that gets 'both' is told to read its settings again, here: the trigger that logs a setting's change is replaced
-- only further down, and until then does not look at this column (so it does not refuse the write on a mirror
-- either, whose own maps may have a 3D layout). A dataset being deleted takes no write and is left.
SET LOCAL lock_timeout = '2s';

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = current_schema() AND table_name = 'datasets' AND column_name = 'map_dims') THEN
        ALTER TABLE datasets ADD COLUMN map_dims TEXT NOT NULL DEFAULT '2d'
            CONSTRAINT datasets_map_dims_check CHECK (map_dims IN ('2d', '3d', 'both'));
        WITH both_layouts AS (
            UPDATE datasets d SET map_dims = 'both'
             WHERE NOT d.deleting AND EXISTS (SELECT 1 FROM embedding_layouts l
                                              WHERE l.dataset_id = d.id AND l.layout3_id IS NOT NULL)
            RETURNING d.id, d.followed
        )
        INSERT INTO dataset_changes (dataset_id, kind) SELECT id, 'settings' FROM both_layouts WHERE followed;
    END IF;
END;
$$;

ALTER TABLE embedding_layouts
    ADD COLUMN IF NOT EXISTS flat_projection DOUBLE PRECISION[]
        CONSTRAINT embedding_layouts_flat_projection_check CHECK (cardinality(flat_projection) = 9);

-- The setting is logged for followers and read-only on a mirror, as the dataset's other settings are, and a version
-- that never recorded it differs in nothing by that.
CREATE OR REPLACE FUNCTION dataset_snapshots_equal(left_snapshot JSONB, right_snapshot JSONB) RETURNS BOOLEAN
LANGUAGE SQL IMMUTABLE PARALLEL SAFE AS $$
    WITH normalized AS (
        -- The layouts setting (0051), where one snapshot never recorded it, is no difference.
        SELECT normalize_dataset_snapshot(left_snapshot)
                   - CASE WHEN right_snapshot ? 'map_dims' THEN '{}'::text[] ELSE '{map_dims}' END AS lhs,
               normalize_dataset_snapshot(right_snapshot)
                   - CASE WHEN left_snapshot ? 'map_dims' THEN '{}'::text[] ELSE '{map_dims}' END AS rhs
    ), definitions AS (
        SELECT lhs_field, rhs_field FROM normalized,
            LATERAL jsonb_array_elements(lhs->'fields') lhs_field
            FULL JOIN LATERAL jsonb_array_elements(rhs->'fields') rhs_field
                ON lhs_field->>'field_name' = rhs_field->>'field_name'
    )
    SELECT CASE
        WHEN left_snapshot IS NULL OR right_snapshot IS NULL
            THEN left_snapshot IS NOT DISTINCT FROM right_snapshot
        WHEN left_snapshot->>'field_registry_version' = '1' AND right_snapshot->>'field_registry_version' = '1'
            THEN lhs = rhs
        ELSE (lhs - 'fields') = (rhs - 'fields') AND NOT EXISTS (
            SELECT 1 FROM definitions WHERE
                CASE WHEN lhs_field IS NOT NULL AND rhs_field IS NOT NULL
                    THEN lhs_field <> rhs_field
                    WHEN (lhs_field IS NULL AND left_snapshot->>'field_registry_version' IS DISTINCT FROM '1'
                              AND right_snapshot->>'field_registry_version' = '1')
                      OR (rhs_field IS NULL AND right_snapshot->>'field_registry_version' IS DISTINCT FROM '1'
                              AND left_snapshot->>'field_registry_version' = '1')
                    THEN COALESCE(lhs_field, rhs_field)->>'origin' <> 'metadata'
                      OR COALESCE(lhs_field, rhs_field)->>'display_type' IS NOT NULL
                      OR COALESCE(lhs_field, rhs_field)->>'overlay_config' IS NOT NULL
                      OR COALESCE(lhs_field, rhs_field)->>'description' IS NOT NULL
                      OR COALESCE(lhs_field, rhs_field)->>'unit' IS NOT NULL
                    ELSE TRUE
                END
        )
    END FROM normalized
$$;

CREATE OR REPLACE FUNCTION log_dataset_settings() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        -- Its subscriptions go with it (ON DELETE CASCADE), so nobody could read or acknowledge its log rows: they go too.
        DELETE FROM sample_block_changes WHERE dataset_id = OLD.id;
        DELETE FROM vector_changes WHERE dataset_id = OLD.id;
        DELETE FROM dataset_changes WHERE dataset_id = OLD.id;
        DELETE FROM map_block_changes WHERE dataset_id = OLD.id;
        RETURN NULL;
    END IF;
    -- The deletion's own change, its foreign key clearing the default view (guard_dataset_row), is no mirror's write
    -- and no news for followers: the dataset is going (0023).
    IF current_setting('fridge.deletion_dataset', TRUE) = NEW.id::text THEN
        RETURN NULL;
    END IF;
    IF (OLD.name, OLD.description, OLD.media_fields, OLD.grid_media_field, OLD.modal_media_field,
        OLD.segmentation_config, OLD.default_view_id, OLD.map_dims)
        IS DISTINCT FROM (NEW.name, NEW.description, NEW.media_fields, NEW.grid_media_field, NEW.modal_media_field,
                          NEW.segmentation_config, NEW.default_view_id, NEW.map_dims) THEN
        PERFORM require_mirror_sync(NEW.id);
        IF NEW.followed THEN
            INSERT INTO dataset_changes (dataset_id, kind) VALUES (NEW.id, 'settings');
        END IF;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

-- (0051) The flat place of a 3D place: what a flat map's x and y are, by its nine numbers (the middle of the 3D places
-- and the view's two directions, embedding_layouts.flat_projection). ARRAY[x, y]. Every statement that writes a point
-- of a flat map calls it, so a row's x, y are equal to what it gives for that row's 3D place.
CREATE OR REPLACE FUNCTION flat_place(x3 DOUBLE PRECISION, y3 DOUBLE PRECISION, z3 DOUBLE PRECISION,
                                      projection DOUBLE PRECISION[]) RETURNS DOUBLE PRECISION[]
LANGUAGE SQL IMMUTABLE PARALLEL SAFE AS $$
    SELECT ARRAY[
        (x3 - projection[1]) * projection[4] + (y3 - projection[2]) * projection[5]
            + (z3 - projection[3]) * projection[6],
        (x3 - projection[1]) * projection[7] + (y3 - projection[2]) * projection[8]
            + (z3 - projection[3]) * projection[9]
    ]
$$;
