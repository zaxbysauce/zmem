BEGIN;

CREATE FUNCTION zmem_passive.session_snapshot_v1(
    p_principal text, p_harness text, p_session text, p_namespace text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
DECLARE
    refused constant jsonb := '{"status":"refused"}';
    current_authority authority%ROWTYPE;
    current_grant principal_grant%ROWTYPE;
    active_session session_scope%ROWTYPE;
    history jsonb;
BEGIN
    IF p_principal IS NULL OR octet_length(p_principal) NOT BETWEEN 1 AND 256
        OR p_harness IS NULL OR octet_length(p_harness) NOT BETWEEN 1 AND 64
        OR p_session IS NULL OR octet_length(p_session) NOT BETWEEN 1 AND 256
        OR p_namespace IS NULL OR octet_length(p_namespace) NOT BETWEEN 1 AND 256
    THEN
        RETURN refused;
    END IF;
    SELECT * INTO current_authority FROM authority WHERE singleton;
    IF NOT FOUND THEN
        RETURN refused;
    END IF;
    SELECT * INTO current_grant FROM principal_grant WHERE principal_id = p_principal;
    IF NOT FOUND OR current_grant.revoked OR (p_namespace = ANY(current_grant.namespaces)) IS NOT TRUE THEN
        RETURN refused;
    END IF;
    SELECT * INTO active_session FROM session_scope
        WHERE principal_id = p_principal AND harness = p_harness
            AND session_id = p_session AND authority_instance = current_authority.instance_id;
    IF NOT FOUND THEN
        RETURN '{"status":"ready","epoch":0,"delivered":[],"clipped":[]}';
    END IF;
    IF active_session.ended_at IS NOT NULL THEN
        RETURN refused;
    END IF;
    SELECT coalesce(jsonb_agg(jsonb_build_object(
               'id', recent.memory_id, 'ts', extract(epoch FROM recent.delivered_at),
               'moment', recent.moment, 'text', recent.entry_text,
               'bump_eligible', recent.bump_eligible
           ) ORDER BY recent.delivered_at, recent.memory_id), '[]'::jsonb)
    INTO history
    FROM (
        SELECT d.memory_id, d.delivered_at, d.moment, d.entry_text, d.bump_eligible
        FROM delivery AS d JOIN memory AS m ON m.id = d.memory_id
        WHERE d.principal_id = p_principal AND d.harness = p_harness AND d.session_id = p_session
            AND d.authority_instance = current_authority.instance_id
            AND d.generation = current_authority.generation AND d.session_epoch = active_session.epoch
            AND d.delivered_at > transaction_timestamp()
                                 - current_authority.delivery_window_s * interval '1 second'
            AND (m.namespace = ANY(current_grant.namespaces)) IS TRUE
        ORDER BY d.delivered_at DESC, d.memory_id
        LIMIT current_authority.delivery_cap
    ) AS recent;
    RETURN jsonb_build_object('status', 'ready', 'epoch', active_session.epoch,
                              'delivered', history, 'clipped', active_session.clipped_ids);
END;
$function$;

CREATE FUNCTION zmem_passive.bind_session_v1(
    p_principal text, p_harness text, p_session text, p_namespace text,
    p_instance uuid, p_expected_epoch bigint, p_clipped uuid[]
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
DECLARE
    refused constant jsonb := '{"status":"refused"}';
    current_grant principal_grant%ROWTYPE;
    current_authority authority%ROWTYPE;
BEGIN
    IF p_principal IS NULL OR octet_length(p_principal) NOT BETWEEN 1 AND 256
        OR p_harness IS NULL OR octet_length(p_harness) NOT BETWEEN 1 AND 64
        OR p_session IS NULL OR octet_length(p_session) NOT BETWEEN 1 AND 256
        OR p_namespace IS NULL OR octet_length(p_namespace) NOT BETWEEN 1 AND 256
        OR p_expected_epoch IS NULL OR p_expected_epoch < 0 OR p_clipped IS NULL
        OR cardinality(p_clipped) > 32 OR coalesce(array_ndims(p_clipped), 1) <> 1
        OR EXISTS (SELECT FROM unnest(p_clipped) AS clip(id) WHERE id IS NULL)
    THEN
        RETURN refused;
    END IF;
    SELECT * INTO current_authority FROM authority WHERE singleton FOR SHARE;
    IF NOT FOUND OR current_authority.instance_id IS DISTINCT FROM p_instance THEN
        RETURN refused;
    END IF;
    SELECT * INTO current_grant FROM principal_grant
        WHERE principal_id = p_principal FOR NO KEY UPDATE;
    IF NOT FOUND OR current_grant.revoked OR (p_namespace = ANY(current_grant.namespaces)) IS NOT TRUE THEN
        RETURN refused;
    END IF;

    IF NOT session_admission_open_v1(
        p_principal, p_harness, p_session, p_instance,
        clock_timestamp() - current_authority.delivery_window_s * interval '1 second',
        current_authority.max_active_sessions
    ) THEN
        RETURN refused;
    END IF;
    IF p_expected_epoch = 0 THEN
        INSERT INTO session_scope (principal_id, harness, session_id, authority_instance)
            VALUES (p_principal, p_harness, p_session, p_instance)
            ON CONFLICT DO NOTHING;
        IF NOT FOUND THEN RETURN refused; END IF;
    END IF;
    UPDATE session_scope AS s
        SET last_seen_at = clock_timestamp(),
            clipped_ids = ARRAY(
                SELECT id FROM unnest(p_clipped || s.clipped_ids) WITH ORDINALITY AS clip(id, seq)
                GROUP BY id ORDER BY min(seq) LIMIT current_authority.delivery_cap
            )
        WHERE s.principal_id = p_principal AND s.harness = p_harness AND s.session_id = p_session
            AND s.authority_instance = p_instance AND s.ended_at IS NULL
            AND s.epoch = greatest(1, p_expected_epoch);
    IF NOT FOUND THEN
        RETURN refused;
    END IF;
    RETURN '{"status":"bound"}';
END;
$function$;

CREATE FUNCTION zmem_passive.clear_session_v1(
    p_principal text, p_harness text, p_session text, p_namespace text, p_terminal boolean,
    p_expected_instance uuid DEFAULT NULL
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
DECLARE
    refused constant jsonb := '{"status":"refused"}';
    current_grant principal_grant%ROWTYPE;
    current_authority authority%ROWTYPE;
BEGIN
    IF p_principal IS NULL OR octet_length(p_principal) NOT BETWEEN 1 AND 256
        OR p_harness IS NULL OR octet_length(p_harness) NOT BETWEEN 1 AND 64
        OR p_session IS NULL OR octet_length(p_session) NOT BETWEEN 1 AND 256
        OR p_namespace IS NULL OR octet_length(p_namespace) NOT BETWEEN 1 AND 256
        OR p_terminal IS NULL
    THEN
        RETURN refused;
    END IF;
    SELECT * INTO current_authority FROM authority WHERE singleton FOR SHARE;
    IF NOT FOUND OR (p_expected_instance IS NOT NULL AND current_authority.instance_id <> p_expected_instance) THEN
        RETURN refused;
    END IF;
    SELECT * INTO current_grant FROM principal_grant
        WHERE principal_id = p_principal FOR NO KEY UPDATE;
    IF NOT FOUND OR current_grant.revoked OR (p_namespace = ANY(current_grant.namespaces)) IS NOT TRUE THEN
        RETURN refused;
    END IF;

    IF NOT EXISTS (
        SELECT FROM session_scope AS s
        WHERE s.principal_id = p_principal AND s.harness = p_harness AND s.session_id = p_session
            AND s.authority_instance = current_authority.instance_id
    ) AND NOT session_admission_open_v1(
        p_principal, p_harness, p_session, current_authority.instance_id,
        clock_timestamp() - current_authority.delivery_window_s * interval '1 second',
        current_authority.max_active_sessions
    ) THEN
        RETURN refused;
    END IF;

    INSERT INTO session_scope AS s (principal_id, harness, session_id, authority_instance, epoch, ended_at)
        VALUES (p_principal, p_harness, p_session, current_authority.instance_id, 2,
                CASE WHEN p_terminal THEN clock_timestamp() END)
        ON CONFLICT (principal_id, harness, session_id, authority_instance) DO UPDATE
        SET epoch = s.epoch + 1, clipped_ids = ARRAY[]::uuid[], last_seen_at = clock_timestamp(),
            ended_at = CASE WHEN p_terminal THEN clock_timestamp() END
        WHERE s.ended_at IS NULL;
    UPDATE reservation AS r SET text_pending = false
        WHERE r.principal_id = p_principal AND r.harness = p_harness
            AND r.session_id = p_session AND r.authority_instance = current_authority.instance_id
            AND r.text_pending;
    UPDATE reservation_row AS rr SET entry_text = ''
        FROM reservation AS r
        WHERE rr.reservation_id = r.id AND rr.entry_text <> ''
            AND r.principal_id = p_principal AND r.harness = p_harness
            AND r.session_id = p_session AND r.authority_instance = current_authority.instance_id;
    DELETE FROM delivery AS d
        WHERE d.principal_id = p_principal AND d.harness = p_harness AND d.session_id = p_session
            AND d.authority_instance = current_authority.instance_id;
    RETURN '{"status":"cleared"}';
END;
$function$;

GRANT EXECUTE ON FUNCTION zmem_passive.session_snapshot_v1(text, text, text, text) TO zmem_passive_runtime;
GRANT EXECUTE ON FUNCTION zmem_passive.bind_session_v1(text, text, text, text, uuid, bigint, uuid[])
    TO zmem_passive_runtime;
GRANT EXECUTE ON FUNCTION zmem_passive.clear_session_v1(text, text, text, text, boolean, uuid)
    TO zmem_passive_runtime;

COMMIT;
