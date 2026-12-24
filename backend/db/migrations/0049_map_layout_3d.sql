-- A map may have a second layout of its points, in three dimensions, beside its 2D one (the embeddings panel's 3D
-- view). It is a layout of its own, fitted from the same vectors: making or remaking either leaves the other.
--
-- A point's 3D place is three nullable columns beside its 2D one, in embedding_coordinates and in its copy for
-- reading a map in sample order, embedding_viz_rank: no value where the map has no 3D layout or the point is not
-- on it yet. Deleting a point, its sample or its dataset takes them with it, as before. The map's 3D layout has an
-- id of its own in embedding_layouts (layout3_id; a mirror's pending one beside it), so a selection drawn on it can
-- tell that it was made again, without a new 2D layout touching it.
--
-- No row is written: the columns are added empty, which rewrites no table. Each statement takes its table's lock
-- for a moment and gives up after lock_timeout rather than queue behind a long reader (the runner rolls the file
-- back; run it again). The checks on the new columns of embedding_coordinates are verified against its rows, one
-- read of the table. Run again on a database that has it, it changes nothing: the columns are there and are left,
-- and the checks, the trigger and the functions are put back as they are (the all-or-none check is verified once
-- more).
SET LOCAL lock_timeout = '2s';

ALTER TABLE embedding_coordinates
    ADD COLUMN IF NOT EXISTS x3 DOUBLE PRECISION CHECK (x3 > '-Infinity'::float8 AND x3 < 'Infinity'::float8),
    ADD COLUMN IF NOT EXISTS y3 DOUBLE PRECISION CHECK (y3 > '-Infinity'::float8 AND y3 < 'Infinity'::float8),
    ADD COLUMN IF NOT EXISTS z3 DOUBLE PRECISION CHECK (z3 > '-Infinity'::float8 AND z3 < 'Infinity'::float8),
    DROP CONSTRAINT IF EXISTS embedding_coordinates_3d_whole,
    ADD CONSTRAINT embedding_coordinates_3d_whole CHECK ((x3 IS NULL) = (y3 IS NULL) AND (y3 IS NULL) = (z3 IS NULL));

ALTER TABLE embedding_viz_rank
    ADD COLUMN IF NOT EXISTS x3 REAL, ADD COLUMN IF NOT EXISTS y3 REAL, ADD COLUMN IF NOT EXISTS z3 REAL;

ALTER TABLE embedding_layouts
    ADD COLUMN IF NOT EXISTS layout3_id UUID,
    ADD COLUMN IF NOT EXISTS pending_layout3_id UUID,
    DROP CONSTRAINT IF EXISTS embedding_layouts_check,
    ADD CONSTRAINT embedding_layouts_check
        CHECK ((pending_txid IS NULL) = (pending_layout_id IS NULL AND pending_layout3_id IS NULL));

-- The rank rows follow a point's 3D place as they follow its 2D one, and a write of 3D places alone no longer marks
-- the map's ranks stale: the update trigger now also sees the rows as they were, to tell which points moved in 2D.
DROP TRIGGER IF EXISTS trg_coordinates_update ON embedding_coordinates;

CREATE OR REPLACE FUNCTION coordinates_sync_viz_rank() RETURNS trigger AS $$
BEGIN
    IF NULLIF(current_setting('fridge.deletion_dataset', TRUE), '') IS NOT NULL THEN
        RETURN NULL;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM coordinate_new) THEN
        RETURN NULL;
    END IF;
    -- Wait out a full rebuild of the same dataset (sorted, so writers cannot deadlock).
    PERFORM pg_advisory_xact_lock_shared(20261020, d.dataset_id)
       FROM (SELECT DISTINCT s.dataset_id FROM coordinate_new n JOIN samples s ON s.id = n.sample_id
             ORDER BY 1) d;
    IF TG_OP = 'UPDATE' THEN
        EXECUTE $q$
            UPDATE embedding_viz_rank r SET x = n.x, y = n.y, x3 = n.x3, y3 = n.y3, z3 = n.z3
              FROM coordinate_new n JOIN samples s ON s.id = n.sample_id
             WHERE r.dataset_id = s.dataset_id AND r.field_name = n.field_name AND r.sample_id = n.sample_id$q$;
        EXECUTE $q$
            UPDATE embedding_viz_meta m SET rank_stale = TRUE
              FROM (SELECT DISTINCT s.dataset_id, n.field_name FROM coordinate_new n
                    JOIN coordinate_old o ON o.sample_id = n.sample_id AND o.field_name = n.field_name
                    JOIN samples s ON s.id = n.sample_id
                   WHERE (o.x, o.y) IS DISTINCT FROM (n.x, n.y)) d
             WHERE m.dataset_id = d.dataset_id AND m.field_name = d.field_name AND NOT m.rank_stale$q$;
    ELSE
        EXECUTE $q$
            INSERT INTO embedding_viz_rank (dataset_id, field_name, sample_id, rank, x, y, x3, y3, z3)
            SELECT s.dataset_id, n.field_name, n.sample_id,
                   FLOOR(random() * GREATEST(m.total_points::double precision / GREATEST(m.occupied_cells, 1), 1.0))::int,
                   n.x, n.y, n.x3, n.y3, n.z3
              FROM coordinate_new n JOIN samples s ON s.id = n.sample_id
              JOIN embedding_viz_meta m ON m.dataset_id = s.dataset_id AND m.field_name = n.field_name
            ON CONFLICT (dataset_id, field_name, sample_id) DO NOTHING$q$;
    END IF;
    EXECUTE $q$
        DELETE FROM embedding_projection_pending p USING coordinate_new n
         WHERE p.sample_id = n.sample_id AND p.field_name = n.field_name$q$;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_coordinates_update
    AFTER UPDATE ON embedding_coordinates REFERENCING OLD TABLE AS coordinate_old NEW TABLE AS coordinate_new
    FOR EACH STATEMENT EXECUTE FUNCTION coordinates_sync_viz_rank();

