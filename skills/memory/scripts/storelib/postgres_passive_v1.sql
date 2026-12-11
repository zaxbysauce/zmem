BEGIN;

CREATE SCHEMA zmem_passive;
REVOKE ALL ON SCHEMA zmem_passive FROM PUBLIC;
-- This dedicated owner must not publish new definer routines by default.
ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;

CREATE TABLE zmem_passive.authority (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    instance_id uuid NOT NULL DEFAULT gen_random_uuid(),
    abi smallint NOT NULL DEFAULT 1 CHECK (abi = 1),
    generation bigint NOT NULL DEFAULT 1 CHECK (generation > 0),
    delivery_window_s integer NOT NULL DEFAULT 21600 CHECK (delivery_window_s BETWEEN 1 AND 86400),
    delivery_cap integer NOT NULL DEFAULT 256 CHECK (delivery_cap BETWEEN 1 AND 4096),
    max_active_sessions integer NOT NULL DEFAULT 128 CHECK (max_active_sessions BETWEEN 1 AND 4096)
);
INSERT INTO zmem_passive.authority DEFAULT VALUES;

CREATE TABLE zmem_passive.principal_grant (
    principal_id text PRIMARY KEY CHECK (octet_length(principal_id) BETWEEN 1 AND 256),
    namespaces text[] NOT NULL CHECK (array_position(namespaces, NULL) IS NULL),
    grant_id uuid NOT NULL DEFAULT gen_random_uuid(),
    revoked boolean NOT NULL DEFAULT false,
    epoch bigint NOT NULL DEFAULT 1 CHECK (epoch > 0)
);

CREATE TABLE zmem_passive.memory (
    id uuid PRIMARY KEY,
    namespace text NOT NULL CHECK (octet_length(namespace) BETWEEN 1 AND 256),
    content text NOT NULL,
    revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
    expires_at timestamptz,
    superseded boolean NOT NULL DEFAULT false,
    surfaced_count bigint NOT NULL DEFAULT 0 CHECK (surfaced_count >= 0),
    last_surfaced timestamptz
);

CREATE TABLE zmem_passive.session_scope (
    principal_id text NOT NULL,
    harness text NOT NULL,
    session_id text NOT NULL,
    authority_instance uuid NOT NULL,
    epoch bigint NOT NULL DEFAULT 1 CHECK (epoch > 0),
    ended_at timestamptz,
    clipped_ids uuid[] NOT NULL DEFAULT ARRAY[]::uuid[],
    last_seen_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (principal_id, harness, session_id, authority_instance)
);

CREATE INDEX active_session_principal
    ON zmem_passive.session_scope(principal_id, authority_instance, last_seen_at)
    WHERE ended_at IS NULL;

CREATE FUNCTION zmem_passive.session_admission_open_v1(
    p_principal text, p_harness text, p_session text, p_instance uuid,
    p_active_since timestamptz, p_max_sessions integer
) RETURNS boolean
LANGUAGE sql
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
    SELECT EXISTS (
        SELECT FROM session_scope
        WHERE principal_id = p_principal AND harness = p_harness AND session_id = p_session
            AND authority_instance = p_instance AND ended_at IS NULL AND last_seen_at >= p_active_since
    ) OR (
        SELECT count(*) FROM session_scope
        WHERE principal_id = p_principal AND authority_instance = p_instance
            AND ended_at IS NULL AND last_seen_at >= p_active_since
    ) < p_max_sessions;
$function$;

CREATE TABLE zmem_passive.reservation (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    principal_id text NOT NULL,
    harness text NOT NULL,
    session_id text NOT NULL,
    namespace text NOT NULL,
    authority_instance uuid NOT NULL,
    generation bigint NOT NULL,
    session_epoch bigint NOT NULL,
    grant_id uuid NOT NULL,
    grant_epoch bigint NOT NULL,
    expires_at timestamptz NOT NULL,
    text_pending boolean NOT NULL DEFAULT true
);
CREATE INDEX reservation_principal_expiry ON zmem_passive.reservation (principal_id, expires_at);
CREATE INDEX reservation_maintenance_expiry ON zmem_passive.reservation (expires_at, id);
CREATE INDEX reservation_pending_text_expiry ON zmem_passive.reservation (expires_at, id)
    WHERE text_pending;
CREATE INDEX reservation_session ON zmem_passive.reservation
    (principal_id, harness, session_id, authority_instance);

