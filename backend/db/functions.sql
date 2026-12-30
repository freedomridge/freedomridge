-- GENERATED from backend/db/schema.sql — do not edit by hand.
-- Regenerate after changing a function in schema.sql:
--     python -m backend.schema_check --emit-functions > backend/db/functions.sql
-- scripts/apply_migrations.sh re-applies this file at the end of every run (CREATE OR REPLACE is
-- idempotent), so a function body that drifted from schema.sql — a re-executed old migration, a
-- hand edit — is restored by the next run. GET /api/health reports the drift (stale_functions).

CREATE OR REPLACE FUNCTION samples_set_lonlat() RETURNS trigger AS $$
BEGIN
    IF NEW.location IS NULL THEN
        NEW.lon := NULL;
        NEW.lat := NULL;
    ELSE
        NEW.lon := ST_X(NEW.location::geometry);
        NEW.lat := ST_Y(NEW.location::geometry);
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION field_type_canonical(kind TEXT) RETURNS TEXT
LANGUAGE SQL IMMUTABLE PARALLEL SAFE AS $$
    SELECT CASE
        WHEN kind IN ('bool', 'boolean') THEN 'boolean'
        WHEN kind IN ('int', 'integer', 'float', 'number') THEN 'number'
        WHEN kind IN ('date', 'datetime') THEN 'datetime'
        WHEN kind IN ('array', 'list') THEN 'list'
        WHEN kind IN ('dict', 'object') THEN 'object'
        WHEN kind IN ('enum', 'string') THEN 'string'
        ELSE 'unknown'
    END
$$;

CREATE OR REPLACE FUNCTION normalize_dataset_snapshot(snapshot JSONB) RETURNS JSONB
LANGUAGE SQL IMMUTABLE PARALLEL SAFE AS $$
    SELECT CASE WHEN snapshot IS NULL THEN NULL ELSE
        (snapshot - 'fields' - 'field_registry_version') || jsonb_build_object('fields', COALESCE((
            SELECT jsonb_agg(jsonb_build_object(
                'field_name', field->>'field_name',
                'field_type', field_type_canonical(field->>'field_type'),
                'display_type', CASE WHEN field->>'field_type' = 'enum'
                    THEN COALESCE(field->>'display_type', 'enum') ELSE field->>'display_type' END,
                'overlay_config', field->'overlay_config',
                'origin', COALESCE(field->>'origin',
                    CASE WHEN field->>'field_type' = 'array' THEN 'native_array' ELSE 'metadata' END),
                'description', field->>'description',
                'unit', field->>'unit'
            ) ORDER BY field->>'field_name')
            FROM jsonb_array_elements(COALESCE(snapshot->'fields', '[]'::jsonb)) field
            WHERE COALESCE(field->>'origin', 'metadata') <> 'system'
              AND field->>'field_name' NOT IN ('tags', 'media_type', 'detections.label',
                'ground_truth.label', 'predictions.label', 'polygons.label', 'segmentation.labels',
                '__heatmap_fields__', '__mask_overlay_fields__', '__keypoint_fields__', '__classification_fields__')
        ), '[]'::jsonb)) END
$$;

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

CREATE OR REPLACE FUNCTION next_sample_ids(target_dataset INTEGER, after_id INTEGER, last_id INTEGER, how_many INTEGER)
RETURNS SETOF INTEGER LANGUAGE sql STABLE
SET enable_sort = off SET enable_incremental_sort = off AS $$
    SELECT id FROM samples
    WHERE ROW(dataset_id, id) > ROW(target_dataset, after_id) AND ROW(dataset_id, id) <= ROW(target_dataset, last_id)
    ORDER BY dataset_id, id LIMIT how_many
$$;

CREATE OR REPLACE FUNCTION samples_set_parent() RETURNS trigger AS $$
BEGIN
    NEW.parent_id := NULL;
    IF NEW.media_type = 'object' AND NEW.metadata->>'parent_id' ~ '^[0-9]{1,10}$' THEN
        SELECT CASE WHEN p.dataset_id = NEW.dataset_id AND p.media_type <> 'object' THEN p.id END
          INTO NEW.parent_id
          FROM samples p WHERE p.id = (NEW.metadata->>'parent_id')::bigint;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION samples_link_new_children() RETURNS trigger AS $$
DECLARE
    target INTEGER;
    waits BOOLEAN;
BEGIN
    FOR target IN SELECT DISTINCT dataset_id FROM parent_new_rows WHERE media_type <> 'object' LOOP
        EXECUTE $q$
            SELECT TRUE FROM samples
             WHERE dataset_id BETWEEN $1 AND $1 AND media_type = 'object' AND parent_id IS NULL
             ORDER BY dataset_id LIMIT 1$q$ INTO waits USING target;
        CONTINUE WHEN waits IS NULL;
        EXECUTE $q$
            UPDATE samples SET parent_id = CASE
                   WHEN pg_input_is_valid(ltrim(metadata->>'parent_id', '0'), 'integer')
                   THEN ltrim(metadata->>'parent_id', '0')::integer END
             WHERE COALESCE(parent_id, 0) = 0  -- parent_id IS NULL, as no index can answer it (an id is never 0)
               AND id = ANY (ARRAY(
                   SELECT named.id
                     FROM parent_new_rows image CROSS JOIN LATERAL (
                          SELECT o.id, o.dataset_id, o.parent_id FROM samples o
                           WHERE ltrim(o.metadata->>'parent_id', '0') = image.id::text AND o.media_type = 'object'
                          OFFSET 0) named
                    WHERE image.dataset_id = $1 AND image.media_type <> 'object'
                      AND named.dataset_id = $1 AND named.parent_id IS NULL))$q$ USING target;
    END LOOP;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION samples_relink_children() RETURNS trigger AS $$
BEGIN
    UPDATE samples SET parent_id = NULL WHERE parent_id = OLD.id AND (dataset_id = OLD.dataset_id) IS TRUE;
    IF NEW.media_type <> 'object' THEN
        UPDATE samples SET parent_id = NEW.id
         WHERE ltrim(metadata->>'parent_id', '0') = NEW.id::text AND media_type = 'object'
           AND (dataset_id = NEW.dataset_id) IS TRUE AND parent_id IS DISTINCT FROM NEW.id;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION link_objects(target_dataset INTEGER, only_unlinked BOOLEAN) RETURNS BIGINT
SET plan_cache_mode = force_custom_plan AS $$
DECLARE
    linked BIGINT;
BEGIN
    UPDATE samples o SET parent_id = (o.metadata->>'parent_id')::integer
     WHERE o.dataset_id = target_dataset AND o.media_type = 'object' AND (NOT only_unlinked OR o.parent_id IS NULL)
       AND o.parent_id IS DISTINCT FROM
           CASE WHEN o.metadata->>'parent_id' ~ '^[0-9]{1,10}$' THEN (o.metadata->>'parent_id')::bigint END
       AND (SELECT p.dataset_id = target_dataset AND p.media_type <> 'object' FROM samples p
             WHERE p.id = CASE WHEN o.metadata->>'parent_id' ~ '^[0-9]{1,10}$'
                               THEN (o.metadata->>'parent_id')::bigint END);
    GET DIAGNOSTICS linked = ROW_COUNT;
    RETURN linked;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION link_object_parents(target_dataset INTEGER) RETURNS BIGINT AS $$
BEGIN
    RETURN link_objects(target_dataset, FALSE);
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION create_embeddings_partition(p_schema TEXT, p_dataset_id INTEGER) RETURNS void
SET lock_timeout = '500ms' AS $$
DECLARE
    partition TEXT := format('%I.%I', p_schema, 'embeddings_d' || p_dataset_id);
BEGIN
    IF to_regclass(partition) IS NULL THEN
        EXECUTE format('CREATE TABLE %s (LIKE %I.embeddings)', partition, p_schema);
    ELSIF EXISTS (SELECT 1 FROM pg_inherits WHERE inhrelid = to_regclass(partition)) THEN
        RETURN;
    END IF;
    -- ATTACH locks the parent and the tables its foreign keys tie the partition to (samples, which it references;
    -- coordinates and pending rows, which reference it). They are taken first, in one order, each waiting in the
    -- queue (so writers that keep overlapping can't starve it) for at most lock_timeout, which is under
    -- deadlock_timeout. Whoever waits on a lock held here started waiting after this did, so this times out first in
    -- any cycle (a writer taking them in the other order, an index build on samples waiting for this transaction): it
    -- fails with lock_not_available, its transaction rolls back holding nothing, and the caller tries again.
    -- ONLY: ATTACH locks the parent alone, not its partitions. Without it the LOCK reaches every partition, and a
    -- vector index build on any dataset's partition refused every new dataset for as long as it ran.
    EXECUTE format('LOCK TABLE ONLY %I.embeddings IN SHARE UPDATE EXCLUSIVE MODE', p_schema);
    EXECUTE format('LOCK TABLE %1$I.samples, %1$I.embedding_coordinates, %1$I.embedding_projection_pending '
                   'IN SHARE ROW EXCLUSIVE MODE', p_schema);
    EXECUTE format('ALTER TABLE %I.embeddings ATTACH PARTITION %s FOR VALUES IN (%s)', p_schema, partition, p_dataset_id);
    -- A TRUNCATE of one partition fires only that partition's triggers, so each carries the follower guard (0019).
    EXECUTE format('CREATE OR REPLACE TRIGGER follower_truncate_guard BEFORE TRUNCATE ON %s '
                   'FOR EACH STATEMENT EXECUTE FUNCTION %I.refuse_followed_truncate()', partition, p_schema);
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION datasets_create_embeddings_partition() RETURNS trigger AS $$
BEGIN
    PERFORM create_embeddings_partition(TG_TABLE_SCHEMA, NEW.id);
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION embedding_coordinates_fill_dataset() RETURNS trigger AS $$
BEGIN
    SELECT dataset_id INTO NEW.dataset_id FROM samples WHERE id = NEW.sample_id;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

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

CREATE OR REPLACE FUNCTION embeddings_queue_projection() RETURNS trigger AS $$
DECLARE
    planning CONSTANT TEXT := current_setting('plan_cache_mode');
    changed_count INTEGER;
    changed RECORD;
    previous_vector vector;
BEGIN
    IF NULLIF(current_setting('fridge.deletion_dataset', TRUE), '') IS NOT NULL THEN
        RETURN NULL;
    END IF;
    SELECT count(*) INTO changed_count FROM (SELECT 1 FROM projection_new LIMIT 2) rows;
    IF changed_count = 0 THEN
        RETURN NULL;
    ELSIF changed_count = 1 THEN
        SELECT * INTO changed FROM projection_new;
        IF TG_OP = 'UPDATE' THEN
            SELECT vector INTO previous_vector FROM projection_old;
            IF changed.vector IS NOT DISTINCT FROM previous_vector THEN
                RETURN NULL;
            END IF;
            DELETE FROM embedding_coordinates
             WHERE sample_id = changed.sample_id AND field_name = changed.field_name;
            IF changed.vector IS NULL THEN
                DELETE FROM embedding_projection_pending
                 WHERE sample_id = changed.sample_id AND field_name = changed.field_name;
            END IF;
        END IF;
        IF changed.vector IS NOT NULL THEN
            PERFORM set_config('plan_cache_mode', 'force_custom_plan', TRUE);
            INSERT INTO embedding_projection_pending (sample_id, field_name, dataset_id)
            SELECT changed.sample_id, changed.field_name, s.dataset_id
              FROM samples s WHERE s.id = changed.sample_id
            ON CONFLICT DO NOTHING;
            PERFORM set_config('plan_cache_mode', planning, TRUE);
        END IF;
        RETURN NULL;
    END IF;
    PERFORM set_config('plan_cache_mode', 'force_custom_plan', TRUE);
    IF TG_OP = 'UPDATE' THEN
        EXECUTE $q$
            DELETE FROM embedding_coordinates c USING projection_new n, projection_old o
             WHERE n.id = o.id AND n.vector IS DISTINCT FROM o.vector
               AND c.sample_id = n.sample_id AND c.field_name = n.field_name$q$;
        EXECUTE $q$
            DELETE FROM embedding_projection_pending p USING projection_new n, projection_old o
             WHERE n.id = o.id AND n.vector IS DISTINCT FROM o.vector AND n.vector IS NULL
               AND p.sample_id = n.sample_id AND p.field_name = n.field_name$q$;
        EXECUTE $q$
            INSERT INTO embedding_projection_pending (sample_id, field_name, dataset_id)
            SELECT n.sample_id, n.field_name, s.dataset_id
              FROM projection_new n JOIN projection_old o ON o.id = n.id
              JOIN samples s ON s.id = n.sample_id
             WHERE n.vector IS NOT NULL AND n.vector IS DISTINCT FROM o.vector
            ON CONFLICT DO NOTHING$q$;
    ELSE
        EXECUTE $q$
            INSERT INTO embedding_projection_pending (sample_id, field_name, dataset_id)
            SELECT n.sample_id, n.field_name, s.dataset_id
              FROM projection_new n JOIN samples s ON s.id = n.sample_id
             WHERE n.vector IS NOT NULL
            ON CONFLICT DO NOTHING$q$;
    END IF;
    PERFORM set_config('plan_cache_mode', planning, TRUE);
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION embeddings_reject_legacy_coordinates() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'coordinates live in embedding_coordinates, not embeddings.x/y';
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION coordinates_skip_unchanged() RETURNS trigger AS $$
BEGIN
    IF NEW IS NOT DISTINCT FROM OLD THEN
        RETURN NULL;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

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

CREATE OR REPLACE FUNCTION coordinates_delete_viz_rank() RETURNS trigger AS $$
DECLARE
    deleted_dataset INTEGER;
BEGIN
    IF NULLIF(current_setting('fridge.deletion_dataset', TRUE), '') IS NOT NULL THEN
        RETURN NULL;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM coordinate_old) THEN
        RETURN NULL;
    END IF;
    -- Wait out a full rebuild of the same dataset (sorted, so writers cannot deadlock).
    PERFORM pg_advisory_xact_lock_shared(20261020, d.dataset_id)
       FROM (SELECT s.dataset_id FROM coordinate_old o JOIN samples s ON s.id = o.sample_id
             UNION SELECT r.dataset_id FROM coordinate_old o JOIN embedding_viz_rank r
                   ON r.sample_id = o.sample_id AND r.field_name = o.field_name ORDER BY 1) d;
    -- Statements that read embeddings run once per dataset with its id as a value, so each reads that dataset's
    -- partition only: a join on o.dataset_id plans and locks every partition (0021).
    FOR deleted_dataset IN SELECT DISTINCT dataset_id FROM coordinate_old ORDER BY 1 LOOP
        EXECUTE $q$
            UPDATE embedding_viz_meta m SET rank_stale = TRUE
              FROM coordinate_old o JOIN embeddings e
                ON e.dataset_id = $1 AND e.sample_id = o.sample_id AND e.field_name = o.field_name
              JOIN samples s ON s.id = o.sample_id
             WHERE o.dataset_id = $1 AND m.dataset_id = s.dataset_id AND m.field_name = o.field_name
               AND NOT m.rank_stale$q$ USING deleted_dataset;
    END LOOP;
    EXECUTE $q$
        DELETE FROM embedding_viz_rank r USING coordinate_old o
         WHERE r.sample_id = o.sample_id AND r.field_name = o.field_name$q$;
    -- Explicit clearing schedules re-projection; cascades cannot resurrect work
    -- because the embedding/sample no longer exists in this transaction.
    FOR deleted_dataset IN SELECT DISTINCT dataset_id FROM coordinate_old ORDER BY 1 LOOP
        EXECUTE $q$
            INSERT INTO embedding_projection_pending (sample_id, field_name, dataset_id)
            SELECT e.sample_id, e.field_name, s.dataset_id
              FROM coordinate_old o JOIN embeddings e
                ON e.dataset_id = $1 AND e.sample_id = o.sample_id AND e.field_name = o.field_name
              JOIN samples s ON s.id = e.sample_id
             WHERE o.dataset_id = $1 AND e.vector IS NOT NULL
            ON CONFLICT DO NOTHING$q$ USING deleted_dataset;
    END LOOP;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION viz_rank_count_inserted() RETURNS trigger AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM rank_new) THEN
        RETURN NULL;
    END IF;
    INSERT INTO embedding_viz_meta (dataset_id, field_name, total_points)
    SELECT dataset_id, field_name, COUNT(*) FROM rank_new GROUP BY 1, 2 ORDER BY 1, 2
    ON CONFLICT (dataset_id, field_name) DO UPDATE
       SET total_points = embedding_viz_meta.total_points + EXCLUDED.total_points, updated_at = now();
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION viz_rank_count_deleted() RETURNS trigger AS $$
BEGIN
    IF NULLIF(current_setting('fridge.deletion_dataset', TRUE), '') IS NOT NULL THEN
        RETURN NULL;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM rank_old) THEN
        RETURN NULL;
    END IF;
    EXECUTE $q$
        UPDATE embedding_viz_meta m
           SET total_points = GREATEST(0, m.total_points - c.n), updated_at = now()
          FROM (SELECT dataset_id, field_name, COUNT(*) AS n FROM rank_old GROUP BY 1, 2) c
         WHERE m.dataset_id = c.dataset_id AND m.field_name = c.field_name$q$;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION stamp_view_updated_at() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'INSERT' OR NEW.content IS DISTINCT FROM OLD.content THEN
        NEW.updated_at := clock_timestamp();
    ELSE
        NEW.updated_at := OLD.updated_at;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION mark_dataset_stats_stale()
