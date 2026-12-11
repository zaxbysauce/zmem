BEGIN;

CREATE TABLE zmem_passive.write_receipt (
    principal_id text NOT NULL,
    operation_id uuid NOT NULL,
    authority_instance uuid NOT NULL,
    payload_hash bytea NOT NULL CHECK (octet_length(payload_hash) = 32),
    memory_id uuid,
    outcome text NOT NULL CHECK (outcome IN ('committed', 'quarantined')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((outcome = 'committed') = (memory_id IS NOT NULL)),
    PRIMARY KEY (principal_id, operation_id, authority_instance)
);

CREATE TABLE zmem_passive.write_quarantine (
    principal_id text NOT NULL,
    operation_id uuid NOT NULL,
    authority_instance uuid NOT NULL,
    namespace text NOT NULL,
    reason text NOT NULL CHECK (reason IN (
        'source_ref_secret_like', 'source_ref_unsafe_path', 'unredactable_secret'
    )),
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (principal_id, operation_id, authority_instance),
    FOREIGN KEY (principal_id, operation_id, authority_instance) REFERENCES zmem_passive.write_receipt
);
CREATE INDEX write_quarantine_maintenance_time ON zmem_passive.write_quarantine (created_at);

-- The writer is a trusted hub role and supplies the capture policy's
-- prepared record. Callers never supply the resolved principal.
CREATE FUNCTION zmem_passive.create_memory_v1(
    p_principal text, p_operation uuid, p_namespace text, p_content text,
    p_projection jsonb, p_expires_at timestamptz, p_expected_instance uuid DEFAULT NULL
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
DECLARE
    refused constant jsonb := '{"status":"refused"}';
    current_authority authority%ROWTYPE;
    current_grant principal_grant%ROWTYPE;
    receipt write_receipt%ROWTYPE;
    fingerprint bytea;
    new_id uuid := gen_random_uuid();
BEGIN
    IF p_principal IS NULL OR octet_length(p_principal) NOT BETWEEN 1 AND 256
        OR p_namespace IS NULL OR octet_length(p_namespace) NOT BETWEEN 1 AND 256
        OR p_operation IS NULL OR p_content IS NULL OR char_length(p_content) NOT BETWEEN 1 AND 65536
        OR jsonb_typeof(p_projection) IS DISTINCT FROM 'object' OR pg_column_size(p_projection) > 65536
        OR NOT (p_projection ?& ARRAY['type', 'tags', 'confidence', 'signal', 'valid_from',
                                      'ingestion_ts', 'taint'])
    THEN
        RETURN refused;
    END IF;

    SELECT * INTO current_authority FROM authority WHERE singleton FOR SHARE;
    IF NOT FOUND OR (p_expected_instance IS NOT NULL AND current_authority.instance_id <> p_expected_instance) THEN
        RETURN refused;
    END IF;
    SELECT * INTO current_grant FROM principal_grant
        WHERE principal_id = p_principal FOR SHARE;
    IF NOT FOUND OR current_grant.revoked OR (p_namespace = ANY(current_grant.namespaces)) IS NOT TRUE THEN
        RETURN refused;
    END IF;

    fingerprint := sha256(convert_to(jsonb_build_array(p_namespace, p_content, p_projection,
                                    extract(epoch FROM p_expires_at))::text, 'UTF8'));
    INSERT INTO write_receipt (principal_id, operation_id, authority_instance, payload_hash, memory_id, outcome)
        VALUES (p_principal, p_operation, current_authority.instance_id, fingerprint, new_id, 'committed')
        ON CONFLICT DO NOTHING;
    IF NOT FOUND THEN
        SELECT * INTO receipt FROM write_receipt
            WHERE principal_id = p_principal AND operation_id = p_operation
                AND authority_instance = current_authority.instance_id;
        IF NOT FOUND OR receipt.outcome <> 'committed' OR receipt.payload_hash <> fingerprint THEN
            RETURN refused;
        END IF;
        RETURN jsonb_build_object('status', 'committed', 'id', receipt.memory_id);
    END IF;

    INSERT INTO memory (id, namespace, content, projection, expires_at)
        VALUES (new_id, p_namespace, p_content, p_projection, p_expires_at);
    RETURN jsonb_build_object('status', 'committed', 'id', new_id);
END;
$function$;

-- Automatic capture preserves a policy-refused record for operator review.
-- Use the same receipt key as an accepted write so a retry cannot do both.
CREATE FUNCTION zmem_passive.quarantine_memory_v1(
    p_principal text, p_operation uuid, p_namespace text, p_reason text,
    p_payload jsonb, p_expected_instance uuid
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
DECLARE
    refused constant jsonb := '{"status":"refused"}';
    current_authority authority%ROWTYPE;
    current_grant principal_grant%ROWTYPE;
    receipt write_receipt%ROWTYPE;
    fingerprint bytea;
BEGIN
    IF p_principal IS NULL OR octet_length(p_principal) NOT BETWEEN 1 AND 256
        OR p_namespace IS NULL OR octet_length(p_namespace) NOT BETWEEN 1 AND 256
        OR p_operation IS NULL OR p_expected_instance IS NULL
        OR p_reason IS NULL OR p_reason NOT IN (
            'source_ref_secret_like', 'source_ref_unsafe_path', 'unredactable_secret'
        )
        OR jsonb_typeof(p_payload) IS DISTINCT FROM 'object' OR pg_column_size(p_payload) > 524288
        OR p_payload->>'namespace' IS DISTINCT FROM p_namespace
    THEN
        RETURN refused;
    END IF;

    SELECT * INTO current_authority FROM authority WHERE singleton FOR SHARE;
    IF NOT FOUND OR current_authority.instance_id <> p_expected_instance THEN
        RETURN refused;
    END IF;
    SELECT * INTO current_grant FROM principal_grant WHERE principal_id = p_principal FOR SHARE;
    IF NOT FOUND OR current_grant.revoked OR (p_namespace = ANY(current_grant.namespaces)) IS NOT TRUE THEN
        RETURN refused;
    END IF;

    fingerprint := sha256(convert_to(jsonb_build_array(p_namespace, p_reason, p_payload)::text, 'UTF8'));
    INSERT INTO write_receipt (principal_id, operation_id, authority_instance, payload_hash, outcome)
        VALUES (p_principal, p_operation, current_authority.instance_id, fingerprint, 'quarantined')
        ON CONFLICT DO NOTHING;
    IF FOUND THEN
        INSERT INTO write_quarantine (principal_id, operation_id, authority_instance, namespace, reason, payload)
            VALUES (p_principal, p_operation, current_authority.instance_id, p_namespace, p_reason,
                    jsonb_build_object('namespace', p_namespace, 'payload_hash', encode(fingerprint, 'hex')));
    ELSE
        SELECT * INTO receipt FROM write_receipt
            WHERE principal_id = p_principal AND operation_id = p_operation
                AND authority_instance = current_authority.instance_id;
        IF NOT FOUND OR receipt.outcome <> 'quarantined' OR receipt.payload_hash <> fingerprint THEN
            RETURN refused;
        END IF;
    END IF;
    RETURN jsonb_build_object('status', 'quarantined', 'reason', p_reason);
END;
$function$;

-- Quarantine telemetry has a retention horizon separate from the write
-- receipt. The retained receipt must continue rejecting changed replays.
CREATE FUNCTION zmem_passive.maintenance_quarantine_v1(p_batch integer DEFAULT 128)
RETURNS void
LANGUAGE plpgsql
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
DECLARE
    cutoff timestamptz := clock_timestamp() - interval '7 days';
BEGIN
    IF p_batch IS NULL OR p_batch NOT BETWEEN 1 AND 1000 THEN
        RAISE EXCEPTION 'invalid passive maintenance batch' USING ERRCODE = '22023';
    END IF;
    WITH old_entries AS MATERIALIZED (
        SELECT q.ctid FROM write_quarantine AS q
        WHERE q.created_at <= cutoff ORDER BY q.created_at
        LIMIT p_batch FOR UPDATE OF q SKIP LOCKED
    )
    DELETE FROM write_quarantine AS q USING old_entries AS old WHERE q.ctid = old.ctid;
END;
$function$;

REVOKE ALL ON FUNCTION zmem_passive.maintenance_quarantine_v1(integer) FROM PUBLIC;
REVOKE ALL ON TABLE zmem_passive.write_receipt FROM PUBLIC;
REVOKE ALL ON TABLE zmem_passive.write_quarantine FROM PUBLIC;
GRANT USAGE ON SCHEMA zmem_passive TO zmem_passive_writer;
GRANT EXECUTE ON FUNCTION zmem_passive.create_memory_v1(text, uuid, text, text, jsonb, timestamptz, uuid)
    TO zmem_passive_writer;
GRANT EXECUTE ON FUNCTION zmem_passive.quarantine_memory_v1(text, uuid, text, text, jsonb, uuid)
    TO zmem_passive_writer;

CREATE FUNCTION zmem_passive.authority_identity_v1() RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
    SELECT jsonb_build_object('instance', instance_id, 'generation', generation, 'abi', abi)
    FROM authority WHERE singleton;
$function$;

GRANT EXECUTE ON FUNCTION zmem_passive.authority_identity_v1()
    TO zmem_passive_runtime, zmem_passive_writer;

COMMIT;
