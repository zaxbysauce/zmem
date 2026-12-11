BEGIN;

-- Existing rows have no durable insertion ordinal. UUID order gives a stable
-- deterministic backfill, not a reconstruction of historical insertion order.
ALTER TABLE zmem_passive.memory ADD COLUMN add_order bigint;
WITH ranked AS (
    SELECT id, row_number() OVER (ORDER BY id) AS ordinal FROM zmem_passive.memory
)
UPDATE zmem_passive.memory AS m SET add_order = ranked.ordinal
    FROM ranked WHERE m.id = ranked.id;
CREATE SEQUENCE zmem_passive.memory_add_order_seq AS bigint;
ALTER SEQUENCE zmem_passive.memory_add_order_seq OWNED BY zmem_passive.memory.add_order;
SELECT setval('zmem_passive.memory_add_order_seq'::regclass,
              coalesce(max(add_order), 1), max(add_order) IS NOT NULL)
    FROM zmem_passive.memory;
ALTER TABLE zmem_passive.memory
    ALTER COLUMN add_order SET DEFAULT nextval('zmem_passive.memory_add_order_seq'::regclass),
    ALTER COLUMN add_order SET NOT NULL,
    ADD CONSTRAINT memory_add_order_key UNIQUE (add_order);

ALTER TABLE zmem_passive.memory
    ADD COLUMN add_embedding bytea,
    ADD COLUMN add_embedding_space text,
    ADD CONSTRAINT add_embedding_pair CHECK (
        (add_embedding IS NULL AND add_embedding_space IS NULL)
        OR (add_embedding IS NOT NULL AND add_embedding_space IS NOT NULL
            AND octet_length(add_embedding) BETWEEN 4 AND 16384
            AND octet_length(add_embedding) % 4 = 0 AND length(add_embedding_space) BETWEEN 1 AND 512)
    );
CREATE INDEX memory_add_scope ON zmem_passive.memory(namespace, add_order) WHERE NOT superseded;
ALTER TABLE zmem_passive.write_receipt
    ADD COLUMN add_response jsonb,
    ADD COLUMN add_namespace text,
    ADD CONSTRAINT ordinary_add_receipt_scope CHECK ((add_response IS NULL) = (add_namespace IS NULL));

-- All gateway writes that can change the candidate set take this lock after
-- checking the current authority and grant. Retrieval telemetry takes only
-- ordered row locks and never waits for the namespace lock.
CREATE FUNCTION zmem_passive.lock_add_scope_v1(
    p_principal text, p_namespace text, p_instance uuid
) RETURNS boolean
LANGUAGE plpgsql
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
BEGIN
    IF p_instance IS NULL OR p_principal IS NULL OR p_namespace IS NULL
        OR octet_length(p_principal) NOT BETWEEN 1 AND 256
        OR octet_length(p_namespace) NOT BETWEEN 1 AND 256
        OR current_setting('transaction_isolation') <> 'read committed'
    THEN RETURN false; END IF;
    PERFORM FROM authority WHERE singleton AND instance_id = p_instance FOR SHARE;
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM FROM principal_grant WHERE principal_id = p_principal AND NOT revoked
        AND p_namespace = ANY(namespaces) FOR SHARE;
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended(p_namespace, 557));
    RETURN true;
END;
$function$;