RETURNS TRIGGER AS $$
DECLARE
    affected TEXT[];
    recorded TEXT[];
    covered BOOLEAN;
BEGIN
    IF TG_OP = 'DELETE' AND current_setting('fridge.deletion_dataset', TRUE) = OLD.dataset_id::text THEN
        RETURN NULL;
    END IF;
    IF TG_OP = 'TRUNCATE' THEN
        INSERT INTO dataset_stats_pending(dataset_id, block_id)
        SELECT id, -1 FROM datasets ON CONFLICT DO NOTHING;
        RETURN NULL;
    END IF;
    IF TG_OP <> 'DELETE' THEN
        SELECT field_names INTO recorded FROM dataset_stats_pending
        WHERE dataset_id=NEW.dataset_id AND block_id=NEW.id::bigint/4096 AND transaction_id=txid_current();
        IF FOUND THEN
            IF recorded IS NULL THEN
                covered := TRUE;
            ELSIF TG_OP = 'INSERT' THEN
                covered := COALESCE(NEW.metadata,'{}'::jsonb)-recorded = '{}'::jsonb
                    AND ARRAY['tags','media_type'] <@ recorded;
            ELSE
                covered := (COALESCE(OLD.metadata,'{}'::jsonb)-recorded)
                        IS NOT DISTINCT FROM (COALESCE(NEW.metadata,'{}'::jsonb)-recorded)
                    AND (OLD.tags IS NOT DISTINCT FROM NEW.tags OR 'tags'=ANY(recorded))
                    AND (OLD.media_type IS NOT DISTINCT FROM NEW.media_type OR 'media_type'=ANY(recorded))
                    -- A mirror's own fields (0022): a change to them is recorded below, never assumed covered.
                    AND OLD.local_metadata IS NOT DISTINCT FROM NEW.local_metadata
                    AND OLD.local_tags IS NOT DISTINCT FROM NEW.local_tags;
            END IF;
            IF covered AND (TG_OP = 'INSERT' OR (OLD.dataset_id,OLD.id::bigint/4096)
                IS NOT DISTINCT FROM (NEW.dataset_id,NEW.id::bigint/4096)) THEN
                RETURN NULL;
            END IF;
        END IF;
        affected := ARRAY(SELECT field_name FROM dataset_fields
                          WHERE dataset_id = NEW.dataset_id AND origin = 'native_array');
        IF TG_OP = 'INSERT' THEN
            affected := affected || ARRAY(SELECT jsonb_object_keys(NEW.metadata)) || ARRAY['tags', 'media_type'];
        ELSE
            IF OLD.metadata IS DISTINCT FROM NEW.metadata THEN
                affected := affected || ARRAY(
                    SELECT key FROM jsonb_object_keys(
                        COALESCE(OLD.metadata,'{}'::jsonb) || COALESCE(NEW.metadata,'{}'::jsonb)) key
                    WHERE OLD.metadata->key IS DISTINCT FROM NEW.metadata->key);
            END IF;
            IF OLD.local_metadata IS DISTINCT FROM NEW.local_metadata THEN
                affected := affected || ARRAY(
                    SELECT '@local.' || key FROM jsonb_object_keys(OLD.local_metadata || NEW.local_metadata) key
                    WHERE OLD.local_metadata->key IS DISTINCT FROM NEW.local_metadata->key);
            END IF;
            IF OLD.local_tags IS DISTINCT FROM NEW.local_tags THEN affected := affected || ARRAY['@local.tags']; END IF;
            IF OLD.tags IS DISTINCT FROM NEW.tags THEN affected := affected || ARRAY['tags']; END IF;
            IF OLD.media_type IS DISTINCT FROM NEW.media_type THEN affected := affected || ARRAY['media_type']; END IF;
        END IF;
        PERFORM sample_block_changed(NEW.dataset_id, NEW.id::bigint / 4096);
        PERFORM record_stats_work(NEW.dataset_id, NEW.id::bigint / 4096, affected);
    END IF;
    IF TG_OP = 'DELETE' OR (TG_OP = 'UPDATE' AND
        (OLD.dataset_id, OLD.id::bigint / 4096) IS DISTINCT FROM (NEW.dataset_id, NEW.id::bigint / 4096)) THEN
        IF EXISTS (SELECT 1 FROM datasets WHERE id = OLD.dataset_id) THEN
            PERFORM sample_block_changed(OLD.dataset_id, OLD.id::bigint / 4096);
            PERFORM record_stats_work(OLD.dataset_id, OLD.id::bigint / 4096, NULL);
        END IF;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION refresh_stale_datasets_stats()
