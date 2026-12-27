-- An object finds its image by the image's id alone. The parent key was (dataset_id, parent_id) -> samples (dataset_id,
-- id), so each of its lookups (is the image there; which objects has this image) could go by any index that starts with
-- the dataset. In a dataset the statistics had not seen since its upload, beside a large one, it took one that reads
-- all the dataset holds, for each row: deleting 4,000 images with their 8,000 objects read 54 million rows. The key is
-- parent_id -> samples (id) now, under the same name, and each lookup has one index to go to. The object's own trigger
-- (samples_set_parent) looks its image up the same way, and says alone that the two are of one dataset. The repair of
-- stored values (0046) comes with it, redefined at the end, as it looked rows of samples up by the dataset as well.
--
-- No row is written: no trigger fires, and a follower sees no change. samples is locked for the whole file: one read of
-- the table for the index, and one of each object's entry with its image for the key's check. The strongest lock is
-- taken first and once, so no step waits for a session that waits for this one; it gives up after lock_timeout rather
-- than queue behind a long reader (the runner rolls the file back; run it again). The index must be there before the
-- key: without it each sample deleted would read the whole table. Run again on a database that has it, it makes the key
-- and the functions anew, the same.
SET LOCAL lock_timeout = '2s';
LOCK TABLE samples IN ACCESS EXCLUSIVE MODE;

CREATE INDEX IF NOT EXISTS idx_samples_image_objects ON samples (parent_id) WHERE parent_id IS NOT NULL;

ALTER TABLE samples DROP CONSTRAINT IF EXISTS samples_parent_fkey,
    ADD CONSTRAINT samples_parent_fkey FOREIGN KEY (parent_id) REFERENCES samples (id) ON DELETE CASCADE;

-- The old key's index, which had an entry for each sample: one more to write, and nothing the app asks needs it.
DROP INDEX IF EXISTS idx_samples_dataset_parent;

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

-- The repair of 0046, as schema.sql has it now: it converts the values it finds in one read of a dataset. It joined
-- samples to the rows found in it, and so read a dataset the statistics had not seen once for each row it converted (a
-- text parent_id at the end of a revert). Defined here and not called: no dataset is repaired again.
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