CREATE TABLE zmem_passive.reservation_row (
    reservation_id uuid NOT NULL REFERENCES zmem_passive.reservation(id) ON DELETE CASCADE,
    ordinal integer NOT NULL,
    memory_id uuid NOT NULL,
    namespace text NOT NULL,
    revision bigint NOT NULL,
    bump boolean NOT NULL,
    entry_text text NOT NULL,
    moment text NOT NULL,
    PRIMARY KEY (reservation_id, ordinal),
    UNIQUE (reservation_id, memory_id)
);
CREATE INDEX reservation_row_retained ON zmem_passive.reservation_row(reservation_id)
    WHERE entry_text <> '';

CREATE TABLE zmem_passive.delivery (
    principal_id text NOT NULL,
    harness text NOT NULL,
    session_id text NOT NULL,
    memory_id uuid NOT NULL,
    generation bigint NOT NULL,
    authority_instance uuid NOT NULL,
    session_epoch bigint NOT NULL,
    delivered_at timestamptz NOT NULL,
    entry_text text NOT NULL,
    moment text NOT NULL,
    bump_eligible boolean NOT NULL,
    PRIMARY KEY (principal_id, harness, session_id, authority_instance, session_epoch, generation, memory_id)
);

CREATE INDEX delivery_maintenance_time ON zmem_passive.delivery (delivered_at);

CREATE TABLE zmem_passive.ack_receipt (
    reservation_id uuid PRIMARY KEY REFERENCES zmem_passive.reservation(id) ON DELETE CASCADE,
    result jsonb NOT NULL,
    recorded_at timestamptz NOT NULL
);

