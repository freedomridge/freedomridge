-- Stored values fit their field's type (rule 2.1 of the contract "a write keeps a field's type"; docs/UPGRADING.md).
-- Until this release a value of another kind than its field's type was stored as sent, and a type change by hand
-- rewrote none. Once, now, every dataset's stored values are made to fit (repair_stored_values, below): a value that
-- converts is converted where it lies; a field whose values another type takes as they are takes that type; a field
-- that no one type takes (a list beside texts) is left as it is and named. Its NOTICEs, which the runner prints, say
-- what it did, a line a field.
--
-- It reads every sample of every dataset (about 70 microseconds a sample of 50 fields, measured) and rewrites only the
-- rows that hold a value to convert (about 0.2 ms, 14 KB of WAL and 1.7 KB of table and indexes a row, until VACUUM
-- reuses the space). With data checksums on, its reading also writes to WAL the page of each row not read since it was
-- written, up to the size of samples on a database loaded since its last VACUUM; on a long-lived one, next to
-- nothing (less than 1 MB measured, a second run in a row with nothing to repair). Run it with the app stopped
-- (docs/UPGRADING.md): a promoted field that changes type has its index dropped plainly, which takes ACCESS EXCLUSIVE
-- on samples for a moment. Its changes to a followed dataset are logged by the rows' own triggers, so every follower
-- fetches them; nothing here turns a trigger off. A dataset being deleted is passed over. Run again, it finds nothing
-- to do.
--
-- The functions are made here as in schema.sql, the same bodies (backend/tests/test_schema_check.py holds them
-- equal): the runner applies functions.sql only after the migrations, so this file has to make them itself.
SET LOCAL lock_timeout = '2s';

-- (0046) Stored values fit their field's type (rule 2.1 of "a write keeps a field's type"). The write's own answers
-- (backend/field_registry.py: value_type, fits, converted, validate_metadata's range; backend/datetimes.py:
-- parse_instant) written in SQL, for the repair below and a type change by hand (backend/field_types.py), and proved
-- equal to Python's on one corpus (backend/tests/test_stored_values_fit_proof.py).

-- The metadata keys that are no field (infer_fields skips them): field_registry.SYSTEM_FIELDS and
-- RESERVED_METADATA_KEYS. A test holds the list equal to Python's sets.
CREATE OR REPLACE FUNCTION stored_value_skipped_keys() RETURNS TEXT[]
LANGUAGE SQL IMMUTABLE PARALLEL SAFE AS $$
    SELECT ARRAY['__classification_fields__', '__cuboid_fields__', '__detection_fields__', '__heatmap_fields__',
                 '__keypoint_fields__', '__mask_overlay_fields__', '__polyline_fields__', '__probability_fields__',
                 'created_at', 'dataset_id', 'detections.label', 'filepath', 'ground_truth.label', 'id',
                 'last_modified_at', 'media_type', 'polygons.label', 'predictions.label', 'segmentation.labels',
                 'tags']::TEXT[]
$$;

-- What kind of value a stored JSON value is, as value_type reads it: number, boolean, datetime (a text the datetime
-- rule reads as an instant within years 1 to 9999, where Python's datetime holds it: parse_instant gives nothing
-- past that, where metadata_instant_v1 still answers), string, list or object; NULL for null. A number no 64-bit
-- float holds (1e400) is a number to the database and refused by a write (validate_metadata): number_out_of_range,
-- which no type takes.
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

-- Whether a field of field_type takes a stored value as it is (fits): null fits every type and a field with no type
-- takes anything a write takes; a text field takes any single value (a text, a number, true or false); every other
-- type takes its own kind. A number no float holds fits nothing, as a write refuses it. One look at the value's JSON
-- type, and a number's size or a datetime's instant read only where they decide: the repair asks this of every value.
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

-- Whether rule 1.2 converts a stored value that does not fit field_type (converted): into a number field, a text
-- written as a plain decimal number whose number a float holds (a text with a point that rounds to zero does, as
-- Python reads it); into a yes/no field, exactly "true" and "false". Nothing else converts.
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

-- base ^ exponent for a whole base and a whole exponent of 0 or more, exactly (numeric multiplication of whole numbers
-- keeps every digit).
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

-- The digits Python's repr writes for a float (its shortest form): the fewest significant digits whose decimal number
-- reads back as this float, and of those the closest to it, a tie to the even digit. A decimal number exactly halfway
-- to the next float reads back as the float whose last bit is 0, so that float's halfway points count as its own.
-- PostgreSQL's own shortest output (Ryu) leaves those halfway points out for large exponents and then writes a digit
-- more than Python does now and then ("539262608338954359.26": 5.3926260833895437e17 where Python writes
-- 5.392626083389544e17), so the digits are found here, exactly: the float's bits (float8send), and every number below
-- times 10^scale, a whole number. Answers the absolute value, with no trailing zero.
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