CREATE FUNCTION zmem_passive.begin_add_v1(
    p_principal text, p_namespace text, p_instance uuid, p_operation uuid, p_hash bytea
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
DECLARE
    receipt write_receipt%ROWTYPE;
BEGIN
    IF p_operation IS NULL OR octet_length(p_hash) IS DISTINCT FROM 32
        OR NOT lock_add_scope_v1(p_principal, p_namespace, p_instance)
    THEN RETURN '{"status":"refused"}'; END IF;

    SELECT * INTO receipt FROM write_receipt WHERE principal_id = p_principal
        AND operation_id = p_operation AND authority_instance = p_instance;
    IF FOUND THEN
        IF receipt.payload_hash = p_hash AND receipt.add_namespace = p_namespace
           AND receipt.add_response IS NOT NULL THEN
            RETURN receipt.add_response;
        END IF;
        RETURN '{"status":"refused"}';
    END IF;
    RETURN '{"status":"ready"}';
END;
$function$;

CREATE FUNCTION zmem_passive.add_candidates_v1(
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
                encode(add_embedding, 'hex') AS embedding, add_embedding_space AS embedding_space
            FROM memory
            WHERE namespace = p_namespace AND NOT superseded AND add_order > p_after
            ORDER BY add_order LIMIT 16
        ) c;
    IF pg_column_size(rows) > 8388608 THEN RETURN '{"status":"refused"}'; END IF;
    RETURN jsonb_build_object('status', 'ready', 'rows', rows);
END;
$function$;

GRANT EXECUTE ON FUNCTION zmem_passive.begin_add_v1(text,text,uuid,uuid,bytea) TO zmem_passive_writer;
GRANT EXECUTE ON FUNCTION zmem_passive.add_candidates_v1(text,text,uuid,bigint) TO zmem_passive_writer;

CREATE TABLE zmem_passive.add_graph_serial (singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton));
INSERT INTO zmem_passive.add_graph_serial VALUES (true);
CREATE TABLE zmem_passive.entity (
    id uuid PRIMARY KEY,
    kind text NOT NULL CHECK (octet_length(kind) BETWEEN 1 AND 128),
    canonical_name text NOT NULL CHECK (octet_length(canonical_name) BETWEEN 1 AND 4096),
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);
CREATE TABLE zmem_passive.entity_alias (
    alias_norm text PRIMARY KEY CHECK (octet_length(alias_norm) BETWEEN 1 AND 4096),
    entity_id uuid NOT NULL REFERENCES zmem_passive.entity(id)
);
CREATE INDEX entity_alias_entity_idx ON zmem_passive.entity_alias(entity_id);
CREATE TABLE zmem_passive.memory_entity (
    memory_id uuid NOT NULL REFERENCES zmem_passive.memory(id) ON DELETE CASCADE,
    entity_id uuid NOT NULL REFERENCES zmem_passive.entity(id),
    role text NOT NULL DEFAULT 'mentions',
    PRIMARY KEY(memory_id, entity_id)
);
CREATE INDEX memory_entity_entity_idx ON zmem_passive.memory_entity(entity_id);
CREATE TABLE zmem_passive.memory_link (
    src_id uuid NOT NULL REFERENCES zmem_passive.memory(id) ON DELETE CASCADE,
    dst_id uuid NOT NULL REFERENCES zmem_passive.memory(id) ON DELETE CASCADE,
    relation text NOT NULL CHECK (relation IN ('related','supports','contradicts','updates','extends','derives')),
    score double precision NOT NULL CHECK (score >= 0 AND score <= 1),
    created_at timestamptz NOT NULL,
    PRIMARY KEY(src_id, dst_id, relation), CHECK (src_id <> dst_id)
);
CREATE TABLE zmem_passive.contradiction_authority (
    a uuid NOT NULL REFERENCES zmem_passive.memory(id) ON DELETE CASCADE,
    b uuid NOT NULL REFERENCES zmem_passive.memory(id) ON DELETE CASCADE,
    state text NOT NULL CHECK (state IN ('pending','confirmed')),
    PRIMARY KEY(a,b), CHECK (a < b)
);

-- Alias ownership is global. Scope and affected-memory locks precede this
-- lock, which covers alias reads and writes only.
CREATE FUNCTION zmem_passive.lock_add_graph_v1() RETURNS void
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, zmem_passive, pg_temp
AS $f$
BEGIN
    PERFORM 1 FROM add_graph_serial WHERE singleton FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'missing graph serialization row'; END IF;
END;
$f$;

-- p_sets: complete re-derived associations for every changed memory. Each is
-- {memory_id, entities:[{alias_norm, kind, name, new_id}]}; new_id is a UUID
-- allocated by the trusted planner and used only if alias_norm is unowned.
-- Entity traversal order is significant: first alias occurrence wins kind/name.
-- p_pairs: [{other_id, relation, score}], only related or inferred contradicts.
-- p_memory identifies the inserted memory; all referenced memories must be in the
-- same authorized namespace. p_sets includes p_memory, plus every neighbor whose
-- attributes changed. Attributes and embeddings themselves are written by the
-- authoritative writer under the same lock and transaction.
CREATE FUNCTION zmem_passive.apply_add_graph_v1(
    p_memory uuid, p_namespace text, p_sets jsonb, p_pairs jsonb
) RETURNS void
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, zmem_passive, pg_temp
AS $f$
DECLARE
    s jsonb; e jsonb; pair jsonb; mid uuid; eid uuid; other_id uuid;
    alias_name text; rel text; similarity double precision; had_edge boolean;
    inserted_count integer; seen_sets uuid[] := ARRAY[]::uuid[];
    seen_pairs uuid[] := ARRAY[]::uuid[];
