BEGIN;

-- Preserve the existing candidate API and grants. The marker comes from the
-- stored cutoff, including cutoffs already in the past.
CREATE OR REPLACE FUNCTION zmem_passive.add_candidates_v1(
    p_principal text, p_namespace text, p_instance uuid, p_after bigint
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
DECLARE
    rows jsonb;
BEGIN
    IF p_after IS NULL OR p_after < 0
        OR NOT lock_add_scope_v1(p_principal, p_namespace, p_instance)
    THEN RETURN '{"status":"refused"}'; END IF;
    SELECT coalesce(jsonb_agg(to_jsonb(c) ORDER BY c."order"), '[]'::jsonb)
        INTO rows FROM (
            SELECT id, content, projection, add_order AS "order",
                encode(add_embedding, 'hex') AS embedding, add_embedding_space AS embedding_space,
                expires_at IS NOT NULL AS expiring
            FROM memory
            WHERE namespace = p_namespace AND NOT superseded AND add_order > p_after
            ORDER BY add_order LIMIT 16
        ) c;
    IF pg_column_size(rows) > 8388608 THEN RETURN '{"status":"refused"}'; END IF;
    RETURN jsonb_build_object('status', 'ready', 'rows', rows);
END;
$function$;

COMMIT;