-- What a stored value that converts to field_type is stored as (NULL where it does not convert), in the form a
-- write stores it (rule 1.2): the server stores a number as Python's json.dumps writes it, read back by jsonb. A
-- text of whole digits is that number exactly; a text with a point is the nearest 64-bit float, in the digits of
-- Python's repr (stored_value_shortest), which keeps ".0" on a whole float below 1e16: "4.0" stays 4.0, "4.50" is
-- 4.5, "-0.0" is 0.0.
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

-- The repair (rule 2.1): the stored values of one dataset's fields made to fit their types. Run once for every
-- dataset when a database comes to this release (migration 0046), and inside every version restore
-- (routers/versions.py), so a restored dataset ends as the repair leaves one. The fields are the registered metadata
-- fields but for the keys that are no field; on a mirror only its own (@local.) fields, whose values are in
-- local_metadata under the name after the prefix: the primary's fields are the primary's to repair, and its repair
-- reaches the mirror by the sync (the rows' own triggers log every change for a followed dataset). For each field,
-- first decided on its values as stored, those that are not null, and only then changed:
--   1. every value fits the field's type or converts to it: the type stays, and each value that converts is
--      converted where it lies (stored_value_converted). A field whose values all fit is not touched;
--   2. else one type takes every value as stored: the field takes it, the type a first write of those values would
--      give (the kind they share, string for single values of more than one kind), and no value is touched, a "4"
--      in a field that becomes text included. As a type change by hand: display type, overlay and statistics
--      forgotten; a promoted field's index removed first (drop_indexes), or, where an index must not be dropped
--      (inside a restore), the whole of it refused with SQLSTATE FR046 (the field, and in DETAIL how many values do
--      not fit);
--   3. else no type takes them all (a list or an object beside values of another sort, a number no float holds):
--      the field is left, its record and every value, and named with what it holds.
-- A record that says unknown over stored values goes by 2 or 3. A dataset whose values or types it changed is asked
-- a full statistics refresh. It says what it does by NOTICEs that begin 0046: (none when quiet) and answers
-- {"repaired": [{"field", "type_before", "type_after", "converted"}], "left": [{"field", "type", "kinds"}],
-- "rows": the rows rewritten}. It changes nothing a second time. A dataset being deleted is passed over.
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

    -- And the values that convert, every field of a row in one rewrite of it.
    IF cardinality(converting_keys) > 0 THEN
        local_before := current_setting('fridge.mirror_local', TRUE);
        IF mirror THEN
            PERFORM set_config('fridge.mirror_local', target_dataset::TEXT, TRUE);
        END IF;
        EXECUTE format(
            $convert$UPDATE samples s SET %1$I = s.%1$I || c.changes
                     FROM (SELECT s2.id,
                                  jsonb_object_agg(r.field_key,
                                                   stored_value_converted(r.field_type, s2.%1$I -> r.field_key))
                                      AS changes
                           FROM samples s2
                           JOIN unnest($2::TEXT[], $3::TEXT[]) AS r(field_key, field_type)
                             ON s2.%1$I ? r.field_key
                           WHERE s2.dataset_id = $1
                             AND NOT stored_value_fits(r.field_type, s2.%1$I -> r.field_key)
                             AND stored_value_converts(r.field_type, s2.%1$I -> r.field_key)
                           GROUP BY s2.id) c
                     WHERE s.id = c.id AND s.dataset_id = $1$convert$, stored_in)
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

DO $$
DECLARE
    dataset RECORD;
    answer JSONB;
    read_count INT := 0;
    repaired_count INT := 0;
    left_count INT := 0;
    rows_count BIGINT := 0;
BEGIN
    FOR dataset IN SELECT id FROM datasets WHERE NOT deleting ORDER BY id LOOP
        answer := repair_stored_values(dataset.id);
        read_count := read_count + 1;
        repaired_count := repaired_count + jsonb_array_length(answer -> 'repaired');
        left_count := left_count + jsonb_array_length(answer -> 'left');
        rows_count := rows_count + (answer ->> 'rows')::BIGINT;
    END LOOP;
    RAISE NOTICE '0046: datasets read: %; fields repaired: % (rows rewritten: %); fields left as they are: %',
        read_count, repaired_count, rows_count, left_count;
END;
$$;