CREATE FUNCTION zmem_passive.set_grant_v1(
    p_principal text, p_namespaces text[], p_revoked boolean
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
DECLARE
    new_epoch bigint;
BEGIN
    IF p_principal IS NULL OR octet_length(p_principal) NOT BETWEEN 1 AND 256
        OR p_namespaces IS NULL OR cardinality(p_namespaces) > 128
        OR coalesce(array_ndims(p_namespaces), 1) <> 1 OR p_revoked IS NULL
        OR EXISTS (SELECT FROM unnest(p_namespaces) AS n(value)
                   WHERE value IS NULL OR octet_length(value) NOT BETWEEN 1 AND 256)
    THEN
        RAISE EXCEPTION 'invalid passive authority grant'
            USING ERRCODE = '22023';
    END IF;

    PERFORM 1 FROM authority WHERE singleton FOR SHARE;
    INSERT INTO principal_grant AS grants (principal_id, namespaces, revoked)
        VALUES (p_principal, p_namespaces, p_revoked)
        ON CONFLICT (principal_id) DO UPDATE
        SET namespaces = excluded.namespaces, revoked = excluded.revoked, epoch = grants.epoch + 1
        RETURNING epoch INTO new_epoch;
    RETURN new_epoch;
END;
$function$;

CREATE FUNCTION zmem_passive.reserve_v1(
    p_principal text, p_harness text, p_session text, p_namespace text,
    p_items jsonb, p_ttl_ms integer
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
DECLARE
    refused constant jsonb := '{"status":"refused"}';
    active_authority authority%ROWTYPE;
    active_grant principal_grant%ROWTYPE;
    reservation_key uuid;
    session_epoch_at_lock bigint;
    current_time_at_lock timestamptz;
BEGIN
    IF p_principal IS NULL OR octet_length(p_principal) NOT BETWEEN 1 AND 256
        OR p_harness IS NULL OR octet_length(p_harness) NOT BETWEEN 1 AND 64
        OR p_session IS NULL OR octet_length(p_session) NOT BETWEEN 1 AND 256
        OR p_namespace IS NULL OR octet_length(p_namespace) NOT BETWEEN 1 AND 256
        OR p_ttl_ms IS NULL OR p_ttl_ms NOT BETWEEN 1 AND 120000
        OR jsonb_typeof(p_items) IS DISTINCT FROM 'array'
        OR pg_column_size(p_items) > 65536
    THEN
        RETURN refused;
    END IF;
    IF jsonb_array_length(p_items) NOT BETWEEN 1 AND 32 THEN
        RETURN refused;
    END IF;
    IF EXISTS (
        SELECT FROM jsonb_array_elements(p_items) AS rows(item)
        WHERE jsonb_typeof(item) IS DISTINCT FROM 'object'
            OR jsonb_typeof(item->'id') IS DISTINCT FROM 'string'
            OR NOT pg_input_is_valid(item->>'id', 'uuid')
            OR jsonb_typeof(item->'revision') IS DISTINCT FROM 'number'
            OR NOT pg_input_is_valid(item->>'revision', 'bigint')
            OR jsonb_typeof(item->'bump') IS DISTINCT FROM 'boolean'
            OR (item ? 'text' AND (jsonb_typeof(item->'text') IS DISTINCT FROM 'string'
                                   OR octet_length(item->>'text') > 16384))
            OR (item ? 'moment' AND (jsonb_typeof(item->'moment') IS DISTINCT FROM 'string'
                                     OR octet_length(item->>'moment') > 64))
    ) THEN
        RETURN refused;
    END IF;
    IF (SELECT count(DISTINCT (item->>'id')::uuid)
        FROM jsonb_array_elements(p_items) AS rows(item)) <> jsonb_array_length(p_items)
    THEN
        RETURN refused;
    END IF;

    SELECT * INTO active_authority FROM authority WHERE singleton FOR SHARE;
    IF NOT FOUND THEN
        RETURN refused;
    END IF;
    -- Serialize reservation admission for a principal without excluding other principals.
    SELECT * INTO active_grant FROM principal_grant
        WHERE principal_id = p_principal FOR NO KEY UPDATE;
    IF NOT FOUND OR active_grant.revoked OR (p_namespace = ANY(active_grant.namespaces)) IS NOT TRUE THEN
        RETURN refused;
    END IF;

    IF NOT session_admission_open_v1(
        p_principal, p_harness, p_session, active_authority.instance_id,
        clock_timestamp() - active_authority.delivery_window_s * interval '1 second',
        active_authority.max_active_sessions
    ) THEN
        RETURN refused;
    END IF;
    INSERT INTO session_scope AS s (principal_id, harness, session_id, authority_instance)
        VALUES (p_principal, p_harness, p_session, active_authority.instance_id)
        ON CONFLICT (principal_id, harness, session_id, authority_instance)
        DO UPDATE SET last_seen_at = clock_timestamp() WHERE s.ended_at IS NULL
        RETURNING epoch INTO session_epoch_at_lock;
    IF NOT FOUND THEN
        RETURN refused;
    END IF;

    PERFORM m.id FROM memory AS m
        JOIN jsonb_array_elements(p_items) AS rows(item) ON m.id = (rows.item->>'id')::uuid
        ORDER BY m.id FOR SHARE OF m;
    current_time_at_lock := clock_timestamp();
    IF (SELECT count(*) FROM reservation AS r
        WHERE r.principal_id = p_principal AND r.expires_at > current_time_at_lock
            AND NOT EXISTS (SELECT FROM ack_receipt AS a WHERE a.reservation_id = r.id)
       ) >= 128
    THEN
        RETURN refused;
    END IF;
    IF EXISTS (
        SELECT FROM jsonb_array_elements(p_items) AS rows(item)
        LEFT JOIN memory AS m ON m.id = (rows.item->>'id')::uuid
        WHERE m.id IS NULL OR (m.namespace = ANY(active_grant.namespaces)) IS NOT TRUE
            OR m.superseded OR m.revision <> (rows.item->>'revision')::bigint
            OR m.expires_at <= current_time_at_lock
    ) THEN
        RETURN refused;
    END IF;

    INSERT INTO reservation (principal_id, harness, session_id, namespace,
                             authority_instance, generation, session_epoch, grant_id, grant_epoch, expires_at)
        VALUES (p_principal, p_harness, p_session, p_namespace, active_authority.instance_id,
                active_authority.generation, session_epoch_at_lock, active_grant.grant_id, active_grant.epoch,
                current_time_at_lock + p_ttl_ms * interval '1 millisecond')
        RETURNING id INTO reservation_key;
    INSERT INTO reservation_row
        (reservation_id, ordinal, memory_id, namespace, revision, bump, entry_text, moment)
        SELECT reservation_key, rows.ordinal, m.id, m.namespace, m.revision,
               (rows.item->>'bump')::boolean, coalesce(rows.item->>'text', ''),
               coalesce(rows.item->>'moment', 'prefetch')
        FROM jsonb_array_elements(p_items) WITH ORDINALITY AS rows(item, ordinal)
        JOIN memory AS m ON m.id = (rows.item->>'id')::uuid;
    RETURN jsonb_build_object('reservation', reservation_key);
END;
$function$;

CREATE FUNCTION zmem_passive.ack_v1(
    p_principal text, p_reservation uuid, p_wire_replay boolean DEFAULT false,
    p_client_namespaces text[] DEFAULT NULL
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
DECLARE
    refused constant jsonb := '{"status":"refused"}';
    active_authority authority%ROWTYPE;
    active_grant principal_grant%ROWTYPE;
    pending reservation%ROWTYPE;
    active_session session_scope%ROWTYPE;
    reserved_row reservation_row%ROWTYPE;
    current_time_at_lock timestamptz;
    committed uuid[] := ARRAY[]::uuid[];
    result jsonb;
BEGIN
    IF p_principal IS NULL OR octet_length(p_principal) NOT BETWEEN 1 AND 256
        OR p_reservation IS NULL OR cardinality(p_client_namespaces) > 128
    THEN
        RETURN refused;
    END IF;

    -- Grant changes and selection invalidation must serialize with the ACK.
    SELECT * INTO active_authority FROM authority WHERE singleton FOR SHARE;
    IF NOT FOUND THEN
        RETURN refused;
    END IF;
    SELECT * INTO active_grant FROM principal_grant
        WHERE principal_id = p_principal FOR SHARE;
    IF NOT FOUND OR active_grant.revoked THEN
        RETURN refused;
    END IF;
    -- Read the immutable routing key before taking locks in session order.
    SELECT * INTO pending FROM reservation
        WHERE id = p_reservation AND principal_id = p_principal;
    IF NOT FOUND OR pending.authority_instance <> active_authority.instance_id THEN
        RETURN refused;
    END IF;
    SELECT * INTO active_session FROM session_scope
        WHERE principal_id = p_principal AND harness = pending.harness
            AND session_id = pending.session_id
            AND authority_instance = active_authority.instance_id
        FOR NO KEY UPDATE;
    IF NOT FOUND OR active_session.ended_at IS NOT NULL OR active_session.epoch <> pending.session_epoch THEN
        RETURN refused;
    END IF;
    SELECT * INTO pending FROM reservation
        WHERE id = p_reservation AND principal_id = p_principal FOR UPDATE;
    IF NOT FOUND OR pending.authority_instance <> active_authority.instance_id
        OR pending.generation <> active_authority.generation
        OR pending.grant_id <> active_grant.grant_id OR pending.grant_epoch <> active_grant.epoch
        OR (pending.namespace = ANY(active_grant.namespaces)) IS NOT TRUE
        OR (p_client_namespaces IS NOT NULL AND
            ((pending.namespace = ANY(p_client_namespaces)) IS NOT TRUE OR EXISTS (
                SELECT FROM reservation_row AS reserved
                WHERE reserved.reservation_id = pending.id
                  AND (reserved.namespace = ANY(p_client_namespaces)) IS NOT TRUE
            )))
    THEN
        RETURN refused;
    END IF;

    SELECT r.result INTO result FROM ack_receipt AS r WHERE r.reservation_id = pending.id;
    IF FOUND THEN
        RETURN CASE WHEN p_wire_replay THEN result || '{"replayed":true}'::jsonb ELSE result END;
    END IF;

    PERFORM m.id FROM memory AS m
        JOIN reservation_row AS r ON r.memory_id = m.id
        WHERE r.reservation_id = pending.id
        ORDER BY m.id FOR NO KEY UPDATE OF m;
    current_time_at_lock := clock_timestamp();
    IF pending.expires_at <= current_time_at_lock THEN
        result := '{"status":"expired","committed":[]}';
    ELSE
        IF EXISTS (
            SELECT FROM reservation_row AS r LEFT JOIN memory AS m ON m.id = r.memory_id
            WHERE r.reservation_id = pending.id
                AND (m.id IS NULL OR m.namespace <> r.namespace OR m.superseded
                     OR (m.namespace = ANY(active_grant.namespaces)) IS NOT TRUE
                     OR m.revision <> r.revision OR m.expires_at <= current_time_at_lock)
        ) THEN
            RETURN refused;
        END IF;

        FOR reserved_row IN SELECT * FROM reservation_row
            WHERE reservation_id = pending.id ORDER BY ordinal
        LOOP
            INSERT INTO delivery (principal_id, harness, session_id, memory_id,
                                  authority_instance, generation, session_epoch, delivered_at,
                                  entry_text, moment, bump_eligible)
                VALUES (p_principal, pending.harness, pending.session_id, reserved_row.memory_id,
                        pending.authority_instance, pending.generation, pending.session_epoch,
                        current_time_at_lock, reserved_row.entry_text, reserved_row.moment, reserved_row.bump)
                ON CONFLICT (principal_id, harness, session_id, authority_instance, session_epoch,
                             generation, memory_id)
                DO UPDATE SET delivered_at = excluded.delivered_at, entry_text = excluded.entry_text,
                              moment = excluded.moment, bump_eligible = excluded.bump_eligible
                WHERE delivery.delivered_at <= excluded.delivered_at
                      - active_authority.delivery_window_s * interval '1 second';
            IF FOUND THEN
                committed := array_append(committed, reserved_row.memory_id);
                IF reserved_row.bump THEN
                    UPDATE memory SET surfaced_count = surfaced_count + 1,
                        last_surfaced = current_time_at_lock
                        WHERE id = reserved_row.memory_id;
                END IF;
            END IF;
        END LOOP;
        WITH excess AS (
            SELECT memory_id FROM delivery AS d
                WHERE d.principal_id = p_principal AND d.harness = pending.harness
                    AND d.session_id = pending.session_id AND d.authority_instance = pending.authority_instance
                    AND d.generation = pending.generation AND d.session_epoch = pending.session_epoch
                ORDER BY d.delivered_at DESC, d.memory_id
                OFFSET active_authority.delivery_cap
        )
        DELETE FROM delivery AS d USING excess AS old
        WHERE d.principal_id = p_principal AND d.harness = pending.harness
            AND d.session_id = pending.session_id AND d.authority_instance = pending.authority_instance
            AND d.generation = pending.generation AND d.session_epoch = pending.session_epoch
            AND d.memory_id = old.memory_id;
        result := jsonb_build_object(
            'status', CASE WHEN cardinality(committed) > 0 THEN 'committed' ELSE 'duplicate' END,
            'committed', committed
        );
    END IF;

    INSERT INTO ack_receipt (reservation_id, result, recorded_at)
        VALUES (pending.id, result, current_time_at_lock);
    UPDATE reservation_row SET entry_text = ''
        WHERE reservation_id = pending.id AND entry_text <> '';
    UPDATE reservation SET text_pending = false WHERE id = pending.id;
    RETURN result;
END;
$function$;

-- Run as the schema owner from an operator-managed schedule. The retention
-- horizon preserves ACK replay for seven days after reservation expiration.
-- Each phase locks and processes at most p_batch rows, skipping live work.
-- Session fences and write receipts are retained to prevent identity reuse.
CREATE FUNCTION zmem_passive.maintenance_v1(p_batch integer DEFAULT 128)
RETURNS void
LANGUAGE plpgsql
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
DECLARE
    cutoff timestamptz := clock_timestamp();
BEGIN
    IF p_batch IS NULL OR p_batch NOT BETWEEN 1 AND 1000 THEN
        RAISE EXCEPTION 'invalid passive maintenance batch' USING ERRCODE = '22023';
    END IF;

    WITH expired AS MATERIALIZED (
        SELECT r.id FROM reservation AS r
        WHERE r.text_pending AND r.expires_at <= cutoff
        ORDER BY r.expires_at, r.id LIMIT p_batch FOR UPDATE OF r SKIP LOCKED
    ), scrubbed AS (
        UPDATE reservation_row AS rr SET entry_text = ''
        FROM expired WHERE rr.reservation_id = expired.id AND rr.entry_text <> ''
        RETURNING rr.reservation_id
    )
    UPDATE reservation AS r SET text_pending = false FROM expired WHERE r.id = expired.id;

    WITH old_reservations AS MATERIALIZED (
        SELECT r.id FROM reservation AS r
        WHERE r.expires_at <= cutoff - interval '7 days'
        ORDER BY r.expires_at, r.id LIMIT p_batch FOR UPDATE OF r SKIP LOCKED
    )
    DELETE FROM reservation AS r USING old_reservations AS old WHERE r.id = old.id;

    WITH old_delivery AS MATERIALIZED (
        SELECT d.ctid FROM delivery AS d
        WHERE d.delivered_at <= cutoff - interval '7 days'
        ORDER BY d.delivered_at LIMIT p_batch FOR UPDATE OF d SKIP LOCKED
    )
    DELETE FROM delivery AS d USING old_delivery AS old WHERE d.ctid = old.ctid;
END;
$function$;

REVOKE ALL ON ALL TABLES IN SCHEMA zmem_passive FROM PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA zmem_passive FROM PUBLIC;
GRANT USAGE ON SCHEMA zmem_passive TO zmem_passive_runtime, zmem_passive_grant_admin;
GRANT EXECUTE ON FUNCTION zmem_passive.reserve_v1(text, text, text, text, jsonb, integer)
    TO zmem_passive_runtime;
GRANT EXECUTE ON FUNCTION zmem_passive.ack_v1(text, uuid, boolean, text[]) TO zmem_passive_runtime;
GRANT EXECUTE ON FUNCTION zmem_passive.set_grant_v1(text, text[], boolean)
    TO zmem_passive_grant_admin;

COMMIT;
