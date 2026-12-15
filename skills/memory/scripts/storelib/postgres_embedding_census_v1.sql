BEGIN;

CREATE FUNCTION zmem_passive.embedding_census_v1(
    p_principal text, p_namespace text, p_instance uuid DEFAULT NULL,
    p_generation bigint DEFAULT NULL, p_grant uuid DEFAULT NULL, p_epoch bigint DEFAULT NULL
) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
DECLARE
    a authority%ROWTYPE;
    g principal_grant%ROWTYPE;
    cutoff timestamptz := transaction_timestamp();
    total bigint;
    embedded bigint;
BEGIN
    IF p_principal IS NULL OR octet_length(p_principal) NOT BETWEEN 1 AND 256
        OR p_namespace IS NULL OR octet_length(p_namespace) NOT BETWEEN 1 AND 256
        OR pg_is_in_recovery()
    THEN
        RETURN '{"status":"refused"}';
    END IF;
    SELECT * INTO a FROM authority WHERE singleton;
    IF NOT FOUND THEN RETURN '{"status":"refused"}'; END IF;
    SELECT * INTO g FROM principal_grant WHERE principal_id = p_principal;
    IF NOT FOUND OR g.revoked OR (p_namespace = ANY(g.namespaces)) IS NOT TRUE THEN
        RETURN '{"status":"refused"}';
    END IF;
    IF p_instance IS NOT NULL THEN
        IF (a.instance_id, a.generation, g.grant_id, g.epoch)
            IS DISTINCT FROM (p_instance, p_generation, p_grant, p_epoch) THEN
            RETURN '{"status":"refused"}';
        END IF;
        RETURN '{"status":"ready"}';
    END IF;
    IF p_generation IS NOT NULL OR p_grant IS NOT NULL OR p_epoch IS NOT NULL
        OR current_setting('transaction_isolation') <> 'repeatable read'
        OR current_setting('transaction_read_only') <> 'on'
    THEN
        RETURN '{"status":"refused"}';
    END IF;
    SELECT count(*), count(*) FILTER (WHERE add_embedding IS NOT NULL)
      INTO total, embedded FROM memory
     WHERE namespace = p_namespace AND NOT superseded
       AND (expires_at IS NULL OR expires_at > cutoff);
    RETURN jsonb_build_object(
        'status', 'ready', 'instance', a.instance_id, 'generation', a.generation,
        'grant_id', g.grant_id, 'grant_epoch', g.epoch, 'namespace', p_namespace,
        'expiry_cutoff', cutoff, 'active_rows', total,
        'with_stored_embedding', embedded, 'without_stored_embedding', total - embedded,
        'vector_index_coverage', 'unsupported', 'embedding_payload_integrity', 'unchecked');
END;
$function$;

REVOKE ALL ON FUNCTION zmem_passive.embedding_census_v1(text, text, uuid, bigint, uuid, bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION zmem_passive.embedding_census_v1(text, text, uuid, bigint, uuid, bigint)
    TO zmem_passive_runtime;
COMMIT;
