BEGIN;

CREATE TABLE zmem_passive.memory_evidence (
    memory_id uuid NOT NULL REFERENCES zmem_passive.memory(id) ON DELETE CASCADE,
    evidence_id text COLLATE "C" NOT NULL CHECK (octet_length(evidence_id) BETWEEN 1 AND 256),
    PRIMARY KEY (memory_id, evidence_id)
);
REVOKE ALL ON TABLE zmem_passive.memory_evidence FROM PUBLIC;

CREATE FUNCTION zmem_passive.recent_v1(
    p_principal text, p_namespace text, p_scope text[], p_instance uuid,
    p_generation bigint, p_grant_id uuid, p_grant_epoch bigint, p_rows jsonb, p_visible uuid[]
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
DECLARE
    refused constant jsonb := '{"status":"refused"}';
    current_grant principal_grant%ROWTYPE;
    current_authority authority%ROWTYPE;
    observed_at timestamptz;
    evidence jsonb;
BEGIN
    IF p_principal IS NULL OR octet_length(p_principal) NOT BETWEEN 1 AND 256
        OR p_namespace IS NULL OR octet_length(p_namespace) NOT BETWEEN 1 AND 256
        OR p_scope IS NULL OR cardinality(p_scope) NOT BETWEEN 1 AND 128
        OR array_position(p_scope, NULL) IS NOT NULL OR (p_namespace = ANY(p_scope)) IS NOT TRUE
        OR jsonb_typeof(p_rows) IS DISTINCT FROM 'array' OR pg_column_size(p_rows) > 65536
        OR p_visible IS NULL OR cardinality(p_visible) > 103 OR array_position(p_visible, NULL) IS NOT NULL
    THEN RETURN refused; END IF;
    IF jsonb_array_length(p_rows) > 103 OR EXISTS (
        SELECT FROM jsonb_array_elements(p_rows) AS rows(item)
        WHERE jsonb_typeof(item) IS DISTINCT FROM 'object'
            OR jsonb_typeof(item->'id') IS DISTINCT FROM 'string'
            OR NOT pg_input_is_valid(item->>'id', 'uuid')
            OR jsonb_typeof(item->'revision') IS DISTINCT FROM 'number'
            OR NOT pg_input_is_valid(item->>'revision', 'bigint')
            OR jsonb_typeof(item->'namespace') IS DISTINCT FROM 'string'
            OR ((item->>'namespace') = ANY(p_scope)) IS NOT TRUE
    ) THEN RETURN refused; END IF;
    IF (SELECT count(*) <> count(DISTINCT (item->>'id')::uuid)
        FROM jsonb_array_elements(p_rows) AS rows(item)) OR NOT p_visible <@ ARRAY(
            SELECT (item->>'id')::uuid FROM jsonb_array_elements(p_rows) AS rows(item)
        ) THEN RETURN refused; END IF;

    SELECT * INTO current_authority FROM authority WHERE singleton FOR SHARE;
    IF NOT FOUND OR current_authority.instance_id IS DISTINCT FROM p_instance
        OR current_authority.generation IS DISTINCT FROM p_generation THEN RETURN refused; END IF;
    SELECT * INTO current_grant FROM principal_grant WHERE principal_id = p_principal FOR SHARE;
    IF NOT FOUND OR current_grant.revoked OR current_grant.grant_id IS DISTINCT FROM p_grant_id
        OR current_grant.epoch IS DISTINCT FROM p_grant_epoch
        OR (p_scope <@ current_grant.namespaces) IS NOT TRUE THEN RETURN refused; END IF;

    -- Acquire write locks in the canonical order before validation. Upgrading
    -- shared locks on the same selection would deadlock concurrent reads.
    PERFORM m.id FROM memory AS m
        JOIN jsonb_array_elements(p_rows) AS rows(item) ON m.id = (rows.item->>'id')::uuid
        ORDER BY m.id FOR UPDATE OF m;
    observed_at := clock_timestamp();
    IF EXISTS (
        SELECT FROM jsonb_array_elements(p_rows) AS rows(item)
        LEFT JOIN memory AS m ON m.id = (rows.item->>'id')::uuid
        WHERE m.id IS NULL OR m.namespace <> rows.item->>'namespace'
            OR m.superseded OR m.revision <> (rows.item->>'revision')::bigint
    ) THEN RETURN '{"status":"refused","reason":"stale_selection"}'; END IF;
    IF EXISTS (
        SELECT FROM jsonb_array_elements(p_rows) AS rows(item)
        JOIN memory AS m ON m.id = (rows.item->>'id')::uuid
        WHERE CASE WHEN m.projection ? 'retrieval_count' THEN
                CASE WHEN jsonb_typeof(m.projection->'retrieval_count') = 'number'
                    AND pg_input_is_valid(m.projection->>'retrieval_count', 'bigint')
                    THEN (m.projection->>'retrieval_count')::bigint NOT BETWEEN 0 AND 9223372036854775806
                    ELSE true END
                ELSE false END
    ) THEN RETURN refused; END IF;

    -- Match the canonical evidence read's bounded prefix and look-ahead.
    SELECT coalesce(jsonb_object_agg(visible.id, ARRAY(
        SELECT e.evidence_id FROM memory_evidence AS e
        WHERE e.memory_id = visible.id ORDER BY e.evidence_id LIMIT 257
    )), '{}'::jsonb) INTO evidence FROM (SELECT DISTINCT unnest(p_visible) AS id) AS visible;

    UPDATE memory AS m SET projection = jsonb_set(
        jsonb_set(m.projection, '{retrieval_count}',
            to_jsonb(coalesce((m.projection->>'retrieval_count')::bigint, 0) + 1)),
        '{last_retrieved}', to_jsonb(to_char(observed_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')))
    FROM jsonb_array_elements(p_rows) AS rows(item)
    WHERE m.id = (rows.item->>'id')::uuid;
    RETURN jsonb_build_object('status', 'verified', 'evidence', evidence);
END;
$function$;

GRANT EXECUTE ON FUNCTION zmem_passive.recent_v1(text, text, text[], uuid, bigint, uuid, bigint, jsonb, uuid[])
    TO zmem_passive_runtime;
COMMIT;