-- A full re-rank copies the 3D places into the rows it writes.
CREATE OR REPLACE FUNCTION recompute_viz_rank(
    p_dataset_id INTEGER, p_field TEXT, p_full BOOLEAN DEFAULT TRUE
) RETURNS INTEGER AS $$
DECLARE
    g CONSTANT INTEGER := 200;
    v_xmin DOUBLE PRECISION; v_xmax DOUBLE PRECISION;
    v_ymin DOUBLE PRECISION; v_ymax DOUBLE PRECISION;
    v_total INTEGER; v_occupied INTEGER;
    v_n INTEGER := 0;
BEGIN
    PERFORM require_writable_dataset(p_dataset_id);
    IF NOT p_full THEN
        -- Heal a failed initial rank once; subsequent upkeep never scans the field.
        IF NOT EXISTS (SELECT 1 FROM embedding_viz_meta
                       WHERE dataset_id = p_dataset_id AND field_name = p_field) THEN
            RETURN recompute_viz_rank(p_dataset_id, p_field, TRUE);
        END IF;
        RETURN 0;
    END IF;
    IF p_full THEN
        -- Explicit full rebuilds fence only this dataset's rank writers: the coordinate
        -- triggers take 20261020 shared, and every sample/dataset delete path takes the
        -- field-lifecycle lock (20261016) exclusive first. Other datasets never wait.
        -- Incremental upkeep returns above without these locks or scanning old rows.
        PERFORM pg_advisory_xact_lock_shared(20261016, p_dataset_id);
        PERFORM pg_advisory_xact_lock(20261020, p_dataset_id);
        SELECT MIN(e.x), MAX(e.x), MIN(e.y), MAX(e.y), COUNT(*)
          INTO v_xmin, v_xmax, v_ymin, v_ymax, v_total
          FROM embedding_coordinates e JOIN samples s ON e.sample_id = s.id
         WHERE s.dataset_id = p_dataset_id AND e.field_name = p_field AND e.x IS NOT NULL;

        DELETE FROM embedding_viz_rank WHERE dataset_id = p_dataset_id AND field_name = p_field;

        IF v_total IS NULL OR v_total = 0 THEN
            DELETE FROM embedding_viz_meta WHERE dataset_id = p_dataset_id AND field_name = p_field;
            RETURN 0;
        END IF;

        INSERT INTO embedding_viz_rank (dataset_id, field_name, sample_id, rank, x, y, x3, y3, z3)
        SELECT p_dataset_id, p_field, e.sample_id,
               ROW_NUMBER() OVER (
                   PARTITION BY
                       LEAST(GREATEST(FLOOR((e.x - v_xmin) / NULLIF(v_xmax - v_xmin, 0) * g)::int, 0), g - 1),
                       LEAST(GREATEST(FLOOR((e.y - v_ymin) / NULLIF(v_ymax - v_ymin, 0) * g)::int, 0), g - 1)
                   ORDER BY random()
               ) - 1,
               e.x, e.y, e.x3, e.y3, e.z3
          FROM embedding_coordinates e JOIN samples s ON e.sample_id = s.id
         WHERE s.dataset_id = p_dataset_id AND e.field_name = p_field AND e.x IS NOT NULL;
        GET DIAGNOSTICS v_n = ROW_COUNT;

        SELECT COUNT(*) INTO v_occupied
          FROM embedding_viz_rank
         WHERE dataset_id = p_dataset_id AND field_name = p_field AND rank = 0;

        -- A full re-rank is the only thing that clears rank_stale (set by the
        -- coordinate trigger): the coverage ORDER is now
        -- computed for the layout the coordinates actually have. Under the fence the
        -- rows just inserted are the field's whole membership, so v_n is exact.
        INSERT INTO embedding_viz_meta
            (dataset_id, field_name, grid, x_min, x_max, y_min, y_max, occupied_cells, total_points, updated_at, rank_stale)
        VALUES (p_dataset_id, p_field, g, v_xmin, v_xmax, v_ymin, v_ymax, GREATEST(v_occupied, 1), v_n, now(), FALSE)
        ON CONFLICT (dataset_id, field_name) DO UPDATE SET
            grid = EXCLUDED.grid, x_min = EXCLUDED.x_min, x_max = EXCLUDED.x_max,
            y_min = EXCLUDED.y_min, y_max = EXCLUDED.y_max,
            occupied_cells = EXCLUDED.occupied_cells, total_points = EXCLUDED.total_points,
            updated_at = now(), rank_stale = FALSE;
        RETURN v_n;
    END IF;
    RETURN v_n;
END;
$$ LANGUAGE plpgsql;

-- A new 3D layout of a map: its own id, as bump_map_layout gives the 2D layout's.
CREATE OR REPLACE FUNCTION bump_map_layout3(p_dataset_id INTEGER, p_field TEXT) RETURNS UUID AS $$
DECLARE
    made UUID := gen_random_uuid();
BEGIN
    INSERT INTO embedding_layouts (dataset_id, field_name, layout3_id)
    VALUES (p_dataset_id, regexp_replace(p_field, '(_patch_\d+x\d+)_r\d+c\d+$', '\1'), made)
    ON CONFLICT (dataset_id, field_name) DO UPDATE SET layout3_id = EXCLUDED.layout3_id;
    IF EXISTS (SELECT 1 FROM datasets WHERE id = p_dataset_id AND followed) THEN
        INSERT INTO dataset_changes (dataset_id, kind) VALUES (p_dataset_id, 'maps');
    END IF;
    RETURN made;
END;
$$ LANGUAGE plpgsql;
