BEGIN;

ALTER TABLE zmem_passive.memory
    ADD COLUMN projection jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(projection) = 'object'),
    ADD COLUMN projection_revision bigint NOT NULL DEFAULT 1 CHECK (projection_revision > 0);
CREATE INDEX memory_projection_namespace ON zmem_passive.memory(namespace, id) WHERE NOT superseded;

CREATE FUNCTION zmem_passive.advance_projection_revision_v1() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
BEGIN
    -- Keep full-projection freshness separate from reservation eligibility.
    IF NEW.projection IS DISTINCT FROM OLD.projection THEN
        NEW.projection_revision := greatest(NEW.projection_revision, OLD.projection_revision + 1);
    ELSIF NEW.projection_revision < OLD.projection_revision THEN
        RAISE EXCEPTION 'passive projection revision cannot move backwards' USING ERRCODE = '22023';
    END IF;
    -- Retrieval bookkeeping changes ranking data, but does not invalidate
    -- text already selected for a reservation.
    IF (NEW.namespace, NEW.content, NEW.expires_at, NEW.superseded,
        NEW.projection - ARRAY['retrieval_count', 'last_retrieved'])
        IS DISTINCT FROM
        (OLD.namespace, OLD.content, OLD.expires_at, OLD.superseded,
         OLD.projection - ARRAY['retrieval_count', 'last_retrieved'])
    THEN
        NEW.revision := greatest(NEW.revision, OLD.revision + 1);
    ELSIF NEW.revision < OLD.revision THEN
        RAISE EXCEPTION 'passive memory revision cannot move backwards' USING ERRCODE = '22023';
    END IF;
    RETURN NEW;
END;
$function$;

CREATE TRIGGER advance_projection_revision BEFORE UPDATE ON zmem_passive.memory
FOR EACH ROW EXECUTE FUNCTION zmem_passive.advance_projection_revision_v1();