RETURNS TABLE(dataset_id INTEGER, fields_updated INTEGER, error TEXT) AS $$
BEGIN
    RAISE EXCEPTION 'Statistics now run as durable jobs. Use POST /api/datasets/{id}/refresh-stats or the SDK.'
        USING ERRCODE = '0A000';
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION refresh_dup_secondary(p_dataset_id INTEGER, p_config TEXT)
RETURNS INTEGER AS $$
DECLARE v_n INTEGER;
BEGIN
    DELETE FROM sample_dup_secondary
     WHERE dataset_id = p_dataset_id AND hash_config = p_config;

    IF p_config = '_all' THEN
        -- A sample is a secondary iff another sample with a smaller id has the identical
        -- set of hashes (combined across all fields).
        INSERT INTO sample_dup_secondary (dataset_id, hash_config, sample_id)
        SELECT p_dataset_id, '_all', sample_id FROM (
            SELECT sample_id,
                   ROW_NUMBER() OVER (PARTITION BY combined_hash ORDER BY sample_id) AS rn
            FROM (
                SELECT h.sample_id,
                       string_agg(h.field_name || ':' || h.hash_hex, ',' ORDER BY h.field_name) AS combined_hash
                FROM sample_hashes h JOIN samples s ON h.sample_id = s.id
                WHERE s.dataset_id = p_dataset_id
                GROUP BY h.sample_id
            ) per_sample
        ) t WHERE rn > 1;
    ELSIF p_config = '_any' THEN
        -- Secondary iff a smaller-id sample shares its hash on ANY field (OR / union of
        -- the per-field secondaries): a sample that is a non-representative under any one
        -- hash is hidden. (Simple union, not transitive connected-components — it won't
        -- merge images that don't directly share a hash, which is the safer behavior.)
        INSERT INTO sample_dup_secondary (dataset_id, hash_config, sample_id)
        SELECT DISTINCT p_dataset_id, '_any', sample_id FROM (
            SELECT h.sample_id,
                   ROW_NUMBER() OVER (PARTITION BY h.field_name, h.hash_hex ORDER BY h.sample_id) AS rn
            FROM sample_hashes h JOIN samples s ON h.sample_id = s.id
            WHERE s.dataset_id = p_dataset_id
        ) t WHERE rn > 1;
    ELSE
        -- Secondary iff a smaller-id sample shares this exact hash for the field.
        INSERT INTO sample_dup_secondary (dataset_id, hash_config, sample_id)
        SELECT p_dataset_id, p_config, sample_id FROM (
            SELECT h.sample_id,
                   ROW_NUMBER() OVER (PARTITION BY h.hash_hex ORDER BY h.sample_id) AS rn
            FROM sample_hashes h JOIN samples s ON h.sample_id = s.id
            WHERE s.dataset_id = p_dataset_id AND h.field_name = p_config
        ) t WHERE rn > 1;
    END IF;

    GET DIAGNOSTICS v_n = ROW_COUNT;
    RETURN v_n;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION require_concept_scores(target_concepts INTEGER[])
RETURNS BOOLEAN AS $$
DECLARE
    concept_name TEXT;
    missing INTEGER;
BEGIN
    SELECT wanted INTO missing FROM unnest(target_concepts) AS wanted
    WHERE NOT EXISTS (SELECT 1 FROM embedding_concepts WHERE id = wanted) ORDER BY wanted LIMIT 1;
    IF FOUND THEN
        RAISE EXCEPTION 'Concept % doesn''t exist; it may have been deleted', missing USING ERRCODE = '22023';
    END IF;
    SELECT name INTO concept_name FROM embedding_concepts
    WHERE id = ANY(target_concepts) AND NOT scores_ready ORDER BY id LIMIT 1;
    IF FOUND THEN
        RAISE EXCEPTION 'Concept "%" is being rescored; use it again when its scoring job finishes', concept_name
            USING ERRCODE = '55000';
    END IF;
    RETURN TRUE;
END;
$$ LANGUAGE plpgsql STABLE PARALLEL SAFE;

CREATE OR REPLACE FUNCTION require_dataset_concepts(target_concepts INTEGER[], target_dataset INTEGER)
RETURNS BOOLEAN AS $$
DECLARE
    missing INTEGER;
BEGIN
    SELECT wanted INTO missing FROM unnest(target_concepts) AS wanted
    WHERE NOT EXISTS (SELECT 1 FROM embedding_concepts WHERE id = wanted AND dataset_id = target_dataset)
    ORDER BY wanted LIMIT 1;
    IF FOUND THEN
        RAISE EXCEPTION 'Concept % doesn''t exist in this dataset; it may have been deleted', missing
            USING ERRCODE = '22023';
    END IF;
    RETURN TRUE;
END;
$$ LANGUAGE plpgsql STABLE PARALLEL SAFE;

CREATE OR REPLACE FUNCTION concept_score_value(
    producer_kind TEXT, embedding VECTOR, weight VECTOR, bias DOUBLE PRECISION
) RETURNS REAL AS $$
    SELECT CASE WHEN producer_kind = 'probe'
        THEN (1.0 / (1.0 + exp(-GREATEST(-30, LEAST(30, -(embedding <#> weight) + bias)))))::real
        ELSE (1.0 - (embedding <=> weight) / 2.0)::real END;
$$ LANGUAGE sql IMMUTABLE STRICT;

CREATE OR REPLACE FUNCTION mark_concept_definition_changed()
RETURNS TRIGGER AS $$
BEGIN
    IF (NEW.dataset_id, NEW.embedding_field, NEW.kind, NEW.weight, NEW.bias)
        IS DISTINCT FROM (OLD.dataset_id, OLD.embedding_field, OLD.kind, OLD.weight, OLD.bias) THEN
        NEW.score_revision := OLD.score_revision + 1;
        NEW.score_initialized := FALSE;
        NEW.score_definition_transaction := txid_current();
    END IF;
    IF NEW.auto_rescore IS DISTINCT FROM OLD.auto_rescore THEN
        NEW.score_revision := OLD.score_revision + 1;
        NEW.score_initialized := FALSE;
        DELETE FROM concept_score_pending WHERE concept_id = OLD.id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION record_concept_score_work()
RETURNS TRIGGER AS $$
DECLARE
    changed_count INTEGER;
BEGIN
    IF TG_OP = 'DELETE' AND NULLIF(current_setting('fridge.deletion_dataset', TRUE), '') IS NOT NULL THEN
        RETURN NULL;
    END IF;
    IF TG_OP = 'INSERT' THEN
        SELECT count(*) INTO changed_count FROM (SELECT 1 FROM inserted_embeddings LIMIT 2) changed;
        IF changed_count = 0 THEN
            RETURN NULL;
        ELSIF changed_count = 1 THEN
            INSERT INTO concept_embedding_pending(dataset_id,field_name,block_id)
            SELECT DISTINCT sample.dataset_id,changed.field_name,changed.sample_id::bigint / 1024
            FROM inserted_embeddings changed JOIN samples sample ON sample.id=changed.sample_id
            ON CONFLICT DO NOTHING;
        ELSE
            EXECUTE $q$
                INSERT INTO concept_embedding_pending(dataset_id,field_name,block_id)
                SELECT DISTINCT sample.dataset_id,changed.field_name,changed.sample_id::bigint / 1024
                FROM inserted_embeddings changed JOIN samples sample ON sample.id=changed.sample_id
                ON CONFLICT DO NOTHING$q$;
        END IF;
    ELSE
        SELECT count(*) INTO changed_count FROM (SELECT 1 FROM deleted_embeddings LIMIT 2) changed;
        IF changed_count = 0 THEN
            RETURN NULL;
        ELSIF changed_count = 1 THEN
            INSERT INTO concept_embedding_pending(dataset_id,field_name,block_id)
            SELECT DISTINCT sample.dataset_id,changed.field_name,changed.sample_id::bigint / 1024
            FROM deleted_embeddings changed JOIN samples sample ON sample.id=changed.sample_id
            ON CONFLICT DO NOTHING;
        ELSE
            EXECUTE $q$
                INSERT INTO concept_embedding_pending(dataset_id,field_name,block_id)
                SELECT DISTINCT sample.dataset_id,changed.field_name,changed.sample_id::bigint / 1024
                FROM deleted_embeddings changed JOIN samples sample ON sample.id=changed.sample_id
                ON CONFLICT DO NOTHING$q$;
        END IF;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION record_concept_score_update()
RETURNS TRIGGER AS $$
BEGIN
    IF (OLD.sample_id,OLD.field_name,OLD.vector) IS DISTINCT FROM (NEW.sample_id,NEW.field_name,NEW.vector) THEN
        INSERT INTO concept_embedding_pending(dataset_id,field_name,block_id)
        SELECT DISTINCT sample.dataset_id,changed.field_name,changed.sample_id::bigint / 1024
        FROM (VALUES (OLD.sample_id,OLD.field_name),(NEW.sample_id,NEW.field_name)) changed(sample_id,field_name)
        JOIN samples sample ON sample.id=changed.sample_id
        ON CONFLICT DO NOTHING;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION remove_concept_score_work()
RETURNS TRIGGER AS $$
BEGIN
    DELETE FROM concept_score_pending WHERE concept_id=OLD.id;
    DELETE FROM concept_score_count_deltas WHERE concept_id=OLD.id;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION record_concept_score_counts()
RETURNS TRIGGER AS $$
BEGIN
    IF TG_OP = 'DELETE' AND NULLIF(current_setting('fridge.deletion_dataset', TRUE), '') IS NOT NULL THEN
        RETURN NULL;
    END IF;
    IF TG_OP = 'INSERT' THEN
        INSERT INTO concept_score_count_deltas(concept_id, delta)
        SELECT inserted.concept_id, count(*) FROM inserted_scores inserted
        JOIN embedding_concepts concept ON concept.id = inserted.concept_id
        GROUP BY inserted.concept_id
        ON CONFLICT (concept_id, transaction_id) DO UPDATE
        SET delta = concept_score_count_deltas.delta + EXCLUDED.delta;
    ELSE
        INSERT INTO concept_score_count_deltas(concept_id, delta)
        SELECT deleted.concept_id, -count(*) FROM deleted_scores deleted
        JOIN embedding_concepts concept ON concept.id = deleted.concept_id
        GROUP BY deleted.concept_id
        ON CONFLICT (concept_id, transaction_id) DO UPDATE
        SET delta = concept_score_count_deltas.delta + EXCLUDED.delta;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION invalidate_concept_scores()
RETURNS TRIGGER AS $$
BEGIN
    UPDATE embedding_concepts SET score_initialized = FALSE, score_revision = score_revision + 1;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION settle_concept_score_count(target_concept INTEGER)
RETURNS VOID AS $$
    WITH claimed AS MATERIALIZED (
        SELECT ctid AS row_tid FROM concept_score_count_deltas WHERE concept_id = target_concept
        ORDER BY transaction_id LIMIT 1000 FOR UPDATE
    ), consumed AS (
        DELETE FROM concept_score_count_deltas WHERE ctid = ANY(ARRAY(SELECT row_tid FROM claimed))
        RETURNING delta
    )
    UPDATE embedding_concepts
    SET scored_count = scored_count + (SELECT COALESCE(sum(delta), 0) FROM consumed),
        updated_at = now()
    WHERE id = target_concept AND EXISTS (SELECT 1 FROM consumed);
$$ LANGUAGE sql;

CREATE OR REPLACE FUNCTION score_concept(p_concept_id INTEGER, p_full BOOLEAN DEFAULT TRUE)
RETURNS INTEGER AS $$
DECLARE
    definition embedding_concepts%ROWTYPE;
    observed_snapshot TEXT;
    target_ids INTEGER[];
    new_watermark BIGINT;
    scored INTEGER := 0;
BEGIN
    SELECT * INTO definition FROM embedding_concepts WHERE id = p_concept_id FOR NO KEY UPDATE;
    IF NOT FOUND THEN
        RETURN 0;
    END IF;
    observed_snapshot := txid_current_snapshot()::text;
    EXECUTE $q$SELECT embedding.id FROM embeddings embedding
        JOIN samples sample ON sample.dataset_id=embedding.dataset_id AND sample.id=embedding.sample_id
        WHERE embedding.dataset_id=$3 AND embedding.id>$1 AND embedding.field_name=$2
        ORDER BY embedding.id DESC LIMIT 1$q$
    INTO new_watermark USING definition.last_scored_embedding_id,
        definition.embedding_field,definition.dataset_id;
    UPDATE embedding_concepts SET score_revision = score_revision + 1 WHERE id = p_concept_id;
    IF p_full OR (definition.auto_rescore AND NOT definition.score_initialized) THEN
        DELETE FROM embedding_concept_scores WHERE concept_id = p_concept_id;
        INSERT INTO embedding_concept_scores(concept_id, sample_id, score)
        SELECT p_concept_id, embedding.sample_id,
               concept_score_value(definition.kind, embedding.vector, definition.weight::vector, definition.bias)
        FROM embeddings embedding
        JOIN samples sample ON sample.dataset_id = embedding.dataset_id AND sample.id = embedding.sample_id
        WHERE embedding.dataset_id = definition.dataset_id
          AND embedding.field_name = definition.embedding_field AND embedding.vector IS NOT NULL;
        GET DIAGNOSTICS scored = ROW_COUNT;
        UPDATE embedding_concepts SET scored_count = scored,
            score_initialized = definition.score_definition_transaction <> txid_current(), updated_at = now()
        WHERE id = p_concept_id;
        DELETE FROM concept_score_count_deltas WHERE concept_id = p_concept_id;
    ELSE
        IF NOT definition.auto_rescore THEN
            -- "Score new" on a manual concept keeps the indexed append-only contract.
            -- Replan with the current watermark rather than caching a broad ID-range plan.
            EXECUTE $q$SELECT array_agg(embedding.sample_id)
                FROM embeddings embedding
                JOIN samples sample ON sample.dataset_id=embedding.dataset_id AND sample.id=embedding.sample_id
                WHERE embedding.dataset_id=$3 AND embedding.id>$1 AND embedding.id<=$4
                  AND embedding.field_name=$2$q$
            INTO target_ids USING definition.last_scored_embedding_id,
                definition.embedding_field,definition.dataset_id,new_watermark;
        ELSE
            SELECT array_agg(DISTINCT sample.id ORDER BY sample.id) INTO target_ids
            FROM (
                SELECT block_id FROM concept_score_pending WHERE concept_id=p_concept_id
                  AND (transaction_id=txid_current()
                       OR txid_visible_in_snapshot(transaction_id,observed_snapshot::txid_snapshot))
                UNION
                SELECT block_id FROM concept_embedding_pending
                WHERE dataset_id=definition.dataset_id AND field_name=definition.embedding_field
                  AND (transaction_id=txid_current()
                       OR txid_visible_in_snapshot(transaction_id,observed_snapshot::txid_snapshot))
                  AND (definition.score_manual_snapshot IS NULL OR transaction_id=txid_current() OR (
                      transaction_id>=txid_snapshot_xmin(definition.score_manual_snapshot::txid_snapshot)
                      AND transaction_id<>definition.score_manual_transaction
                      AND NOT txid_visible_in_snapshot(transaction_id,definition.score_manual_snapshot::txid_snapshot)))
            ) blocks
            JOIN samples sample ON sample.dataset_id=definition.dataset_id
              AND sample.id>=blocks.block_id*1024 AND sample.id<(blocks.block_id+1)*1024;
        END IF;
        INSERT INTO embedding_concept_scores(concept_id, sample_id, score)
        SELECT p_concept_id, embedding.sample_id,
               concept_score_value(definition.kind, embedding.vector, definition.weight::vector, definition.bias)
        FROM unnest(target_ids) target(sample_id)
        JOIN samples sample ON sample.id = target.sample_id AND sample.dataset_id = definition.dataset_id
        JOIN embeddings embedding ON embedding.dataset_id = definition.dataset_id
          AND embedding.sample_id = target.sample_id
          AND embedding.field_name = definition.embedding_field AND embedding.vector IS NOT NULL
        ON CONFLICT (concept_id, sample_id) DO UPDATE SET score = EXCLUDED.score
        WHERE embedding_concept_scores.score IS DISTINCT FROM EXCLUDED.score;
        GET DIAGNOSTICS scored = ROW_COUNT;
        DELETE FROM embedding_concept_scores existing
        WHERE existing.concept_id = p_concept_id AND existing.sample_id = ANY(target_ids)
          AND NOT EXISTS (
              SELECT 1 FROM embeddings embedding
              JOIN samples sample ON sample.dataset_id = embedding.dataset_id AND sample.id = embedding.sample_id
              WHERE embedding.dataset_id = definition.dataset_id AND embedding.sample_id = existing.sample_id
                AND sample.id = existing.sample_id AND sample.dataset_id = definition.dataset_id
                AND embedding.field_name = definition.embedding_field AND embedding.vector IS NOT NULL
          );
        LOOP
            PERFORM settle_concept_score_count(p_concept_id);
            EXIT WHEN NOT EXISTS (
                SELECT 1 FROM concept_score_count_deltas WHERE concept_id = p_concept_id
                  AND (transaction_id = txid_current()
                       OR txid_visible_in_snapshot(transaction_id, observed_snapshot::txid_snapshot))
            );
        END LOOP;
    END IF;
    DELETE FROM concept_score_pending WHERE concept_id = p_concept_id
      AND (transaction_id = txid_current()
           OR txid_visible_in_snapshot(transaction_id, observed_snapshot::txid_snapshot));
    UPDATE embedding_concepts SET score_manual_snapshot=observed_snapshot,
        score_manual_transaction=txid_current(),
        last_scored_embedding_id=COALESCE(new_watermark,definition.last_scored_embedding_id)
    WHERE id=p_concept_id;
    RETURN scored;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION ensure_single_default_storage()
RETURNS TRIGGER AS $$
BEGIN
    IF NEW.is_default = true THEN
        UPDATE storage_configs SET is_default = false WHERE id != NEW.id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION storage_configs_touch_updated_at()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at := clock_timestamp();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION initialize_job_controls()
RETURNS TRIGGER AS $$
BEGIN
    INSERT INTO job_controls(job_id) VALUES (NEW.id) ON CONFLICT DO NOTHING;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION dispatch_concept_score_work(
    batch_size INTEGER, target_dataset INTEGER,
    target_field TEXT DEFAULT NULL, observed_snapshot TEXT DEFAULT NULL
) RETURNS BIGINT AS $$
    WITH claimed AS MATERIALIZED (
        SELECT ctid AS row_tid,* FROM concept_embedding_pending
        WHERE dataset_id = target_dataset
          AND (target_field IS NULL OR field_name = target_field)
          AND (observed_snapshot IS NULL OR transaction_id = txid_current()
               OR txid_visible_in_snapshot(transaction_id, observed_snapshot::txid_snapshot))
        ORDER BY transaction_id,field_name,block_id
        LIMIT batch_size FOR UPDATE SKIP LOCKED
    ), delivered AS (
        INSERT INTO concept_score_pending(concept_id,block_id,transaction_id)
        SELECT concept.id,claimed.block_id,claimed.transaction_id FROM claimed
        JOIN embedding_concepts concept ON concept.dataset_id = claimed.dataset_id
          AND concept.embedding_field = claimed.field_name AND concept.auto_rescore
        WHERE NOT EXISTS (
            SELECT 1 FROM jobs
            WHERE kind='concept_scoring' AND args->>'concept_id'=concept.id::text AND state='failed'
              AND barrier->>'score_revision'=concept.score_revision::text
              AND error->>'type' IN ('DataError','DataException','ValueError')
        )
        ON CONFLICT DO NOTHING RETURNING concept_id
    ), removed AS (
        DELETE FROM concept_embedding_pending
        WHERE ctid = ANY(ARRAY(SELECT row_tid FROM claimed))
        RETURNING block_id
    )
    SELECT count(*) FROM removed;
$$ LANGUAGE sql;

CREATE OR REPLACE FUNCTION record_stats_work(target_dataset INTEGER, target_block BIGINT, names TEXT[])
RETURNS VOID AS $$
BEGIN
    IF current_setting('fridge.deletion_dataset', TRUE) = target_dataset::text THEN
        RETURN;
    END IF;
    INSERT INTO dataset_stats_pending(dataset_id, block_id, field_names)
    VALUES (target_dataset, target_block, names)
    ON CONFLICT (dataset_id, block_id, transaction_id) DO UPDATE
    SET field_names = CASE
        WHEN dataset_stats_pending.field_names IS NULL OR EXCLUDED.field_names IS NULL THEN NULL
        ELSE ARRAY(SELECT DISTINCT unnest(dataset_stats_pending.field_names || EXCLUDED.field_names) ORDER BY 1)
    END
    WHERE dataset_stats_pending.field_names IS NOT NULL
      AND (EXCLUDED.field_names IS NULL OR NOT EXCLUDED.field_names <@ dataset_stats_pending.field_names);
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION mark_field_stats_stale()
RETURNS TRIGGER AS $$
DECLARE
    target_dataset INTEGER;
    target_field TEXT;
BEGIN
    target_dataset := CASE WHEN TG_OP = 'DELETE' THEN OLD.dataset_id ELSE NEW.dataset_id END;
    -- Bulk field jobs visit every captured block; definition changes need no full rebuild.
    IF current_setting('fridge.bulk_dataset', TRUE) = target_dataset::text THEN
        RETURN NULL;
    END IF;
    -- (0035) A built-in field's row (origin 'system') holds only what is written about it: nothing to measure. A field
    -- that becomes one (a mirror's private flag kept once its primary removed the field) goes as if deleted.
    IF COALESCE(CASE WHEN TG_OP <> 'INSERT' THEN OLD.origin END, 'system') = 'system'
       AND COALESCE(CASE WHEN TG_OP <> 'DELETE' THEN NEW.origin END, 'system') = 'system' THEN
        RETURN NULL;
    END IF;
    IF TG_OP = 'INSERT' AND NEW.origin = 'metadata' AND EXISTS (
        SELECT 1 FROM dataset_stats_pending WHERE dataset_id = NEW.dataset_id
          AND transaction_id = txid_current() AND block_id >= 0
          AND (field_names IS NULL OR field_names && ARRAY[NEW.field_name, NEW.field_name || '.label',
                                                           NEW.field_name || '.labels'])
    ) AND NOT EXISTS (
        SELECT 1 FROM dataset_block_field_stats WHERE dataset_id = NEW.dataset_id
          AND field_name IN (NEW.field_name, NEW.field_name || '.label', NEW.field_name || '.labels')
    ) THEN
        RETURN NULL;
    END IF;
    IF TG_OP = 'UPDATE' AND (OLD.dataset_id, OLD.field_name, OLD.field_type, OLD.origin)
        IS NOT DISTINCT FROM (NEW.dataset_id, NEW.field_name, NEW.field_type, NEW.origin) THEN
        RETURN NULL;
    END IF;
    target_dataset := CASE WHEN TG_OP = 'DELETE' THEN OLD.dataset_id ELSE NEW.dataset_id END;
    target_field := CASE WHEN TG_OP = 'DELETE' THEN OLD.field_name ELSE NEW.field_name END;
    IF EXISTS (SELECT 1 FROM datasets WHERE id = target_dataset) THEN
        PERFORM record_stats_work(target_dataset, -1, ARRAY[target_field]);
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION mark_full_stats_request()
RETURNS TRIGGER AS $$
BEGIN
    IF NEW.stats_full_requests IS DISTINCT FROM OLD.stats_full_requests THEN
        PERFORM record_stats_work(NEW.id, -1, NULL);
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION metadata_instant_v1(value TEXT) RETURNS TIMESTAMPTZ
LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE AS $$
DECLARE
    zone_at INT;                    -- the offset's sign, counted from the 17th character, or 0
    clock pg_catalog.text;          -- hh:mm[:ss[.fraction]], or '' for a date alone
    zone pg_catalog.text := '';     -- the offset without its colon (+hh or +hhmm, or -), or ''
    y INT;
    mo INT;
    d INT;
    last_day INT;
    oh INT;
    om INT;
BEGIN
    -- YYYY-MM-DD, then optionally T or a space, hh:mm, :ss, .fraction, and Z, +hh, +hhmm or +hh:mm (or -), with
    -- month 01-12, day 01-31, hour 00-23, minute and second 00-59 and an offset up to 15:59.
    IF value OPERATOR(pg_catalog.!~) '^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])([T ]([01][0-9]|2[0-3]):[0-5][0-9](:[0-5][0-9](\.[0-9]+)?)?(Z|[+-](0[0-9]|1[0-5])(:?[0-5][0-9])?)?)?$' THEN
        RETURN NULL;
    END IF;
    y := pg_catalog.substr(value, 1, 4)::INT;
    mo := pg_catalog.substr(value, 6, 2)::INT;
    d := pg_catalog.substr(value, 9, 2)::INT;
    -- No year 0000, and no day past the end of its month (Gregorian leap years).
    last_day := CASE
        WHEN mo OPERATOR(pg_catalog.=) 2 THEN
            CASE WHEN (y OPERATOR(pg_catalog.%) 4) OPERATOR(pg_catalog.=) 0
                      AND ((y OPERATOR(pg_catalog.%) 100) OPERATOR(pg_catalog.<>) 0
                           OR (y OPERATOR(pg_catalog.%) 400) OPERATOR(pg_catalog.=) 0)
                 THEN 29 ELSE 28 END
        WHEN mo OPERATOR(pg_catalog.=) ANY (ARRAY[4, 6, 9, 11]) THEN 30
        ELSE 31
    END;
    IF y OPERATOR(pg_catalog.=) 0 OR d OPERATOR(pg_catalog.>) last_day THEN
        RETURN NULL;
    END IF;
    -- The grammar allows one sign after the minutes: the offset's.
    zone_at := pg_catalog.strpos(pg_catalog.translate(pg_catalog.substr(value, 17), '-', '+'), '+');
    IF zone_at OPERATOR(pg_catalog.>) 0 THEN
        clock := pg_catalog.substr(value, 12, zone_at OPERATOR(pg_catalog.+) 4);
        zone := pg_catalog.translate(pg_catalog.substr(value, zone_at OPERATOR(pg_catalog.+) 16), ':', '');
    ELSE
        clock := pg_catalog.substr(pg_catalog.rtrim(value, 'Z'), 12);
    END IF;
    -- A part that isn't written is zero.
    oh := pg_catalog.rpad(pg_catalog.substr(zone, 2, 2), 2, '0')::INT;
    om := pg_catalog.rpad(pg_catalog.substr(zone, 4, 2), 2, '0')::INT;
    IF pg_catalog.substr(zone, 1, 1) OPERATOR(pg_catalog.=) '-' THEN
        oh := OPERATOR(pg_catalog.-) oh;
        om := OPERATOR(pg_catalog.-) om;
    END IF;
    -- The wall-clock time, plus the fraction as whole microseconds, read at the offset (ISO sign: +02:00 is east).
    RETURN pg_catalog.timezone(
        pg_catalog.make_interval(hours => oh, mins => om),
        pg_catalog.make_timestamp(
            y,
            mo,
            d,
            pg_catalog.rpad(pg_catalog.substr(clock, 1, 2), 2, '0')::INT,
            pg_catalog.rpad(pg_catalog.substr(clock, 4, 2), 2, '0')::INT,
            pg_catalog.rpad(pg_catalog.substr(clock, 7, 2), 2, '0')::INT
        ) OPERATOR(pg_catalog.+) (
            pg_catalog.rpad(pg_catalog.substr(clock, 10, 6), 6, '0')::INT OPERATOR(pg_catalog.*) INTERVAL '1 microsecond'
        )
    );
END;
$$;

CREATE OR REPLACE FUNCTION stats_datetime(value TEXT)
RETURNS TIMESTAMPTZ AS $$
    SELECT metadata_instant_v1(value);
$$ LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE;

CREATE OR REPLACE FUNCTION record_duplicate_hash_work()
RETURNS TRIGGER AS $$
DECLARE
    changed_count INTEGER;
BEGIN
    IF TG_OP = 'DELETE' AND NULLIF(current_setting('fridge.deletion_dataset', TRUE), '') IS NOT NULL THEN
        RETURN NULL;
    END IF;
    IF TG_OP = 'INSERT' THEN
        SELECT count(*) INTO changed_count FROM (SELECT 1 FROM inserted_hashes LIMIT 2) changed;
        IF changed_count = 0 THEN
            RETURN NULL;
        ELSIF changed_count = 1 THEN
            INSERT INTO duplicate_pending(dataset_id,block_id)
            SELECT s.dataset_id,h.sample_id::bigint/1024
            FROM inserted_hashes h JOIN samples s ON s.id=h.sample_id ON CONFLICT DO NOTHING;
        ELSE
            EXECUTE $q$INSERT INTO duplicate_pending(dataset_id,block_id)
                SELECT DISTINCT s.dataset_id,h.sample_id::bigint/1024
                FROM inserted_hashes h JOIN samples s ON s.id=h.sample_id
                ON CONFLICT DO NOTHING$q$;
        END IF;
    ELSIF TG_OP = 'DELETE' THEN
        SELECT count(*) INTO changed_count FROM (SELECT 1 FROM deleted_hashes LIMIT 2) changed;
        IF changed_count = 0 THEN
            RETURN NULL;
        ELSIF changed_count = 1 THEN
            INSERT INTO duplicate_pending(dataset_id,block_id)
            SELECT s.dataset_id,h.sample_id::bigint/1024
            FROM deleted_hashes h JOIN samples s ON s.id=h.sample_id ON CONFLICT DO NOTHING;
        ELSE
            EXECUTE $q$INSERT INTO duplicate_pending(dataset_id,block_id)
                SELECT DISTINCT s.dataset_id,h.sample_id::bigint/1024
                FROM deleted_hashes h JOIN samples s ON s.id=h.sample_id
                ON CONFLICT DO NOTHING$q$;
        END IF;
    ELSE
        SELECT count(*) INTO changed_count FROM (SELECT 1 FROM inserted_hashes LIMIT 2) changed;
        IF changed_count = 0 THEN
            RETURN NULL;
        ELSIF changed_count = 1 THEN
            IF EXISTS (SELECT 1 FROM inserted_hashes n,deleted_hashes o
                       WHERE (n.sample_id,n.field_name,n.hash_hex)
                           IS DISTINCT FROM (o.sample_id,o.field_name,o.hash_hex)) THEN
                INSERT INTO duplicate_pending(dataset_id,block_id)
                SELECT DISTINCT s.dataset_id,h.sample_id::bigint/1024 FROM (
                    SELECT sample_id FROM deleted_hashes UNION SELECT sample_id FROM inserted_hashes
                ) h JOIN samples s ON s.id=h.sample_id ON CONFLICT DO NOTHING;
            END IF;
        ELSE
            EXECUTE $q$INSERT INTO duplicate_pending(dataset_id,block_id)
                SELECT DISTINCT s.dataset_id,h.sample_id::bigint/1024 FROM (
                    (SELECT sample_id,field_name,hash_hex FROM deleted_hashes
                     EXCEPT SELECT sample_id,field_name,hash_hex FROM inserted_hashes)
                    UNION
                    (SELECT sample_id,field_name,hash_hex FROM inserted_hashes
                     EXCEPT SELECT sample_id,field_name,hash_hex FROM deleted_hashes)
                ) h JOIN samples s ON s.id=h.sample_id ON CONFLICT DO NOTHING$q$;
        END IF;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION record_duplicate_sample_work()
RETURNS TRIGGER AS $$
BEGIN
    IF TG_OP = 'DELETE' AND NULLIF(current_setting('fridge.deletion_dataset', TRUE), '') IS NOT NULL THEN
        RETURN NULL;
    END IF;
    IF TG_OP = 'DELETE' THEN
        EXECUTE $q$INSERT INTO duplicate_pending(dataset_id,block_id)
            SELECT DISTINCT s.dataset_id,s.id::bigint/1024
            FROM deleted_samples s JOIN datasets d ON d.id=s.dataset_id
            ON CONFLICT DO NOTHING$q$;
    ELSE
        INSERT INTO duplicate_pending(dataset_id,block_id)
            SELECT DISTINCT s.dataset_id,s.id::bigint/1024 FROM (
                VALUES (OLD.id,OLD.dataset_id),(NEW.id,NEW.dataset_id)
            ) s(id,dataset_id) JOIN datasets d ON d.id=s.dataset_id ON CONFLICT DO NOTHING;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION record_duplicate_truncate()
RETURNS TRIGGER AS $$
BEGIN
    IF NULLIF(current_setting('fridge.deletion_dataset', TRUE), '') IS NOT NULL THEN
        RETURN NULL;
    END IF;
    INSERT INTO duplicate_pending(dataset_id,block_id)
    SELECT id,-1 FROM datasets WHERE NOT deleting ON CONFLICT DO NOTHING;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION require_writable_dataset(target_dataset INTEGER, deleting_rows BOOLEAN DEFAULT FALSE)
RETURNS VOID AS $$
DECLARE
    removing BOOLEAN;
BEGIN
    IF target_dataset IS NULL THEN RETURN; END IF;
    -- Only the fenced deletion callback sets this transaction-local value.
    IF deleting_rows AND current_setting('fridge.deletion_dataset', TRUE) = target_dataset::text THEN
        RETURN;
    END IF;
    -- This transaction already holds the lock below on this writable dataset, so it cannot be sealed.
    IF current_setting('fridge.writable_dataset', TRUE) = target_dataset::text THEN
        RETURN;
    END IF;
    -- Compatible with ordinary metadata updates; deletion seals with FOR UPDATE first.
    -- Wait under the caller's existing timeouts, and reject stale repeatable-read snapshots.
    SELECT deleting INTO removing FROM datasets WHERE id = target_dataset FOR KEY SHARE;
    IF removing THEN
        RAISE EXCEPTION 'Dataset is being deleted; writes are disabled. Resume deletion to finish.'
            USING ERRCODE = '55000';
    END IF;
    IF FOUND THEN
        -- Transaction-local like the lock: rolling back a subtransaction releases both.
        PERFORM set_config('fridge.writable_dataset', target_dataset::text, TRUE);
    END IF;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION guard_dataset_row()
RETURNS TRIGGER AS $$
BEGIN
    -- Except one update, in the deletion's own fenced transaction: removing the default view's row makes its foreign
    -- key set default_view_id to NULL, and change nothing else. A dataset sealed before 2.9.0 kept its default view,
    -- and its deletion failed there at every resume (0023).
    IF TG_OP <> 'UPDATE' OR current_setting('fridge.deletion_dataset', TRUE) IS DISTINCT FROM OLD.id::text
       OR NEW.default_view_id IS NOT NULL
       OR (to_jsonb(NEW) - 'default_view_id') <> (to_jsonb(OLD) - 'default_view_id') THEN
        PERFORM require_writable_dataset(OLD.id, TG_OP = 'DELETE');
    END IF;
    IF TG_OP = 'UPDATE' AND NEW.deleting THEN
        -- The seal: later writes in this transaction must check again.
        PERFORM set_config('fridge.writable_dataset', '', TRUE);
    END IF;
    RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION guard_dataset_rows()
RETURNS TRIGGER AS $$
DECLARE
    source TEXT;
    targets TEXT[] := '{}';
    target INTEGER;
    query TEXT;
BEGIN
    -- Temporary query results are not dataset writes, including creation and TTL cleanup.
    -- Also keep old installations cheap until migration replay removes these triggers.
    IF TG_TABLE_NAME IN ('region_selections', 'quality_dup_pairs') THEN RETURN NULL; END IF;
    IF TG_OP <> 'INSERT' THEN targets := array_append(targets, 'deletion_old_rows'); END IF;
    IF TG_OP <> 'DELETE' THEN targets := array_append(targets, 'deletion_new_rows'); END IF;
    FOREACH source IN ARRAY targets LOOP
        query := CASE TG_ARGV[0]
            WHEN 'sample' THEN format('SELECT DISTINCT parent.dataset_id FROM (SELECT DISTINCT sample_id FROM %I) changed JOIN samples parent ON parent.id=changed.sample_id', source)
            WHEN 'version' THEN format('SELECT DISTINCT parent.dataset_id FROM (SELECT DISTINCT version_id FROM %I) changed JOIN dataset_versions parent ON parent.id=changed.version_id', source)
            WHEN 'concept' THEN format('SELECT DISTINCT parent.dataset_id FROM (SELECT DISTINCT concept_id FROM %I) changed JOIN embedding_concepts parent ON parent.id=changed.concept_id', source)
            WHEN 'pair' THEN format('SELECT DISTINCT parent.dataset_id FROM %I changed JOIN samples parent ON parent.id IN (changed.a,changed.b)', source)
            ELSE format('SELECT DISTINCT dataset_id FROM %I', source)
        END;
        FOR target IN EXECUTE query || ' ORDER BY 1' LOOP
            PERFORM require_writable_dataset(target, TG_OP = 'DELETE');
        END LOOP;
    END LOOP;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION guard_dataset_update()
RETURNS TRIGGER AS $$
DECLARE
    owners INTEGER[];
    target INTEGER;
BEGIN
    IF TG_ARGV[0] = 'dataset' THEN
        owners := ARRAY[OLD.dataset_id, NEW.dataset_id];
    ELSIF TG_ARGV[0] = 'sample' THEN
        owners := ARRAY(SELECT dataset_id FROM samples WHERE id IN (OLD.sample_id, NEW.sample_id));
    ELSIF TG_ARGV[0] = 'concept' THEN
        owners := ARRAY(SELECT dataset_id FROM embedding_concepts WHERE id IN (OLD.concept_id, NEW.concept_id));
    ELSE
        owners := ARRAY(SELECT dataset_id FROM dataset_versions WHERE id IN (OLD.version_id, NEW.version_id));
    END IF;
    FOREACH target IN ARRAY owners LOOP
        PERFORM require_writable_dataset(target);
    END LOOP;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION guard_dataset_update_scope()
RETURNS TRIGGER AS $$
BEGIN
    PERFORM set_config('fridge.guard_parent_rows', (
        current_setting('transaction_isolation') <> 'read committed'
        OR EXISTS (SELECT 1 FROM datasets WHERE deleting))::text, TRUE);
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION restored_work_pending()
RETURNS BOOLEAN AS $$
    SELECT NOT EXISTS (
        SELECT 1 FROM transaction_high_water
        WHERE singleton AND system_identifier=(SELECT system_identifier FROM pg_control_system())
          AND transaction_id<txid_snapshot_xmax(txid_current_snapshot())
    );
$$ LANGUAGE sql;

CREATE OR REPLACE FUNCTION normalize_restored_work()
RETURNS BOOLEAN AS $$
DECLARE
    previous_transaction BIGINT;
    current_transaction BIGINT;
    previous_system BIGINT;
    current_system BIGINT;
    merged_rows BIGINT;
    restored BOOLEAN;
    observed_snapshot TEXT;
BEGIN
    -- Serialize before assigning an xid. Another runner can recover while this one
    -- continues unrelated work; callers retry a busy recovery without logging an error.
    IF NOT pg_try_advisory_xact_lock(20261062,0) THEN
        RETURN FALSE;
    END IF;
    SELECT transaction_id,system_identifier INTO previous_transaction,previous_system
        FROM transaction_high_water WHERE singleton;
    SELECT system_identifier INTO current_system FROM pg_control_system();
    current_transaction := txid_current();
    -- A missing mark has unknown provenance. Conservatively normalize before re-seeding it.
    restored := previous_transaction IS NULL OR current_system<>previous_system
        OR current_transaction<previous_transaction;
    IF restored THEN
        -- Block queue writers while merging keys. No samples or embeddings are scanned.
        LOCK TABLE dataset_stats_pending,concept_embedding_pending,concept_score_pending,
            concept_score_count_deltas,duplicate_pending,embedding_concepts,dataset_field_kinds_pending
            IN SHARE ROW EXCLUSIVE MODE;
        WITH removed AS (
            -- A dataset being deleted is left alone: its guard refuses these writes, schedulers
            -- skip it, and its deletion job drains these rows by key.
            DELETE FROM dataset_stats_pending q WHERE NOT EXISTS (SELECT 1 FROM datasets d WHERE d.id=q.dataset_id AND d.deleting) RETURNING q.*
        )
        INSERT INTO dataset_stats_pending(dataset_id,block_id,transaction_id,field_names,requested_at)
        SELECT dataset_id,block_id,3,
               CASE WHEN bool_or(field_names IS NULL) THEN NULL ELSE
                   COALESCE(array_agg(DISTINCT name ORDER BY name) FILTER (WHERE name IS NOT NULL),'{}'::text[])
               END,min(requested_at)
        FROM removed LEFT JOIN LATERAL unnest(field_names) name ON TRUE GROUP BY dataset_id,block_id;
        GET DIAGNOSTICS merged_rows = ROW_COUNT;
        RAISE LOG 'Restore recovery: dataset_stats_pending merged to % rows', merged_rows;
        WITH removed AS (
            DELETE FROM concept_embedding_pending q WHERE NOT EXISTS (SELECT 1 FROM datasets d WHERE d.id=q.dataset_id AND d.deleting) RETURNING dataset_id,field_name,block_id
        )
        INSERT INTO concept_embedding_pending(dataset_id,field_name,block_id,transaction_id)
        SELECT DISTINCT dataset_id,field_name,block_id,3 FROM removed;
        GET DIAGNOSTICS merged_rows = ROW_COUNT;
        RAISE LOG 'Restore recovery: concept_embedding_pending merged to % rows', merged_rows;
        WITH removed AS (
            DELETE FROM concept_score_pending q WHERE NOT EXISTS (SELECT 1 FROM embedding_concepts c JOIN datasets d ON d.id=c.dataset_id WHERE c.id=q.concept_id AND d.deleting) RETURNING concept_id,block_id
        )
        INSERT INTO concept_score_pending(concept_id,block_id,transaction_id)
        SELECT DISTINCT concept_id,block_id,3 FROM removed;
        GET DIAGNOSTICS merged_rows = ROW_COUNT;
        RAISE LOG 'Restore recovery: concept_score_pending merged to % rows', merged_rows;
        WITH removed AS (
            DELETE FROM concept_score_count_deltas q WHERE NOT EXISTS (SELECT 1 FROM embedding_concepts c JOIN datasets d ON d.id=c.dataset_id WHERE c.id=q.concept_id AND d.deleting) RETURNING concept_id,delta
        )
        INSERT INTO concept_score_count_deltas(concept_id,transaction_id,delta)
        SELECT concept_id,3,sum(delta) FROM removed GROUP BY concept_id;
        GET DIAGNOSTICS merged_rows = ROW_COUNT;
        RAISE LOG 'Restore recovery: concept_score_count_deltas merged to % rows', merged_rows;
        WITH removed AS (
            DELETE FROM duplicate_pending q WHERE NOT EXISTS (SELECT 1 FROM datasets d WHERE d.id=q.dataset_id AND d.deleting) RETURNING dataset_id,block_id
        )
        INSERT INTO duplicate_pending(dataset_id,block_id,transaction_id)
        SELECT DISTINCT dataset_id,block_id,3 FROM removed;
        GET DIAGNOSTICS merged_rows = ROW_COUNT;
        RAISE LOG 'Restore recovery: duplicate_pending merged to % rows', merged_rows;
        -- The record of which kind of sample has which field (0044): a note's writing transaction becomes 3, visible in
        -- every snapshot, so the next clearing pass forgets it (and checks every mark first). A check's token left on a
        -- mark stays: it costs the next writer of that field one write of the mark.
        UPDATE dataset_field_kinds_pending SET xact='3';
        GET DIAGNOSTICS merged_rows = ROW_COUNT;
        RAISE LOG 'Restore recovery: dataset_field_kinds_pending normalized % rows', merged_rows;

        UPDATE embedding_concepts SET score_definition_transaction=3,
            score_manual_snapshot=NULL,score_manual_transaction=NULL
        WHERE NOT EXISTS (SELECT 1 FROM datasets d WHERE d.id=embedding_concepts.dataset_id AND d.deleting);
        observed_snapshot := txid_current_snapshot()::text;
        UPDATE jobs j SET barrier=jsonb_build_object(
            'snapshot',observed_snapshot,'stats_full_requests',d.stats_full_requests,
            'full',COALESCE((j.barrier->>'full')::boolean,FALSE)
                OR NOT COALESCE((SELECT initialized FROM dataset_stats_state WHERE dataset_id=d.id),FALSE)
                OR EXISTS(SELECT 1 FROM dataset_stats_pending WHERE dataset_id=d.id AND block_id=-1),
            'upper_id',GREATEST(COALESCE((SELECT max(id) FROM samples WHERE dataset_id=d.id),0),
                COALESCE((SELECT max(block_id)*4096+4095 FROM dataset_stats_blocks WHERE dataset_id=d.id),0)))
        FROM datasets d WHERE j.dataset_id=d.id AND j.kind='statistics' AND j.state IN ('queued','running');
        UPDATE jobs j SET barrier=jsonb_build_object(
            'snapshot',observed_snapshot,'dataset_id',c.dataset_id,'score_revision',c.score_revision,
            'bootstrap',NOT c.score_initialized OR COALESCE((j.barrier->>'bootstrap')::boolean,FALSE),
            'upper_id',GREATEST(COALESCE((SELECT max(id) FROM samples WHERE dataset_id=c.dataset_id),0),
                COALESCE((SELECT max(sample_id) FROM embedding_concept_scores WHERE concept_id=c.id),0)))
        FROM embedding_concepts c WHERE j.args->>'concept_id'=c.id::text AND j.kind='concept_scoring'
            AND j.state IN ('queued','running');
        UPDATE jobs j SET barrier=jsonb_build_object(
            'snapshot',observed_snapshot,'full',j.args ? 'config',
            'configs',COALESCE((SELECT jsonb_agg(config ORDER BY config) FROM duplicate_configs
                WHERE dataset_id=j.dataset_id),'[]'::jsonb),
            'upper_id',GREATEST(COALESCE((SELECT max(id) FROM samples WHERE dataset_id=j.dataset_id),0),
                COALESCE((SELECT max(sample_id) FROM duplicate_members
                    WHERE dataset_id=j.dataset_id AND config=j.args->>'config'),0),
                COALESCE((SELECT max(sample_id) FROM sample_dup_secondary
                    WHERE dataset_id=j.dataset_id AND hash_config=j.args->>'config'),0)))
        WHERE j.kind='duplicate_maintenance' AND j.state IN ('queued','running');
        UPDATE duplicate_configs c SET initialized=FALSE WHERE EXISTS(
            SELECT 1 FROM jobs j WHERE j.kind='duplicate_maintenance' AND j.state IN ('queued','running')
                AND j.dataset_id=c.dataset_id AND j.args->>'config'=c.config);
        UPDATE jobs SET state='queued',checkpoint='{}',progress_done=0,progress_total=NULL,
            result=NULL,error=NULL,failures=0,contentions=0,started_at=NULL,finished_at=NULL,
            lease_token=NULL,lease_expires_at=NULL,worker_id=NULL,heartbeat_at=NULL,
            available_at=clock_timestamp(),updated_at=clock_timestamp(),
            message='Restarted after database restore'
        WHERE kind IN ('statistics','concept_scoring','duplicate_maintenance','field_kinds')
            AND state IN ('queued','running');
        -- Failed/cancelled work can be resumed by a later explicit request too.
        UPDATE jobs SET barrier='{}',checkpoint='{}'
        WHERE kind IN ('statistics','concept_scoring','duplicate_maintenance','field_kinds')
            AND state IN ('failed','cancelled');
    END IF;
    INSERT INTO transaction_high_water(singleton,transaction_id,system_identifier)
    VALUES(TRUE,current_transaction,current_system)
    ON CONFLICT (singleton) DO UPDATE SET transaction_id=EXCLUDED.transaction_id,
        system_identifier=EXCLUDED.system_identifier;
    RETURN restored;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION require_current_map(p_dataset_id INTEGER, p_field TEXT, p_model_id TEXT)
RETURNS BOOLEAN AS $$
DECLARE
    current_model UUID;
    refitted TIMESTAMPTZ;
BEGIN
    SELECT model_id, refitted_at INTO current_model, refitted
    FROM embedding_map_state WHERE dataset_id = p_dataset_id AND field_name = p_field;
    IF current_model IS NULL OR current_model::text = p_model_id THEN
        RETURN TRUE;
    END IF;
    -- DETAIL is read by the API (a 409 with code map_refitted), so the UI can drop the stale lasso.
    RAISE EXCEPTION 'The map of % was re-fitted on % UTC after this lasso selection was drawn; draw the selection again on the current map (API: send its model_id from map_state)',
        p_field, to_char(refitted AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI')
        USING ERRCODE = '55000',
              DETAIL = json_build_object('code', 'map_refitted', 'dataset_id', p_dataset_id, 'field', p_field,
                                         'model_id', current_model)::text;
END;
$$ LANGUAGE plpgsql STABLE PARALLEL SAFE;

CREATE OR REPLACE FUNCTION bump_map_layout(p_dataset_id INTEGER, p_field TEXT) RETURNS UUID AS $$
DECLARE
    made UUID := gen_random_uuid();
BEGIN
    INSERT INTO embedding_layouts (dataset_id, field_name, layout_id)
    VALUES (p_dataset_id, regexp_replace(p_field, '(_patch_\d+x\d+)_r\d+c\d+$', '\1'), made)
    ON CONFLICT (dataset_id, field_name) DO UPDATE SET layout_id = EXCLUDED.layout_id;
    IF EXISTS (SELECT 1 FROM datasets WHERE id = p_dataset_id AND followed) THEN
        INSERT INTO dataset_changes (dataset_id, kind) VALUES (p_dataset_id, 'maps');
    END IF;
    RETURN made;
END;
$$ LANGUAGE plpgsql;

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

CREATE OR REPLACE FUNCTION sample_block_changed(target_dataset INTEGER, target_block BIGINT) RETURNS VOID AS $$
BEGIN
    IF current_setting('fridge.deletion_dataset', TRUE) = target_dataset::text THEN
        RETURN;
    END IF;
    -- A mirror's samples change only through its sync (0009), or, for this instance's own fields, under
    -- fridge.mirror_local, which samples_mirror_local_guard holds to the two local columns (0022).
    IF current_setting('fridge.mirror_local', TRUE) IS DISTINCT FROM target_dataset::text THEN
        PERFORM require_mirror_sync(target_dataset);
    END IF;
    INSERT INTO sample_block_changes (dataset_id, block_id)
    SELECT target_dataset, target_block FROM datasets WHERE id = target_dataset AND followed
    ON CONFLICT DO NOTHING;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION log_vector_changes() RETURNS trigger AS $$
BEGIN
    IF NULLIF(current_setting('fridge.deletion_dataset', TRUE), '') IS NOT NULL THEN
        RETURN NULL;
    END IF;
    -- The primary's fields on a mirror change only through its sync; fields only this instance has stay writable.
    IF EXISTS (SELECT 1 FROM mirrors) AND EXISTS (
        SELECT 1 FROM changed c JOIN samples s ON s.id = c.sample_id JOIN mirrors m ON m.dataset_id = s.dataset_id
        WHERE c.field_name = ANY (CASE TG_ARGV[0] WHEN 'vector' THEN m.vector_fields ELSE m.hash_fields END)
          AND s.dataset_id::text IS DISTINCT FROM current_setting('fridge.mirror_sync', TRUE)
    ) THEN
        RAISE EXCEPTION 'This field came from another Freedom Ridge instance, which this dataset mirrors: change it there'
            USING ERRCODE = '55000';
    END IF;
    -- Most installations follow nothing: skip reading the changed rows at all.
    IF NOT EXISTS (SELECT 1 FROM datasets WHERE followed) THEN
        RETURN NULL;
    END IF;
    INSERT INTO vector_changes (dataset_id, sample_id, kind, field_name)
    SELECT DISTINCT s.dataset_id, c.sample_id, TG_ARGV[0], c.field_name
    FROM changed c JOIN samples s ON s.id = c.sample_id JOIN datasets d ON d.id = s.dataset_id
    WHERE d.followed;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION log_dataset_change() RETURNS trigger AS $$
BEGIN
    -- Most installations follow nothing: skip reading the changed rows at all.
    IF NULLIF(current_setting('fridge.deletion_dataset', TRUE), '') IS NOT NULL
       OR NOT EXISTS (SELECT 1 FROM datasets WHERE followed) THEN
        RETURN NULL;
    END IF;
    INSERT INTO dataset_changes (dataset_id, kind)
    SELECT DISTINCT c.dataset_id, TG_ARGV[0] FROM changed c JOIN datasets d ON d.id = c.dataset_id WHERE d.followed;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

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

CREATE OR REPLACE FUNCTION sync_dataset_followed() RETURNS trigger AS $$
BEGIN
    UPDATE datasets d SET followed = EXISTS (SELECT 1 FROM follower_datasets f WHERE f.dataset_id = d.id)
    WHERE d.id IN (SELECT dataset_id FROM changed)
      AND d.followed IS DISTINCT FROM EXISTS (SELECT 1 FROM follower_datasets f WHERE f.dataset_id = d.id);
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION require_mirror_sync(target_dataset INTEGER) RETURNS VOID AS $$
BEGIN
    IF current_setting('fridge.mirror_sync', TRUE) IS DISTINCT FROM target_dataset::text
       AND EXISTS (SELECT 1 FROM mirrors WHERE dataset_id = target_dataset) THEN
        RAISE EXCEPTION 'This dataset is a read-only mirror of a dataset on another Freedom Ridge instance: change it there'
            USING ERRCODE = '55000';
    END IF;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION guard_mirror_fields() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND (OLD.dataset_id, OLD.field_name, OLD.field_type, OLD.origin, OLD.display_type,
                             OLD.overlay_config, OLD.description, OLD.unit)
        IS NOT DISTINCT FROM (NEW.dataset_id, NEW.field_name, NEW.field_type, NEW.origin, NEW.display_type,
                              NEW.overlay_config, NEW.description, NEW.unit) THEN
        RETURN NULL;
    END IF;
    -- (0035) A row that says nothing about the field but holds this instance's values_private: what a mirror's
    -- private flag on a field its primary gave no row (id, filepath, ...) is stored in.
    IF TG_OP = 'INSERT' AND NEW.origin = 'system' AND NEW.field_type = 'unknown' AND NOT NEW.is_promoted
       AND (NEW.display_type, NEW.overlay_config, NEW.description, NEW.unit) IS NOT DISTINCT FROM
           (NULL::text, NULL::jsonb, NULL::text, NULL::text) THEN
        RETURN NULL;
    END IF;
    IF TG_OP <> 'INSERT' AND current_setting('fridge.deletion_dataset', TRUE) = OLD.dataset_id::text THEN
        RETURN NULL;
    END IF;
    IF TG_OP <> 'INSERT' AND NOT starts_with(OLD.field_name, '@local.') THEN
        PERFORM require_mirror_sync(OLD.dataset_id);
    END IF;
    IF TG_OP <> 'DELETE' AND NOT starts_with(NEW.field_name, '@local.') THEN
        PERFORM require_mirror_sync(NEW.dataset_id);
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION set_field_owner() RETURNS trigger AS $$
BEGIN
    NEW.owner := CASE
        WHEN NOT starts_with(NEW.field_name, '@local.')
             AND EXISTS (SELECT 1 FROM mirrors WHERE dataset_id = NEW.dataset_id) THEN 'primary'
        ELSE 'self'
    END;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION guard_mirror_local() RETURNS trigger AS $$
BEGIN
    IF TG_OP <> 'UPDATE'
       OR NEW.dataset_id::text IS DISTINCT FROM current_setting('fridge.mirror_local', TRUE)
       OR to_jsonb(OLD) - 'local_metadata' - 'local_tags' IS DISTINCT FROM to_jsonb(NEW) - 'local_metadata' - 'local_tags'
    THEN
        RAISE EXCEPTION 'A write of this instance''s own fields (@local.) changes only those fields'
            USING ERRCODE = '55000';
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION guard_mirror_views() RETURNS trigger AS $$
BEGIN
    IF current_setting('fridge.deletion_dataset', TRUE) IS DISTINCT FROM OLD.dataset_id::text
       AND EXISTS (SELECT 1 FROM mirror_views WHERE view_id = OLD.id) THEN
        PERFORM require_mirror_sync(OLD.dataset_id);
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION log_map_changes() RETURNS trigger AS $$
BEGIN
    IF NULLIF(current_setting('fridge.deletion_dataset', TRUE), '') IS NOT NULL THEN
        RETURN NULL;
    END IF;
    IF EXISTS (SELECT 1 FROM mirrors) AND EXISTS (
        SELECT 1 FROM changed c JOIN samples s ON s.id = c.sample_id JOIN mirrors m ON m.dataset_id = s.dataset_id
        WHERE c.field_name = ANY (m.vector_fields)
          AND s.dataset_id::text IS DISTINCT FROM current_setting('fridge.mirror_sync', TRUE)
    ) THEN
        RAISE EXCEPTION 'This map came from another Freedom Ridge instance, which this dataset mirrors: change it there'
            USING ERRCODE = '55000';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM datasets WHERE followed) THEN
        RETURN NULL;
    END IF;
    INSERT INTO map_block_changes (dataset_id, field_name, block_id)
    SELECT DISTINCT s.dataset_id, c.field_name, c.sample_id::bigint / 4096
    FROM changed c JOIN samples s ON s.id = c.sample_id JOIN datasets d ON d.id = s.dataset_id
    WHERE d.followed
    ON CONFLICT DO NOTHING;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION log_map_ranked() RETURNS trigger AS $$
BEGIN
    IF current_setting('fridge.deletion_dataset', TRUE) IS DISTINCT FROM NEW.dataset_id::text
       AND NOT NEW.rank_stale AND (TG_OP = 'INSERT' OR OLD.rank_stale)
       AND EXISTS (SELECT 1 FROM datasets WHERE id = NEW.dataset_id AND followed) THEN
        INSERT INTO dataset_changes (dataset_id, kind) VALUES (NEW.dataset_id, 'maps');
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION refuse_followed_truncate() RETURNS trigger AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM datasets WHERE followed) OR EXISTS (SELECT 1 FROM mirrors) THEN
        RAISE EXCEPTION 'TRUNCATE % is refused while a dataset here is followed or is a mirror: it would skip the change log followers read and a mirror''s protection. Delete the rows instead (followers see each delete), or stop sharing the followed datasets and delete the mirrors first',
            TG_TABLE_NAME USING ERRCODE = '55000';
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION region_suggestions(written TEXT, how_many INTEGER DEFAULT 3)
RETURNS TEXT[] AS $$
    WITH typed AS (
        SELECT lower(written) AS text,
               ARRAY(SELECT DISTINCT substr(lower(written), i, 2) FROM generate_series(1, length(written) - 1) AS i) AS pairs
    ), scored AS (
        SELECT r.key, r.name, array_position(ARRAY['country', 'state', 'group'], r.kind) AS kind_order,
               CASE WHEN lower(r.key) = t.text THEN 0
                    WHEN lower(r.name) = t.text THEN 1
                    WHEN starts_with(lower(r.name), t.text) THEN 2
                    ELSE 3 END AS rank,
               greatest(
                   2.0 * (SELECT count(*) FROM unnest(t.pairs) AS pair WHERE strpos(lower(r.key), pair) > 0)
                       / NULLIF(length(r.key) - 1 + cardinality(t.pairs), 0),
                   2.0 * (SELECT count(*) FROM unnest(t.pairs) AS pair WHERE strpos(lower(r.name), pair) > 0)
                       / NULLIF(length(r.name) - 1 + cardinality(t.pairs), 0)
               ) AS likeness
        FROM regions r, typed t
    )
    SELECT COALESCE(array_agg(key ORDER BY rank, likeness DESC, kind_order, name, key), '{}') FROM (
        SELECT * FROM scored WHERE rank < 3 OR likeness >= 0.6
        ORDER BY rank, likeness DESC, kind_order, name, key
        LIMIT how_many
    ) best
$$ LANGUAGE sql STABLE PARALLEL SAFE;

CREATE OR REPLACE FUNCTION unknown_region_message(region_key TEXT)
RETURNS TEXT AS $$
DECLARE
    close TEXT;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM regions) THEN
        RETURN format('Unknown region %L: no boundary set is loaded on this server', region_key);
    END IF;
    SELECT string_agg(format('%L (%s)', r.key, r.name), ' or ' ORDER BY s.position) INTO close
    FROM unnest(region_suggestions(region_key)) WITH ORDINALITY AS s(key, position) JOIN regions r USING (key);
    RETURN format('Unknown region %L: the boundary set isn''t loaded on this server or has no such region', region_key)
        || CASE WHEN close IS NULL THEN '' ELSE format(' (did you mean %s?)', close) END;
END;
$$ LANGUAGE plpgsql STABLE PARALLEL SAFE;

CREATE OR REPLACE FUNCTION region_id(region_key TEXT)
RETURNS INTEGER AS $$
DECLARE
    region INTEGER;
BEGIN
    SELECT id INTO region FROM regions WHERE key = region_key;
    IF region IS NULL THEN
        RAISE EXCEPTION '%', unknown_region_message(region_key) USING ERRCODE = '22023';
    END IF;
    RETURN region;
END;
$$ LANGUAGE plpgsql STABLE PARALLEL SAFE;

CREATE OR REPLACE FUNCTION require_regions(region_keys TEXT[])
RETURNS BOOLEAN AS $$
BEGIN
    PERFORM region_id(region_key) FROM unnest(region_keys) AS region_key;
    RETURN TRUE;
END;
$$ LANGUAGE plpgsql STABLE PARALLEL SAFE;

CREATE OR REPLACE FUNCTION field_kinds_mark(target_dataset INTEGER, image_names TEXT[], object_names TEXT[])
RETURNS VOID AS $$
BEGIN
    image_names := COALESCE(image_names, '{}');
    object_names := COALESCE(object_names, '{}');
    IF target_dataset IS NULL OR cardinality(image_names) + cardinality(object_names) = 0 THEN
        RETURN;
    END IF;
    PERFORM pg_advisory_xact_lock_shared(20261125, target_dataset);
    IF current_setting('transaction_isolation') = 'read committed' THEN
        image_names := ARRAY(
            SELECT DISTINCT wanted.key FROM unnest(image_names) AS wanted(key)
            WHERE NOT EXISTS (
                SELECT 1 FROM dataset_field_kinds k
                WHERE k.dataset_id = target_dataset AND k.field_name = wanted.key
                  AND k.on_images AND k.checking_images IS NULL));
        object_names := ARRAY(
            SELECT DISTINCT wanted.key FROM unnest(object_names) AS wanted(key)
            WHERE NOT EXISTS (
                SELECT 1 FROM dataset_field_kinds k
                WHERE k.dataset_id = target_dataset AND k.field_name = wanted.key
                  AND k.on_objects AND k.checking_objects IS NULL));
        IF cardinality(image_names) + cardinality(object_names) = 0 THEN
            RETURN;
        END IF;
    END IF;
    INSERT INTO dataset_field_kinds AS k (dataset_id, field_name, on_images, on_objects)
    SELECT target_dataset, wanted.key, wanted.key = ANY(image_names), wanted.key = ANY(object_names)
    FROM (SELECT DISTINCT unnest(image_names || object_names) AS key) wanted ORDER BY wanted.key
    ON CONFLICT (dataset_id, field_name) DO UPDATE
    SET on_images = k.on_images OR EXCLUDED.on_images, on_objects = k.on_objects OR EXCLUDED.on_objects,
        checking_images = CASE WHEN EXCLUDED.on_images THEN NULL ELSE k.checking_images END,
        checking_objects = CASE WHEN EXCLUDED.on_objects THEN NULL ELSE k.checking_objects END
    WHERE (EXCLUDED.on_images AND (NOT k.on_images OR k.checking_images IS NOT NULL))
       OR (EXCLUDED.on_objects AND (NOT k.on_objects OR k.checking_objects IS NOT NULL));
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION field_kinds_note(target_dataset INTEGER)
RETURNS VOID AS $$
BEGIN
    IF target_dataset IS NULL OR current_setting('fridge.deletion_dataset', TRUE) = target_dataset::text
       OR current_setting('fridge.field_kinds_noted_' || target_dataset, TRUE) = 'on' THEN
        RETURN;
    END IF;
    INSERT INTO dataset_field_kinds_pending (dataset_id)
    SELECT target_dataset WHERE EXISTS (SELECT 1 FROM datasets WHERE id = target_dataset);
    PERFORM set_config('fridge.field_kinds_noted_' || target_dataset, 'on', TRUE);
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION field_kinds_inserted() RETURNS trigger AS $$
DECLARE
    target RECORD;
BEGIN
    FOR target IN
        SELECT seen.dataset_id,
               COALESCE(array_agg(seen.key ORDER BY seen.key) FILTER (WHERE NOT seen.is_object), '{}') AS images,
               COALESCE(array_agg(seen.key ORDER BY seen.key) FILTER (WHERE seen.is_object), '{}') AS objects
        FROM (
            SELECT r.dataset_id, r.media_type = 'object' AS is_object, k.key
            FROM field_kinds_new r CROSS JOIN LATERAL jsonb_object_keys(
                CASE WHEN jsonb_typeof(r.metadata) = 'object' THEN r.metadata ELSE '{}'::jsonb END) AS k(key)
            UNION
            SELECT r.dataset_id, r.media_type = 'object', '@local.' || k.key
            FROM field_kinds_new r CROSS JOIN LATERAL jsonb_object_keys(
                CASE WHEN jsonb_typeof(r.local_metadata) = 'object' THEN r.local_metadata ELSE '{}'::jsonb END) AS k(key)
            UNION
            SELECT r.dataset_id, r.media_type = 'object', 'location' FROM field_kinds_new r WHERE r.location IS NOT NULL
        ) seen
        GROUP BY seen.dataset_id
        ORDER BY seen.dataset_id
    LOOP
        PERFORM field_kinds_mark(target.dataset_id, target.images, target.objects);
    END LOOP;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION field_kinds_keys(document JSONB) RETURNS TEXT[] AS $$
    SELECT CASE WHEN jsonb_typeof(document) = 'object' THEN ARRAY(SELECT jsonb_object_keys(document))
                ELSE '{}'::text[] END
$$ LANGUAGE sql IMMUTABLE PARALLEL SAFE;

CREATE OR REPLACE FUNCTION field_kinds_same_keys(a JSONB, b JSONB) RETURNS BOOLEAN AS $$
    SELECT CASE WHEN jsonb_typeof(a) = 'object' THEN ARRAY(SELECT jsonb_object_keys(a)) ELSE '{}'::text[] END
         = CASE WHEN jsonb_typeof(b) = 'object' THEN ARRAY(SELECT jsonb_object_keys(b)) ELSE '{}'::text[] END
$$ LANGUAGE sql IMMUTABLE PARALLEL SAFE;

CREATE OR REPLACE FUNCTION field_kinds_updated() RETURNS trigger AS $$
DECLARE
    is_object BOOLEAN := NEW.media_type = 'object';
    moved BOOLEAN := OLD.dataset_id IS DISTINCT FROM NEW.dataset_id
        OR (OLD.media_type = 'object') IS DISTINCT FROM (NEW.media_type = 'object');
    old_keys TEXT[] := field_kinds_keys(OLD.metadata);
    new_keys TEXT[] := field_kinds_keys(NEW.metadata);
    local_changed BOOLEAN := moved OR OLD.local_metadata IS DISTINCT FROM NEW.local_metadata;
    old_local TEXT[] := CASE WHEN local_changed THEN field_kinds_keys(OLD.local_metadata) ELSE '{}' END;
    new_local TEXT[] := CASE WHEN local_changed THEN field_kinds_keys(NEW.local_metadata) ELSE '{}' END;
    located BOOLEAN := NEW.location IS NOT NULL AND (moved OR OLD.location IS NULL);
    note TEXT := 'fridge.field_kinds_' || NEW.dataset_id || CASE WHEN is_object THEN '_objects' ELSE '_images' END;
    marked TEXT[];
    marked_local TEXT[];
    names TEXT[];
    local_names TEXT[];
BEGIN
    IF moved OR NOT (old_keys <@ new_keys) OR NOT (old_local <@ new_local)
       OR (OLD.location IS NOT NULL AND NEW.location IS NULL) THEN
        IF current_setting('fridge.field_kinds_noted_' || OLD.dataset_id, TRUE) IS DISTINCT FROM 'on' THEN
            PERFORM field_kinds_note(OLD.dataset_id);
        END IF;
    END IF;
    IF NEW.dataset_id IS NULL THEN
        RETURN NULL;  -- a sample in no dataset: nothing to mark (its old dataset was noted above)
    END IF;
    IF moved THEN
        old_keys := '{}';
        old_local := '{}';
    END IF;
    marked := COALESCE(NULLIF(current_setting(note, TRUE), ''), '{}')::text[];
    marked_local := COALESCE(NULLIF(current_setting(note || '_local', TRUE), ''), '{}')::text[];
    IF new_keys <@ (old_keys || marked) AND new_local <@ (old_local || marked_local)
       AND (NOT located OR 'location' = ANY(marked)) THEN
        RETURN NULL;
    END IF;
    names := ARRAY(SELECT key FROM unnest(new_keys) AS k(key) WHERE key <> ALL(old_keys) AND key <> ALL(marked));
    IF located AND NOT 'location' = ANY(marked) THEN
        names := names || 'location'::text;
    END IF;
    local_names := ARRAY(SELECT key FROM unnest(new_local) AS k(key) WHERE key <> ALL(old_local) AND key <> ALL(marked_local));
    IF cardinality(names) = 0 AND cardinality(local_names) = 0 THEN
        RETURN NULL;
    END IF;
    marked := marked || names;
    names := names || ARRAY(SELECT '@local.' || key FROM unnest(local_names) AS k(key));
    PERFORM field_kinds_mark(
        NEW.dataset_id, CASE WHEN is_object THEN '{}' ELSE names END, CASE WHEN is_object THEN names END);
    PERFORM set_config(note, marked::text, TRUE);
    PERFORM set_config(note || '_local', (marked_local || local_names)::text, TRUE);
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION field_kinds_deleted() RETURNS trigger AS $$
BEGIN
    PERFORM field_kinds_note(gone.dataset_id)
    FROM (SELECT DISTINCT dataset_id FROM field_kinds_old) gone ORDER BY gone.dataset_id;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION field_kinds_truncated() RETURNS trigger AS $$
BEGIN
    INSERT INTO dataset_field_kinds_pending (dataset_id) SELECT id FROM datasets ORDER BY id;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION field_kinds_dataset_created() RETURNS trigger AS $$
BEGIN
    INSERT INTO dataset_field_kinds_state (dataset_id) VALUES (NEW.id) ON CONFLICT DO NOTHING;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION require_field_kinds(target_dataset INTEGER, image_names TEXT[], object_names TEXT[])
RETURNS BOOLEAN AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM dataset_field_kinds_state WHERE dataset_id = target_dataset)
       OR EXISTS (SELECT 1 FROM dataset_field_kinds
                  WHERE dataset_id = target_dataset AND ((on_images AND field_name = ANY(image_names))
                                                         OR (on_objects AND field_name = ANY(object_names)))) THEN
        RAISE EXCEPTION 'The fields seen on each kind of sample changed while the filter was read'
            USING ERRCODE = '40001';
    END IF;
    RETURN TRUE;
END;
$$ LANGUAGE plpgsql STABLE PARALLEL SAFE;

CREATE OR REPLACE FUNCTION stored_value_skipped_keys() RETURNS TEXT[]
LANGUAGE SQL IMMUTABLE PARALLEL SAFE AS $$
    SELECT ARRAY['__classification_fields__', '__cuboid_fields__', '__detection_fields__', '__heatmap_fields__',
                 '__keypoint_fields__', '__mask_overlay_fields__', '__polyline_fields__', '__probability_fields__',
                 'created_at', 'dataset_id', 'detections.label', 'filepath', 'ground_truth.label', 'id',
                 'last_modified_at', 'media_type', 'polygons.label', 'predictions.label', 'segmentation.labels',
                 'tags']::TEXT[]
$$;

CREATE OR REPLACE FUNCTION stored_value_kind(value JSONB) RETURNS TEXT
LANGUAGE SQL STABLE PARALLEL SAFE AS $$
    SELECT CASE jsonb_typeof(value)
        WHEN 'number' THEN
            CASE WHEN abs(value::NUMERIC) < 1e308 OR pg_input_is_valid(value::NUMERIC::TEXT, 'float8')
                 THEN 'number' ELSE 'number_out_of_range' END
        WHEN 'boolean' THEN 'boolean'
        WHEN 'string' THEN
            CASE WHEN metadata_instant_v1(value #>> '{}')
                      BETWEEN '0001-01-01 00:00:00+00'::TIMESTAMPTZ AND '9999-12-31 23:59:59.999999+00'::TIMESTAMPTZ
                 THEN 'datetime' ELSE 'string' END
        WHEN 'array' THEN 'list'
        WHEN 'object' THEN 'object'
    END
$$;

CREATE OR REPLACE FUNCTION stored_value_fits(field_type TEXT, value JSONB) RETURNS BOOLEAN
LANGUAGE SQL STABLE PARALLEL SAFE AS $$
    SELECT COALESCE(CASE jsonb_typeof(value)
        WHEN 'null' THEN TRUE
        WHEN 'number' THEN field_type IN ('number', 'string', 'unknown')
                           AND (abs(value::NUMERIC) < 1e308 OR pg_input_is_valid(value::NUMERIC::TEXT, 'float8'))
        WHEN 'string' THEN field_type IN ('string', 'unknown')
                           OR (field_type = 'datetime'
                               AND COALESCE(metadata_instant_v1(value #>> '{}')
                                   BETWEEN '0001-01-01 00:00:00+00'::TIMESTAMPTZ
                                       AND '9999-12-31 23:59:59.999999+00'::TIMESTAMPTZ, FALSE))
        WHEN 'boolean' THEN field_type IN ('boolean', 'string', 'unknown')
        WHEN 'array' THEN field_type IN ('list', 'unknown')
        WHEN 'object' THEN field_type IN ('object', 'unknown')
    END, TRUE)
$$;

CREATE OR REPLACE FUNCTION stored_value_converts(field_type TEXT, value JSONB) RETURNS BOOLEAN
LANGUAGE SQL STABLE PARALLEL SAFE AS $$
    SELECT CASE
        WHEN jsonb_typeof(value) IS DISTINCT FROM 'string' THEN FALSE
        WHEN field_type = 'boolean' THEN (value #>> '{}') IN ('true', 'false')
        WHEN field_type = 'number' THEN
            CASE
                WHEN (value #>> '{}') !~ '^-?(0|[1-9][0-9]*)(\.[0-9]+)?$' THEN FALSE
                WHEN pg_input_is_valid(value #>> '{}', 'float8') THEN TRUE
                ELSE strpos(value #>> '{}', '.') > 0 AND abs((value #>> '{}')::NUMERIC) < 1
            END
        ELSE FALSE
    END
$$;

CREATE OR REPLACE FUNCTION stored_value_power(base NUMERIC, exponent INTEGER) RETURNS NUMERIC
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $$
DECLARE
    result NUMERIC := 1;
    factor NUMERIC := base;
    remaining INTEGER := exponent;
BEGIN
    WHILE remaining > 0 LOOP
        IF remaining % 2 = 1 THEN
            result := result * factor;
        END IF;
        remaining := remaining / 2;
        IF remaining > 0 THEN
            factor := factor * factor;
        END IF;
    END LOOP;
    RETURN result;
END;
$$;

CREATE OR REPLACE FUNCTION stored_value_shortest(nearest FLOAT8) RETURNS NUMERIC
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $$
DECLARE
    bits BYTEA := float8send(nearest);
    biased INTEGER;
    mantissa NUMERIC;
    binary_exponent INTEGER;
    scale INTEGER;
    fives NUMERIC;
    exact NUMERIC;
    low NUMERIC;
    high NUMERIC;
    even BOOLEAN;
    first_digit INTEGER;
    last_place INTEGER;
    step NUMERIC;
    below NUMERIC;
    above NUMERIC;
    below_in BOOLEAN;
    above_in BOOLEAN;
    chosen NUMERIC;
BEGIN
    biased := ((get_byte(bits, 0) & 127) << 4) | (get_byte(bits, 1) >> 4);
    mantissa := ((get_byte(bits, 1) & 15)::BIGINT << 48) | (get_byte(bits, 2)::BIGINT << 40)
                | (get_byte(bits, 3)::BIGINT << 32) | (get_byte(bits, 4)::BIGINT << 24)
                | (get_byte(bits, 5)::BIGINT << 16) | (get_byte(bits, 6)::BIGINT << 8) | get_byte(bits, 7)::BIGINT;
    IF biased = 0 AND mantissa = 0 THEN
        RETURN 0;
    END IF;
    IF biased = 0 THEN
        binary_exponent := -1074;
    ELSE
        binary_exponent := biased - 1075;
        mantissa := mantissa + 4503599627370496;
    END IF;
    even := mantissa % 2 = 0;
    -- The float is mantissa * 2^binary_exponent; times 10^scale, it and its halfway points are whole numbers.
    scale := greatest(0, 2 - binary_exponent);
    fives := stored_value_power(5, scale);
    exact := mantissa * stored_value_power(2, binary_exponent + scale) * fives;
    high := (2 * mantissa + 1) * stored_value_power(2, binary_exponent + scale - 1) * fives;
    IF mantissa = 4503599627370496 AND biased > 1 THEN
        -- A power of two: the float below it is half as far.
        low := (4 * mantissa - 1) * stored_value_power(2, binary_exponent + scale - 2) * fives;
    ELSE
        low := (2 * mantissa - 1) * stored_value_power(2, binary_exponent + scale - 1) * fives;
    END IF;
    first_digit := length(exact::TEXT) - 1 - scale;
    FOR digits IN 1..17 LOOP
        last_place := first_digit - digits + 1;
        step := stored_value_power(10, last_place + scale);
        below := div(exact, step) * step;
        above := below + step;
        below_in := (below > low AND below < high) OR (even AND (below = low OR below = high));
        above_in := (above > low AND above < high) OR (even AND (above = low OR above = high));
        IF below_in OR above_in THEN
            chosen := CASE
                WHEN NOT above_in THEN below
                WHEN NOT below_in THEN above
                WHEN exact - below < above - exact THEN below
                WHEN above - exact < exact - below THEN above
                WHEN div(below, step) % 2 = 0 THEN below
                ELSE above
            END;
            RETURN trim_scale((div(chosen, step)::TEXT || 'e' || last_place)::NUMERIC);
        END IF;
    END LOOP;
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION stored_value_converted(field_type TEXT, value JSONB) RETURNS JSONB
LANGUAGE plpgsql STABLE AS $$
DECLARE
    text_value TEXT;
    nearest FLOAT8;
    stored NUMERIC;
BEGIN
    IF NOT stored_value_converts(field_type, value) THEN
        RETURN NULL;
    END IF;
    text_value := value #>> '{}';
    IF field_type = 'boolean' THEN
        RETURN to_jsonb(text_value = 'true');
    END IF;
    IF strpos(text_value, '.') = 0 THEN
        RETURN to_jsonb(text_value::NUMERIC);
    END IF;
    -- A text that float8 does not take here rounds to zero (stored_value_converts).
    nearest := CASE WHEN pg_input_is_valid(text_value, 'float8') THEN text_value::FLOAT8 ELSE 0 END;
    stored := stored_value_shortest(nearest);
    IF stored = trunc(stored) AND stored < 1e16 THEN
        stored := round(stored, 1);
    END IF;
    IF nearest < 0 THEN
        stored := -stored;
    END IF;
    RETURN to_jsonb(stored);
END;
$$;

CREATE OR REPLACE FUNCTION repair_stored_values(target_dataset INTEGER, quiet BOOLEAN DEFAULT FALSE,
                                                drop_indexes BOOLEAN DEFAULT TRUE)
RETURNS JSONB LANGUAGE plpgsql AS $$
DECLARE
    dataset_name TEXT;
    mirror BOOLEAN;
    stored_in TEXT;
    names TEXT[];
    field_keys TEXT[];
    field_types TEXT[];
    promoted BOOLEAN[];
    field RECORD;
    unfit JSONB := '{}';
    undecided TEXT[] := '{}';
    held TEXT[];
    decided TEXT;
    converting_keys TEXT[] := '{}';
    converting_types TEXT[] := '{}';
    retyped JSONB := '[]';
    repaired JSONB := '[]';
    left_fields JSONB := '[]';
    rewritten BIGINT := 0;
    changed BOOLEAN := FALSE;
    index_name TEXT;
    local_before TEXT;
BEGIN
    SELECT d.name, EXISTS (SELECT 1 FROM mirrors m WHERE m.dataset_id = d.id)
    INTO dataset_name, mirror
    FROM datasets d WHERE d.id = target_dataset AND NOT d.deleting;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('repaired', '[]'::JSONB, 'left', '[]'::JSONB, 'rows', 0);
    END IF;
    stored_in := CASE WHEN mirror THEN 'local_metadata' ELSE 'metadata' END;
    SELECT array_agg(f.field_name ORDER BY f.field_name),
           array_agg(CASE WHEN mirror THEN substr(f.field_name, 8) ELSE f.field_name END ORDER BY f.field_name),
           array_agg(f.field_type ORDER BY f.field_name),
           array_agg(f.is_promoted ORDER BY f.field_name)
    INTO names, field_keys, field_types, promoted
    FROM dataset_fields f
    WHERE f.dataset_id = target_dataset
      AND CASE WHEN mirror THEN f.origin = 'local' AND starts_with(f.field_name, '@local.')
               ELSE f.origin = 'metadata' AND NOT starts_with(f.field_name, '@local.')
                    AND f.field_name <> ALL (stored_value_skipped_keys()) END;
    IF names IS NULL THEN
        RETURN jsonb_build_object('repaired', '[]'::JSONB, 'left', '[]'::JSONB, 'rows', 0);
    END IF;
    IF NOT quiet THEN
        RAISE NOTICE '0046: dataset % (%): reading the values of % fields', target_dataset, dataset_name,
            cardinality(names);
    END IF;

    -- What fits each field's type, and what converts to it, in one pass over the dataset's samples: each value
    -- judged once (0 fits, 1 converts, 2 neither; OFFSET 0 keeps the judging from being written out twice).
    FOR field IN EXECUTE format(
        $find$SELECT name, field_key, field_type, count(*) AS valued, count(*) FILTER (WHERE judged > 0) AS unfit,
                     count(*) FILTER (WHERE judged = 1) AS converts
              FROM (SELECT r.name, r.field_key, r.field_type,
                           CASE WHEN stored_value_fits(r.field_type, e.value) THEN 0
                                WHEN stored_value_converts(r.field_type, e.value) THEN 1 ELSE 2 END AS judged
                    FROM samples s CROSS JOIN LATERAL jsonb_each(s.%I) AS e(field_key, value)
                    JOIN unnest($2::TEXT[], $3::TEXT[], $4::TEXT[]) AS r(name, field_key, field_type)
                      ON r.field_key = e.field_key
                    WHERE s.dataset_id = $1 AND jsonb_typeof(e.value) <> 'null'
                    OFFSET 0) values_judged
              GROUP BY name, field_key, field_type
              ORDER BY name$find$, stored_in)
        USING target_dataset, names, field_keys, field_types
    LOOP
        IF field.field_type <> 'unknown' AND field.unfit = field.converts THEN
            IF field.converts > 0 THEN
                converting_keys := converting_keys || field.field_key;
                converting_types := converting_types || field.field_type;
                repaired := repaired || jsonb_build_object('field', field.name, 'type_before', field.field_type,
                                                           'type_after', field.field_type,
                                                           'converted', field.converts);
                IF NOT quiet THEN
                    RAISE NOTICE '0046: dataset % (%), field %: stays %; values converted: %', target_dataset,
                        dataset_name, field.name, field.field_type, field.converts;
                END IF;
            END IF;
        ELSE
            undecided := undecided || field.field_key;
            unfit := unfit || jsonb_build_object(field.name, CASE WHEN field.field_type = 'unknown'
                                                                  THEN field.valued ELSE field.unfit END);
        END IF;
    END LOOP;

    -- The others: which kinds of value each holds, and the one type that takes them all, if any.
    IF cardinality(undecided) > 0 THEN
        FOR field IN EXECUTE format(
            $kinds$SELECT r.name, r.field_type, r.promoted, jsonb_object_agg(k.kind, k.counted ORDER BY k.kind) AS kinds
                   FROM (SELECT e.field_key, stored_value_kind(e.value) AS kind, count(*) AS counted
                         FROM samples s CROSS JOIN LATERAL jsonb_each(s.%I) AS e(field_key, value)
                         WHERE s.dataset_id = $1 AND e.field_key = ANY ($6::TEXT[])
                           AND jsonb_typeof(e.value) <> 'null'
                         GROUP BY 1, 2) k
                   JOIN unnest($2::TEXT[], $3::TEXT[], $4::TEXT[], $5::BOOLEAN[])
                        AS r(name, field_key, field_type, promoted) ON r.field_key = k.field_key
                   GROUP BY r.name, r.field_type, r.promoted
                   ORDER BY r.name$kinds$, stored_in)
            USING target_dataset, names, field_keys, field_types, promoted, undecided
        LOOP
            held := ARRAY(SELECT jsonb_object_keys(field.kinds) ORDER BY 1);
            decided := CASE
                WHEN held <@ ARRAY['list'] THEN 'list'
                WHEN held <@ ARRAY['object'] THEN 'object'
                WHEN held <@ ARRAY['boolean', 'datetime', 'number', 'string'] THEN
                    CASE WHEN cardinality(held) = 1 THEN held[1] ELSE 'string' END
            END;
            IF decided IS NULL THEN
                left_fields := left_fields || jsonb_build_object(
                    'field', field.name, 'type', field.field_type,
                    'kinds', to_jsonb(ARRAY(SELECT DISTINCT CASE WHEN kind = 'number_out_of_range' THEN 'number'
                                                                 ELSE kind END
                                            FROM unnest(held) AS kind ORDER BY 1)));
                IF NOT quiet THEN
                    RAISE NOTICE '0046: dataset % (%), field %: left as % (no one type takes its values), holds %',
                        target_dataset, dataset_name, field.name, field.field_type,
                        (SELECT string_agg(format('%s %s', key, value), ', ' ORDER BY key)
                         FROM jsonb_each_text(field.kinds));
                END IF;
            ELSE
                IF field.promoted AND NOT drop_indexes THEN
                    RAISE EXCEPTION USING ERRCODE = 'FR046', MESSAGE = field.name,
                        DETAIL = (unfit ->> field.name);
                END IF;
                retyped := retyped || jsonb_build_object('name', field.name, 'type_before', field.field_type,
                                                         'type_after', decided, 'promoted', field.promoted);
                repaired := repaired || jsonb_build_object('field', field.name, 'type_before', field.field_type,
                                                           'type_after', decided, 'converted', 0);
                IF NOT quiet THEN
                    RAISE NOTICE '0046: dataset % (%), field %: % becomes %, no value converted%', target_dataset,
                        dataset_name, field.name, field.field_type, decided,
                        CASE WHEN field.promoted THEN ', its index removed' ELSE '' END;
                END IF;
            END IF;
        END LOOP;
    END IF;

    -- Decided; now changed: the types, as a type change by hand changes one (a promoted field's index first).
    FOR field IN SELECT * FROM jsonb_to_recordset(retyped)
                     AS t(name TEXT, type_before TEXT, type_after TEXT, promoted BOOLEAN) LOOP
        IF field.promoted THEN
            -- The name promote gives it (routers/datasets.py, _promoted_index_name).
            index_name := 'idx_samples_meta_' || target_dataset || '_' || field.name;
            IF char_length(index_name) > 63 THEN
                index_name := 'idx_samples_meta_' || target_dataset || '_h'
                              || left(md5(target_dataset || ':' || field.name), 16);
            END IF;
            EXECUTE format('DROP INDEX IF EXISTS %I', index_name);
            UPDATE dataset_fields SET is_promoted = FALSE
            WHERE dataset_id = target_dataset AND field_name = field.name;
            DELETE FROM ann_index_rebuilds
            WHERE kind = 'field' AND dataset_id = target_dataset AND field_name = field.name;
        END IF;
        UPDATE dataset_fields SET field_type = field.type_after, display_type = NULL, overlay_config = NULL
        WHERE dataset_id = target_dataset AND field_name = field.name;
        DELETE FROM dataset_field_stats WHERE dataset_id = target_dataset AND field_name = field.name;
        changed := TRUE;
    END LOOP;

    -- And the values that convert, every field of a row in one rewrite of it, in one read of the dataset. samples is
    -- not joined to the rows found in it: that join read all of a dataset the planner had not seen for each of its
    -- rows, and by the id alone it could read every dataset.
    IF cardinality(converting_keys) > 0 THEN
        local_before := current_setting('fridge.mirror_local', TRUE);
        IF mirror THEN
            PERFORM set_config('fridge.mirror_local', target_dataset::TEXT, TRUE);
        END IF;
        EXECUTE format(
            $convert$UPDATE samples s SET %1$I = s.%1$I || (
                         SELECT jsonb_object_agg(r.field_key,
                                                 stored_value_converted(r.field_type, s.%1$I -> r.field_key))
                         FROM unnest($2::TEXT[], $3::TEXT[]) AS r(field_key, field_type)
                         WHERE s.%1$I ? r.field_key AND NOT stored_value_fits(r.field_type, s.%1$I -> r.field_key)
                           AND stored_value_converts(r.field_type, s.%1$I -> r.field_key))
                     WHERE s.dataset_id = $1 AND EXISTS (
                         SELECT 1 FROM unnest($2::TEXT[], $3::TEXT[]) AS r(field_key, field_type)
                         WHERE s.%1$I ? r.field_key AND NOT stored_value_fits(r.field_type, s.%1$I -> r.field_key)
                           AND stored_value_converts(r.field_type, s.%1$I -> r.field_key))$convert$, stored_in)
            USING target_dataset, converting_keys, converting_types;
        GET DIAGNOSTICS rewritten = ROW_COUNT;
        IF mirror THEN
            PERFORM set_config('fridge.mirror_local', COALESCE(local_before, ''), TRUE);
        END IF;
        changed := TRUE;
    END IF;

    IF changed THEN
        UPDATE datasets SET stats_need_refresh = TRUE, stats_full_refreshed_at = NULL,
                            stats_full_requests = stats_full_requests + 1
        WHERE id = target_dataset;
    END IF;
    RETURN jsonb_build_object(
        'repaired', COALESCE((SELECT jsonb_agg(entry ORDER BY entry ->> 'field')
                              FROM jsonb_array_elements(repaired) AS entry), '[]'::JSONB),
        'left', left_fields,
        'rows', rewritten);
END;
$$;
