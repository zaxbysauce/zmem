BEGIN;

-- Read only the ordinary-add receipt. A missing or unauthorized receipt never
-- establishes that the original write was rejected.
CREATE FUNCTION zmem_passive.resolve_add_v1(
    p_principal text, p_namespace text, p_instance uuid, p_operation uuid
) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
    SELECT coalesce((
        SELECT jsonb_build_object(
            'outcome', 'committed',
            'id', receipt.memory_id,
            'result', receipt.add_response->'response'->>'result'
        )
        FROM write_receipt AS receipt
        JOIN authority AS current_authority
            ON current_authority.singleton AND current_authority.instance_id = receipt.authority_instance
        JOIN principal_grant AS scope
            ON scope.principal_id = receipt.principal_id AND NOT scope.revoked
            AND p_namespace = ANY(scope.namespaces)
        WHERE receipt.principal_id = p_principal
            AND receipt.operation_id = p_operation
            AND receipt.authority_instance = p_instance
            AND receipt.add_namespace = p_namespace
            AND receipt.outcome = 'committed'
            AND receipt.memory_id IS NOT NULL
            AND receipt.add_response->'response'->>'result' IN ('stored', 'deduped')
    ), '{"outcome":"unknown"}'::jsonb);
$function$;

REVOKE ALL ON FUNCTION zmem_passive.resolve_add_v1(text,text,uuid,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION zmem_passive.resolve_add_v1(text,text,uuid,uuid) TO zmem_passive_writer;

COMMIT;