-- Capturing rows in separate pages is safe only while the caller holds
-- one repeatable-read transaction. Current eligibility is checked again
-- in a new transaction before releasing rendered text.
CREATE FUNCTION zmem_passive.snapshot_page_v1(
    p_principal text, p_namespace text, p_after uuid, p_page_limit integer DEFAULT 32,
    p_include_expired boolean DEFAULT false
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
DECLARE
    refused constant jsonb := '{"status":"refused"}';
    current_grant principal_grant%ROWTYPE;
    current_authority authority%ROWTYPE;
    page jsonb;
    next_id uuid;
    candidate_count integer;
BEGIN
    IF p_principal IS NULL OR octet_length(p_principal) NOT BETWEEN 1 AND 256
        OR p_namespace IS NULL OR octet_length(p_namespace) NOT BETWEEN 1 AND 256
        OR current_setting('transaction_isolation') <> 'repeatable read'
        OR p_page_limit IS NULL OR p_page_limit NOT BETWEEN 1 AND 128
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

    WITH candidates AS MATERIALIZED (
        SELECT m.id, m.namespace, m.content, m.revision, m.expires_at, m.projection,
               m.surfaced_count, m.last_surfaced
        FROM memory AS m
        WHERE m.namespace = ANY(current_grant.namespaces)
            AND (p_after IS NULL OR m.id > p_after)
            AND NOT m.superseded
            AND (p_include_expired OR m.expires_at IS NULL OR m.expires_at > transaction_timestamp())
        ORDER BY m.id LIMIT p_page_limit
    ), encoded AS MATERIALIZED (
        SELECT id, to_jsonb(candidates) AS payload FROM candidates
    ), sized AS (
        SELECT id, payload, sum(octet_length(payload::text) + 2) OVER (ORDER BY id) AS used_bytes
        FROM encoded
    )
    SELECT coalesce(jsonb_agg(payload ORDER BY id), '[]'::jsonb),
           CASE WHEN count(*) = p_page_limit OR count(*) < (SELECT count(*) FROM candidates)
                THEN (array_agg(id ORDER BY id DESC))[1] END,
           (SELECT count(*) FROM candidates)
    INTO page, next_id, candidate_count
    FROM sized WHERE used_bytes <= 8388608;
    IF pg_column_size(page) > 8388608 OR (candidate_count > 0 AND page = '[]'::jsonb) THEN
        RETURN refused;
    END IF;

    RETURN jsonb_build_object(
        'status', 'ready', 'instance', current_authority.instance_id,
        'generation', current_authority.generation, 'grant_id', current_grant.grant_id,
        'grant_epoch', current_grant.epoch, 'rows', page, 'next', next_id
    );
END;
$function$;

GRANT EXECUTE ON FUNCTION zmem_passive.snapshot_page_v1(text, text, uuid, integer, boolean)
    TO zmem_passive_runtime;

-- Metadata only. The caller supplies its configured scope; the database grant
-- remains authoritative and is checked in the same repeatable-read snapshot.
CREATE FUNCTION zmem_passive.manifest_page_v1(
    p_principal text, p_namespace text, p_scope text[], p_after uuid, p_page_limit integer DEFAULT 128
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
DECLARE
    refused constant jsonb := '{"status":"refused"}';
    current_grant principal_grant%ROWTYPE;
    current_authority authority%ROWTYPE;
    page jsonb;
    next_id uuid;
    canonical_scope text[];
BEGIN
    IF p_principal IS NULL OR octet_length(p_principal) NOT BETWEEN 1 AND 256
        OR p_namespace IS NULL OR octet_length(p_namespace) NOT BETWEEN 1 AND 256
        OR current_setting('transaction_isolation') <> 'repeatable read'
        OR p_page_limit IS NULL OR p_page_limit NOT BETWEEN 1 AND 1024
        OR p_scope IS NULL OR cardinality(p_scope) NOT BETWEEN 1 AND 128
        OR array_ndims(p_scope) <> 1
        OR EXISTS (SELECT 1 FROM unnest(p_scope) AS s WHERE s IS NULL OR octet_length(s) NOT BETWEEN 1 AND 256)
        OR (p_namespace = ANY(p_scope)) IS NOT TRUE
    THEN
        RETURN refused;
    END IF;
    SELECT array_agg(DISTINCT s COLLATE "C" ORDER BY s COLLATE "C") INTO canonical_scope
        FROM unnest(p_scope) AS s;
    IF cardinality(canonical_scope) <> cardinality(p_scope) THEN RETURN refused; END IF;
    SELECT * INTO current_authority FROM authority WHERE singleton;
    IF NOT FOUND THEN RETURN refused; END IF;
    SELECT * INTO current_grant FROM principal_grant WHERE principal_id = p_principal;
    IF NOT FOUND OR current_grant.revoked OR (canonical_scope <@ current_grant.namespaces) IS NOT TRUE THEN
        RETURN refused;
    END IF;
    WITH candidates AS MATERIALIZED (
        SELECT m.id, m.namespace, m.revision, m.projection_revision, m.expires_at,
               m.surfaced_count, m.last_surfaced
        FROM memory AS m
        WHERE m.namespace = ANY(canonical_scope) AND (p_after IS NULL OR m.id > p_after)
            AND NOT m.superseded
            AND (m.expires_at IS NULL OR m.expires_at > transaction_timestamp())
        ORDER BY m.id LIMIT p_page_limit
    )
    SELECT coalesce(jsonb_agg(to_jsonb(candidates) ORDER BY id), '[]'::jsonb),
           CASE WHEN count(*) = p_page_limit THEN (array_agg(id ORDER BY id DESC))[1] END
    INTO page, next_id FROM candidates;
    RETURN jsonb_build_object(
        'status', 'ready', 'principal', p_principal, 'namespace', p_namespace, 'scope', canonical_scope,
        'instance', current_authority.instance_id, 'generation', current_authority.generation,
        'grant_id', current_grant.grant_id, 'grant_epoch', current_grant.epoch,
        'rows', page, 'next', next_id
    );
END;
$function$;

GRANT EXECUTE ON FUNCTION zmem_passive.manifest_page_v1(text, text, text[], uuid, integer)
    TO zmem_passive_runtime;


CREATE FUNCTION zmem_passive.revalidate_v1(
    p_principal text, p_namespace text, p_instance uuid, p_generation bigint,
    p_grant_id uuid, p_grant_epoch bigint, p_rows jsonb
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
DECLARE
    refused constant jsonb := '{"status":"refused"}';
    current_grant principal_grant%ROWTYPE;
    current_authority authority%ROWTYPE;
    current_time_at_lock timestamptz;
BEGIN
    IF p_principal IS NULL OR octet_length(p_principal) NOT BETWEEN 1 AND 256
        OR p_namespace IS NULL OR octet_length(p_namespace) NOT BETWEEN 1 AND 256
        OR jsonb_typeof(p_rows) IS DISTINCT FROM 'array'
        OR pg_column_size(p_rows) > 16384
    THEN
        RETURN refused;
    END IF;
    IF jsonb_array_length(p_rows) > 32 OR EXISTS (
        SELECT FROM jsonb_array_elements(p_rows) AS rows(item)
        WHERE jsonb_typeof(item) IS DISTINCT FROM 'object'
            OR jsonb_typeof(item->'id') IS DISTINCT FROM 'string'
            OR NOT pg_input_is_valid(item->>'id', 'uuid')
            OR jsonb_typeof(item->'revision') IS DISTINCT FROM 'number'
            OR NOT pg_input_is_valid(item->>'revision', 'bigint')
            OR jsonb_typeof(item->'namespace') IS DISTINCT FROM 'string'
            OR octet_length(item->>'namespace') NOT BETWEEN 1 AND 256
    ) THEN
        RETURN refused;
    END IF;

    SELECT * INTO current_authority FROM authority WHERE singleton FOR SHARE;
    IF NOT FOUND OR current_authority.instance_id IS DISTINCT FROM p_instance
        OR current_authority.generation IS DISTINCT FROM p_generation
    THEN
        RETURN refused;
    END IF;
    SELECT * INTO current_grant FROM principal_grant
        WHERE principal_id = p_principal FOR NO KEY UPDATE;
    IF NOT FOUND OR current_grant.revoked OR current_grant.grant_id IS DISTINCT FROM p_grant_id
        OR current_grant.epoch IS DISTINCT FROM p_grant_epoch
        OR (p_namespace = ANY(current_grant.namespaces)) IS NOT TRUE
    THEN
        RETURN refused;
    END IF;
    PERFORM m.id FROM memory AS m
        JOIN jsonb_array_elements(p_rows) AS rows(item) ON m.id = (rows.item->>'id')::uuid
        ORDER BY m.id FOR SHARE OF m;
    current_time_at_lock := clock_timestamp();
    IF EXISTS (
        SELECT FROM jsonb_array_elements(p_rows) AS rows(item)
        LEFT JOIN memory AS m ON m.id = (rows.item->>'id')::uuid
        WHERE m.id IS NULL OR m.namespace <> rows.item->>'namespace'
            OR (m.namespace = ANY(current_grant.namespaces)) IS NOT TRUE
            OR m.superseded OR m.revision <> (rows.item->>'revision')::bigint
            OR m.expires_at <= current_time_at_lock
    ) THEN
        RETURN refused;
    END IF;
    RETURN '{"status":"verified"}';
END;
$function$;

GRANT EXECUTE ON FUNCTION zmem_passive.revalidate_v1(text, text, uuid, bigint, uuid, bigint, jsonb)
    TO zmem_passive_runtime;

COMMIT;