BEGIN
    IF p_memory IS NULL OR p_namespace IS NULL OR jsonb_typeof(p_sets) IS DISTINCT FROM 'array'
       OR jsonb_typeof(p_pairs) IS DISTINCT FROM 'array'
       OR pg_column_size(p_sets) > 8388608 OR pg_column_size(p_pairs) > 8388608
       OR jsonb_array_length(p_sets) NOT BETWEEN 1 AND 5001
       OR jsonb_array_length(p_pairs) > 5000 THEN
        RAISE EXCEPTION 'invalid graph payload' USING ERRCODE = '22023';
    END IF;
    IF NOT EXISTS (SELECT FROM memory WHERE id=p_memory AND namespace=p_namespace) THEN
        RAISE EXCEPTION 'unknown new memory or namespace' USING ERRCODE = '22023';
    END IF;
    FOR s IN SELECT value FROM jsonb_array_elements(p_sets) LOOP
        mid := (s->>'memory_id')::uuid;
        IF mid IS NULL OR mid = ANY(seen_sets)
           OR jsonb_typeof(s->'entities') IS DISTINCT FROM 'array'
           OR jsonb_array_length(s->'entities') > 1024
           OR NOT EXISTS (SELECT FROM memory WHERE id=mid AND namespace=p_namespace) THEN
            RAISE EXCEPTION 'invalid association set' USING ERRCODE = '22023';
        END IF;
        seen_sets := array_append(seen_sets, mid);
        DELETE FROM memory_entity WHERE memory_id=mid;
        FOR e IN SELECT value FROM jsonb_array_elements(s->'entities') LOOP
            alias_name := e->>'alias_norm';
            IF alias_name IS NULL OR octet_length(alias_name) NOT BETWEEN 1 AND 4096
               OR e->>'kind' IS NULL OR e->>'name' IS NULL OR e->>'new_id' IS NULL THEN
                RAISE EXCEPTION 'invalid entity' USING ERRCODE = '22023';
            END IF;
            SELECT entity_id INTO eid FROM entity_alias WHERE alias_norm=alias_name;
            IF NOT FOUND THEN
                eid := (e->>'new_id')::uuid;
                INSERT INTO entity(id, kind, canonical_name, created_at, updated_at)
                    VALUES(eid, e->>'kind', e->>'name', transaction_timestamp(), transaction_timestamp());
                INSERT INTO entity_alias(alias_norm, entity_id) VALUES(alias_name,eid);
            END IF;
            INSERT INTO memory_entity(memory_id,entity_id,role) VALUES(mid,eid,'mentions')
                ON CONFLICT (memory_id,entity_id) DO NOTHING;
        END LOOP;
    END LOOP;
    IF NOT (p_memory = ANY(seen_sets)) THEN
        RAISE EXCEPTION 'missing new memory association set' USING ERRCODE = '22023';
    END IF;
    FOR pair IN SELECT value FROM jsonb_array_elements(p_pairs) LOOP
        other_id := (pair->>'other_id')::uuid;
        rel := pair->>'relation'; similarity := (pair->>'score')::double precision;
        IF other_id IS NULL OR other_id=p_memory OR other_id=ANY(seen_pairs)
           OR rel IS NULL OR rel NOT IN ('related','contradicts')
           OR similarity IS NULL OR similarity < 0 OR similarity > 1
           OR NOT EXISTS (SELECT FROM memory WHERE id=other_id AND namespace=p_namespace) THEN
            RAISE EXCEPTION 'invalid graph pair' USING ERRCODE = '22023';
        END IF;
        seen_pairs := array_append(seen_pairs,other_id);
        SELECT EXISTS (SELECT FROM memory_link WHERE relation=rel
            AND ((src_id=p_memory AND dst_id=other_id) OR (src_id=other_id AND dst_id=p_memory))) INTO had_edge;
        INSERT INTO memory_link(src_id,dst_id,relation,score,created_at)
            VALUES(p_memory,other_id,rel,similarity,transaction_timestamp()),
                  (other_id,p_memory,rel,similarity,transaction_timestamp())
            ON CONFLICT (src_id,dst_id,relation) DO NOTHING;
        GET DIAGNOSTICS inserted_count = ROW_COUNT;
        IF rel='contradicts' AND NOT had_edge AND inserted_count > 0 THEN
            INSERT INTO contradiction_authority(a,b,state)
                VALUES(least(p_memory,other_id), greatest(p_memory,other_id), 'pending')
                ON CONFLICT (a,b) DO NOTHING;
        END IF;
        -- Inferred contradictions never modify trust. Related links do not
        -- either. Corroboration or confirmed contradictions are writer-owned
        -- separate effects and must use the same lock and receipt transaction.
    END LOOP;
END;
$f$;

REVOKE ALL ON zmem_passive.add_graph_serial, zmem_passive.entity,
    zmem_passive.entity_alias, zmem_passive.memory_entity,
    zmem_passive.memory_link, zmem_passive.contradiction_authority FROM PUBLIC;
REVOKE ALL ON FUNCTION zmem_passive.lock_add_graph_v1() FROM PUBLIC;
REVOKE ALL ON FUNCTION zmem_passive.apply_add_graph_v1(uuid,text,jsonb,jsonb) FROM PUBLIC;

CREATE FUNCTION zmem_passive.finish_add_v1(
    p_principal text, p_namespace text, p_instance uuid, p_operation uuid, p_hash bytea,
    p_memory uuid, p_content text, p_projection jsonb, p_expires_at timestamptz,
    p_embedding bytea, p_embedding_space text, p_changes jsonb, p_sets jsonb, p_pairs jsonb,
    p_response jsonb
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, zmem_passive, pg_temp
AS $function$
DECLARE
    decision jsonb;
    result jsonb;
    affected uuid[];
    changed jsonb;
    change_id uuid;
    is_merge boolean := p_content IS NULL;
BEGIN
    decision := begin_add_v1(p_principal, p_namespace, p_instance, p_operation, p_hash);
    IF decision->>'status' IS DISTINCT FROM 'ready' THEN RETURN decision; END IF;
    IF p_memory IS NULL OR jsonb_typeof(p_projection) IS DISTINCT FROM 'object'
        OR pg_column_size(p_projection) > 65536
        OR jsonb_typeof(p_changes) IS DISTINCT FROM 'array' OR pg_column_size(p_changes) > 8388608
        OR jsonb_typeof(p_sets) IS DISTINCT FROM 'array' OR pg_column_size(p_sets) > 8388608
        OR jsonb_typeof(p_pairs) IS DISTINCT FROM 'array' OR pg_column_size(p_pairs) > 8388608
        OR jsonb_typeof(p_response) IS DISTINCT FROM 'object' OR pg_column_size(p_response) > 65536
        OR (p_response->>'id')::uuid IS DISTINCT FROM p_memory
        OR p_response->>'result' IS DISTINCT FROM (CASE WHEN is_merge THEN 'deduped' ELSE 'stored' END)
    THEN RETURN '{"status":"refused"}'; END IF;
    IF jsonb_array_length(p_changes) > 5000 OR jsonb_array_length(p_sets) > 5001
        OR jsonb_array_length(p_pairs) > 5000
        OR (is_merge AND (p_embedding IS NOT NULL OR p_embedding_space IS NOT NULL
            OR p_expires_at IS NOT NULL OR p_projection - ARRAY[
                'confidence', 'signal', 'tags', 'trust_score', 'taint', 'last_retrieved'
            ] <> '{}'::jsonb OR p_changes <> '[]'::jsonb OR p_pairs <> '[]'::jsonb
            OR jsonb_array_length(p_sets) <> 1))
        OR (NOT is_merge AND (char_length(p_content) NOT BETWEEN 1 AND 65536
            OR NOT p_projection ?& ARRAY['type', 'tags', 'confidence', 'signal', 'valid_from',
                                        'ingestion_ts', 'taint']))
    THEN RETURN '{"status":"refused"}'; END IF;

    -- Association sets may only replace the new memory or a modified neighbor.
    IF EXISTS (
        SELECT FROM jsonb_array_elements(p_changes) AS changes(item)
        WHERE NOT EXISTS (
            SELECT FROM jsonb_array_elements(p_sets) AS sets(item)
            WHERE sets.item->>'memory_id' = changes.item->>'id'
        )
    ) OR EXISTS (
        SELECT FROM jsonb_array_elements(p_sets) AS sets(item)
        WHERE sets.item->>'memory_id' IS DISTINCT FROM p_memory::text
          AND NOT EXISTS (
              SELECT FROM jsonb_array_elements(p_changes) AS changes(item)
              WHERE changes.item->>'id' = sets.item->>'memory_id'
          )
    ) THEN RETURN '{"status":"refused"}'; END IF;

    -- Lock every participant in the same UUID order as ordinary recent.
    SELECT ARRAY(
        SELECT DISTINCT id FROM (
            SELECT (item->>'id')::uuid AS id FROM jsonb_array_elements(p_changes) item
            UNION ALL SELECT (item->>'memory_id')::uuid FROM jsonb_array_elements(p_sets) item
            UNION ALL SELECT (item->>'other_id')::uuid FROM jsonb_array_elements(p_pairs) item
        ) ids WHERE id IS DISTINCT FROM p_memory OR is_merge ORDER BY id
    ) INTO affected;
    PERFORM FROM memory WHERE id = ANY(affected) ORDER BY id FOR UPDATE;
    IF EXISTS (
        SELECT FROM unnest(affected) a(id) LEFT JOIN memory m ON m.id = a.id
        WHERE m.id IS NULL OR m.namespace <> p_namespace OR m.superseded
            OR lower(coalesce(m.projection->>'source_ref', '')) LIKE 'knowledge:%'
    ) THEN RETURN '{"status":"refused"}'; END IF;

    result := jsonb_build_object('status', 'committed', 'response', p_response);
    INSERT INTO write_receipt(principal_id, operation_id, authority_instance, payload_hash, memory_id,
                              outcome, add_response, add_namespace)
        VALUES (p_principal, p_operation, p_instance, p_hash, p_memory, 'committed', result, p_namespace)
        ON CONFLICT DO NOTHING;
    IF NOT FOUND THEN RETURN '{"status":"refused"}'; END IF;

    IF is_merge THEN
        UPDATE memory SET projection = projection || p_projection || jsonb_build_object(
            'retrieval_count', coalesce((projection->>'retrieval_count')::bigint, 0) + 1)
        WHERE id = p_memory AND namespace = p_namespace AND NOT superseded;
        IF NOT FOUND THEN RAISE EXCEPTION 'add keeper no longer in scope' USING ERRCODE = '22023'; END IF;
    ELSE
        INSERT INTO memory(id, namespace, content, expires_at, projection, add_embedding, add_embedding_space)
            VALUES (p_memory, p_namespace, p_content, p_expires_at, p_projection, p_embedding, p_embedding_space);
        FOR changed IN SELECT value FROM jsonb_array_elements(p_changes) LOOP
            change_id := (changed->>'id')::uuid;
            IF change_id IS NULL OR change_id = p_memory OR jsonb_typeof(changed->'tags') IS DISTINCT FROM 'string'
            THEN RAISE EXCEPTION 'invalid add neighbor change' USING ERRCODE = '22023'; END IF;
            UPDATE memory SET projection = projection || jsonb_build_object('tags', changed->'tags')
            WHERE id = change_id AND namespace = p_namespace AND NOT superseded;
            IF NOT FOUND THEN RAISE EXCEPTION 'add neighbor no longer in scope' USING ERRCODE = '22023'; END IF;
        END LOOP;
    END IF;
    PERFORM lock_add_graph_v1();
    PERFORM apply_add_graph_v1(p_memory, p_namespace, p_sets, p_pairs);
    RETURN result;
END;
$function$;

GRANT EXECUTE ON FUNCTION zmem_passive.finish_add_v1(
    text,text,uuid,uuid,bytea,uuid,text,jsonb,timestamptz,bytea,text,jsonb,jsonb,jsonb,jsonb
) TO zmem_passive_writer;

-- Preserve existing grants while updating already-installed functions.
CREATE OR REPLACE FUNCTION zmem_passive.snapshot_page_v1(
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
               m.surfaced_count, m.last_surfaced,
               CASE WHEN p_include_expired THEN m.add_order END AS add_order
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

CREATE OR REPLACE FUNCTION zmem_passive.create_memory_v1(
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

    -- Prepared writes may run together. An ordinary writer takes the
    -- corresponding exclusive lock before reading its candidate set.
    PERFORM pg_advisory_xact_lock_shared(hashtextextended(p_namespace, 557));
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

COMMIT;
