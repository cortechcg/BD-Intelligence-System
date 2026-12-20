-- BD.Cortech: email ingestion staging + access control and audit. Portable (plain PostgreSQL 16/17
-- or Supabase). Requires 001. Idempotent. On Supabase, re-run 002 afterwards.
--
-- Email ingestion (cortechconsultinggroup@gmail.com, which also receives info@cortechcgl.com):
--   * only technical/financial proposals, EOIs, contracts and certificates are accepted;
--     ToRs/RFPs are skipped by the ingester and stay in the opportunity pipeline;
--   * every attachment is staged here as 'pending_review' with its provenance;
--   * nothing becomes canonical (cortech_documents) or trainable until an
--     authorized editor/admin approves it with bd_approve_ingestion;
--   * dedupe by sha256 against canonical objects and against other staged rows.
--
-- Access: named users in bd_app_users with role viewer/editor/admin; restricted
-- documents (financials, contracts, bank records) only for admins flagged
-- can_view_restricted. Every search and download goes through a function that
-- checks the user and appends to bd_audit_log. Downloads get a grant that
-- expires in at most 5 minutes; the app turns it into a presigned object URL
-- with the same TTL.

-- ── Roles for the new services ─────────────────────────────────────────────
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bd_ingester') THEN CREATE ROLE bd_ingester NOLOGIN; END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bd_dashboard') THEN CREATE ROLE bd_dashboard NOLOGIN; END IF;
END $$;

-- ── Users and roles inside the app ────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.bd_app_users (
    email TEXT PRIMARY KEY CHECK (email = lower(email) AND email LIKE '%@%'),
    display_name TEXT,
    app_role TEXT NOT NULL CHECK (app_role IN ('viewer', 'editor', 'admin')),
    can_view_restricted BOOLEAN NOT NULL DEFAULT FALSE,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    added_by TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT bd_app_users_restricted_admin_ck CHECK (NOT can_view_restricted OR app_role = 'admin')
);

-- ── Append-only audit log ──────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.bd_audit_log (
    id BIGSERIAL PRIMARY KEY,
    at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    actor TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('search', 'download', 'denied', 'approve', 'reject', 'stage', 'user_change')),
    document_id UUID,
    ingestion_id UUID,
    query TEXT,
    filters JSONB NOT NULL DEFAULT '{}'::jsonb,
    result_count INTEGER,
    client_ip TEXT,
    user_agent TEXT,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS bd_audit_log_actor_idx ON public.bd_audit_log (actor, at DESC);
CREATE INDEX IF NOT EXISTS bd_audit_log_document_idx ON public.bd_audit_log (document_id, at DESC) WHERE document_id IS NOT NULL;

CREATE OR REPLACE FUNCTION public.bd_audit_append_only() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
    RAISE EXCEPTION 'bd_audit_log is append-only' USING ERRCODE = 'insufficient_privilege';
END $$;
DROP TRIGGER IF EXISTS bd_audit_log_append_only ON public.bd_audit_log;
CREATE TRIGGER bd_audit_log_append_only BEFORE UPDATE OR DELETE ON public.bd_audit_log
    FOR EACH ROW EXECUTE FUNCTION public.bd_audit_append_only();

-- ── Short-lived download grants ────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.bd_download_grants (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    actor TEXT NOT NULL,
    document_id UUID NOT NULL REFERENCES public.cortech_documents(id) ON DELETE CASCADE,
    content_hash TEXT NOT NULL REFERENCES public.document_objects(content_hash) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL,
    CONSTRAINT bd_download_grants_ttl_ck CHECK (expires_at > created_at AND expires_at <= created_at + INTERVAL '5 minutes')
);
CREATE INDEX IF NOT EXISTS bd_download_grants_expiry_idx ON public.bd_download_grants (expires_at);

-- ── Email ingestion staging ────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.ingestion_queue (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    source TEXT NOT NULL CHECK (source IN ('gmail', 'dashboard_upload')),
    status TEXT NOT NULL DEFAULT 'pending_review'
        CHECK (status IN ('pending_review', 'approved', 'rejected', 'duplicate', 'failed')),
    -- bytes: content-addressed object written by the ingester (same key scheme as canonical objects)
    content_hash TEXT NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    store TEXT NOT NULL CHECK (store IN ('supabase', 's3', 'r2', 'fs')),
    bucket TEXT NOT NULL,
    object_key TEXT NOT NULL,
    size_bytes BIGINT NOT NULL CHECK (size_bytes >= 0),
    mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    original_filename TEXT NOT NULL,
    -- provenance
    mailbox TEXT,
    gmail_message_id TEXT,
    gmail_thread_id TEXT,
    gmail_attachment_part TEXT,
    sender TEXT,
    recipients TEXT[] NOT NULL DEFAULT '{}',
    subject TEXT,
    received_at TIMESTAMPTZ,
    -- classifier proposal (an editor may change it on approval)
    proposed_doc_type TEXT NOT NULL CHECK (proposed_doc_type IN (
        'technical_proposal', 'financial_proposal', 'eoi', 'contract', 'certificate')),
    proposed_metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    classification_reason TEXT,
    extracted_text TEXT,
    duplicate_of_document_id UUID REFERENCES public.cortech_documents(id) ON DELETE SET NULL,
    -- review
    reviewed_by TEXT,
    reviewed_at TIMESTAMPTZ,
    review_note TEXT,
    created_document_id UUID REFERENCES public.cortech_documents(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT ingestion_queue_review_ck CHECK (
        status IN ('pending_review', 'failed', 'duplicate') OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)),
    CONSTRAINT ingestion_queue_approved_ck CHECK (status <> 'approved' OR created_document_id IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS ingestion_queue_gmail_part_uidx
    ON public.ingestion_queue (gmail_message_id, gmail_attachment_part) WHERE gmail_message_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ingestion_queue_pending_hash_uidx
    ON public.ingestion_queue (content_hash) WHERE status = 'pending_review';
CREATE INDEX IF NOT EXISTS ingestion_queue_status_idx ON public.ingestion_queue (status, received_at DESC);

CREATE TABLE IF NOT EXISTS public.ingestion_cursors (
    mailbox TEXT PRIMARY KEY,
    gmail_history_id TEXT,
    last_polled_at TIMESTAMPTZ
);

-- Allow approved email documents (and email drafts, kept as versions) to carry their origin.
ALTER TABLE public.cortech_documents DROP CONSTRAINT IF EXISTS cortech_documents_origin_check;
ALTER TABLE public.cortech_documents ADD CONSTRAINT cortech_documents_origin_check CHECK (origin IN (
    'drive_import', 'bucket_import', 'dashboard_upload', 'email_import', 'email_draft', 'bd_cortech_draft', 'hosted_draft', 'manual'));
ALTER TABLE public.cortech_documents DROP CONSTRAINT IF EXISTS cortech_documents_draft_origin_ck;
ALTER TABLE public.cortech_documents ADD CONSTRAINT cortech_documents_draft_origin_ck CHECK (
    (lifecycle = 'draft') = (origin IN ('bd_cortech_draft', 'hosted_draft', 'email_draft'))
    OR lifecycle IN ('submitted', 'superseded', 'archived'));
-- Restricted classes (16 Dec): CVs join financials, budgets, invoices, bank, tax/KRA and contracts.
ALTER TABLE public.cortech_documents DROP CONSTRAINT IF EXISTS cortech_documents_restricted_types_ck;
ALTER TABLE public.cortech_documents ADD CONSTRAINT cortech_documents_restricted_types_ck CHECK (
    doc_type NOT IN ('financial_proposal', 'financial_record', 'contract', 'cv') OR restricted);

-- ── Helper: who is this user? ──────────────────────────────────────────────
CREATE OR REPLACE FUNCTION public.bd_user(p_actor TEXT) RETURNS public.bd_app_users
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT * FROM bd_app_users WHERE email = lower(p_actor) AND active;
$$;

-- ── Ingester: stage one attachment (dedupe, never canonical) ───────────────
CREATE OR REPLACE FUNCTION public.bd_stage_ingestion(p JSONB) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    h TEXT := p->>'content_hash';
    existing_doc UUID;
    existing_stage UUID;
    new_id UUID;
    st TEXT := 'pending_review';
BEGIN
    IF coalesce(p->>'proposed_doc_type', '') NOT IN ('technical_proposal', 'financial_proposal', 'eoi', 'contract', 'certificate') THEN
        RETURN jsonb_build_object('status', 'skipped', 'reason', 'not an accepted document type (ToRs stay in the opportunity pipeline)');
    END IF;
    SELECT id INTO existing_stage FROM ingestion_queue
     WHERE gmail_message_id = p->>'gmail_message_id' AND gmail_attachment_part = p->>'gmail_attachment_part';
    IF existing_stage IS NOT NULL THEN
        RETURN jsonb_build_object('status', 'already_staged', 'id', existing_stage);
    END IF;
    SELECT id INTO existing_doc FROM cortech_documents WHERE content_hash = h;
    IF existing_doc IS NULL THEN
        SELECT id INTO existing_stage FROM ingestion_queue WHERE content_hash = h AND status = 'pending_review';
    END IF;
    IF existing_doc IS NOT NULL OR existing_stage IS NOT NULL THEN
        st := 'duplicate';
    END IF;
    INSERT INTO ingestion_queue (source, status, content_hash, store, bucket, object_key, size_bytes, mime_type,
        original_filename, mailbox, gmail_message_id, gmail_thread_id, gmail_attachment_part, sender, recipients,
        subject, received_at, proposed_doc_type, proposed_metadata, classification_reason,
        extracted_text, duplicate_of_document_id)
    VALUES (coalesce(p->>'source', 'gmail'), st, h, p->>'store', p->>'bucket', p->>'object_key',
        (p->>'size_bytes')::bigint, coalesce(p->>'mime_type', 'application/octet-stream'), p->>'original_filename',
        p->>'mailbox', p->>'gmail_message_id', p->>'gmail_thread_id', p->>'gmail_attachment_part', p->>'sender',
        coalesce(ARRAY(SELECT jsonb_array_elements_text(p->'recipients')), '{}'), p->>'subject',
        (p->>'received_at')::timestamptz, p->>'proposed_doc_type', coalesce(p->'proposed_metadata', '{}'::jsonb),
        p->>'classification_reason',
        CASE WHEN p->>'proposed_doc_type' IN ('financial_proposal', 'contract')
                  OR coalesce((p->'proposed_metadata'->>'restricted')::boolean, FALSE) THEN NULL ELSE p->>'extracted_text' END,
        existing_doc)
    RETURNING id INTO new_id;
    -- A sent submission is canonical: pending drafts of the same type in the same thread step aside.
    IF coalesce(p->'proposed_metadata'->>'version_state', 'sent') = 'sent' AND p->>'gmail_thread_id' IS NOT NULL THEN
        UPDATE ingestion_queue SET status = 'duplicate', review_note = 'superseded by sent version ' || new_id::text
         WHERE status = 'pending_review' AND id <> new_id AND gmail_thread_id = p->>'gmail_thread_id'
           AND proposed_doc_type = p->>'proposed_doc_type' AND proposed_metadata->>'version_state' = 'draft';
    END IF;
    INSERT INTO bd_audit_log (actor, action, ingestion_id, detail)
    VALUES (coalesce(p->>'mailbox', 'ingester'), 'stage', new_id, st || ': ' || left(p->>'original_filename', 200));
    RETURN jsonb_build_object('status', st, 'id', new_id, 'duplicate_of', existing_doc);
END $$;

-- ── Review: approve (becomes canonical) or reject ──────────────────────────
CREATE OR REPLACE FUNCTION public.bd_approve_ingestion(p_actor TEXT, p_id UUID, p_overrides JSONB DEFAULT '{}'::jsonb)
RETURNS UUID
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    u bd_app_users;
    q ingestion_queue%ROWTYPE;
    doc_type TEXT;
    doc_id UUID;
    is_restricted BOOLEAN;
    is_draft BOOLEAN;
    prior_draft UUID;
    payload JSONB;
    v_type TEXT;
BEGIN
    u := bd_user(p_actor);
    IF u.email IS NULL OR u.app_role NOT IN ('editor', 'admin') THEN
        INSERT INTO bd_audit_log (actor, action, ingestion_id, detail) VALUES (coalesce(p_actor, '?'), 'denied', p_id, 'approve');
        RETURN NULL;  -- denial is returned, not raised, so the audit row commits
    END IF;
    SELECT * INTO q FROM ingestion_queue WHERE id = p_id FOR UPDATE;
    IF NOT FOUND OR q.status <> 'pending_review' THEN
        RAISE EXCEPTION 'ingestion % is not pending review', p_id;
    END IF;
    doc_type := coalesce(p_overrides->>'doc_type', q.proposed_doc_type);
    is_restricted := doc_type IN ('financial_proposal', 'financial_record', 'contract', 'cv')
        OR coalesce((q.proposed_metadata->>'restricted')::boolean, FALSE)
        OR coalesce((p_overrides->>'restricted')::boolean, FALSE);
    is_draft := q.proposed_metadata->>'version_state' = 'draft' AND doc_type IN ('technical_proposal', 'eoi') AND NOT is_restricted;
    IF is_restricted AND NOT (u.app_role = 'admin' AND u.can_view_restricted) THEN
        INSERT INTO bd_audit_log (actor, action, ingestion_id, detail) VALUES (u.email, 'denied', p_id, 'approve restricted');
        RETURN NULL;
    END IF;
    PERFORM bd_register_object(q.content_hash, q.store, q.bucket, q.object_key, q.size_bytes, q.mime_type);
    payload := ((q.proposed_metadata - 'restricted' - 'version_state' - 'gmail_labels') || (p_overrides - 'note' - 'restricted'))
        || jsonb_build_object(
            'doc_type', doc_type,
            'restricted', is_restricted,
            'lifecycle', CASE WHEN is_draft THEN 'draft'
                              WHEN doc_type IN ('technical_proposal', 'financial_proposal', 'eoi') THEN 'submitted'
                              ELSE 'reference' END,
            'origin', CASE WHEN is_draft THEN 'email_draft' ELSE 'email_import' END,
            'original_filename', q.original_filename,
            'content_hash', q.content_hash,
            'extracted_text', q.extracted_text,
            'extraction_status', CASE WHEN q.extracted_text IS NULL THEN 'pending' ELSE 'ready' END,
            'created_by', u.email,
            'metadata', jsonb_build_object('email', jsonb_build_object(
                'mailbox', q.mailbox, 'message_id', q.gmail_message_id, 'thread_id', q.gmail_thread_id, 'sender', q.sender,
                'subject', q.subject, 'received_at', q.received_at), 'ingestion_id', q.id));
    -- Drafts are versions: the sent submission supersedes an approved draft of the same thread and type.
    v_type := doc_type;
    IF NOT is_draft AND q.gmail_thread_id IS NOT NULL THEN
        SELECT d.id INTO prior_draft FROM cortech_documents d
         WHERE d.lifecycle = 'draft' AND d.origin = 'email_draft' AND d.doc_type = v_type
           AND d.metadata->'email'->>'thread_id' = q.gmail_thread_id
         ORDER BY d.created_at DESC LIMIT 1;
    END IF;
    IF prior_draft IS NOT NULL THEN
        doc_id := bd_supersede_document(prior_draft, payload);
    ELSE
        doc_id := bd_register_document(payload);
    END IF;
    UPDATE ingestion_queue SET status = 'approved', reviewed_by = u.email, reviewed_at = NOW(),
           review_note = p_overrides->>'note', created_document_id = doc_id WHERE id = p_id;
    INSERT INTO bd_audit_log (actor, action, ingestion_id, document_id) VALUES (u.email, 'approve', p_id, doc_id);
    RETURN doc_id;
END $$;

DROP FUNCTION IF EXISTS public.bd_reject_ingestion(TEXT, UUID, TEXT);
CREATE FUNCTION public.bd_reject_ingestion(p_actor TEXT, p_id UUID, p_note TEXT) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE u bd_app_users;
BEGIN
    u := bd_user(p_actor);
    IF u.email IS NULL OR u.app_role NOT IN ('editor', 'admin') THEN
        INSERT INTO bd_audit_log (actor, action, ingestion_id, detail) VALUES (coalesce(p_actor, '?'), 'denied', p_id, 'reject');
        RETURN FALSE;
    END IF;
    UPDATE ingestion_queue SET status = 'rejected', reviewed_by = u.email, reviewed_at = NOW(), review_note = p_note
     WHERE id = p_id AND status IN ('pending_review', 'duplicate');
    IF NOT FOUND THEN RAISE EXCEPTION 'ingestion % cannot be rejected', p_id; END IF;
    INSERT INTO bd_audit_log (actor, action, ingestion_id, detail) VALUES (u.email, 'reject', p_id, p_note);
    RETURN TRUE;
END $$;

-- ── Search and download: authorized and audited ────────────────────────────
-- Denials return NULL / FALSE / no rows instead of raising, so the 'denied' audit
-- row is committed with the caller's transaction; database/bd_db.py turns them into PermissionError.
CREATE OR REPLACE FUNCTION public.bd_search_documents(
    p_actor TEXT, p_query TEXT, p_doc_types TEXT[] DEFAULT NULL, p_limit INT DEFAULT 25,
    p_client_ip TEXT DEFAULT NULL, p_user_agent TEXT DEFAULT NULL
) RETURNS TABLE (id UUID, doc_type TEXT, title TEXT, client TEXT, country TEXT, outcome TEXT,
                 document_date DATE, restricted BOOLEAN, rank REAL)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE u bd_app_users; n INTEGER;
BEGIN
    u := bd_user(p_actor);
    IF u.email IS NULL THEN
        INSERT INTO bd_audit_log (actor, action, query, detail) VALUES (coalesce(p_actor, '?'), 'denied', p_query, 'search');
        RETURN;
    END IF;
    RETURN QUERY
        SELECT d.id, d.doc_type, d.title, d.client, d.country, d.outcome, d.document_date, d.restricted,
               ts_rank(d.search_vector, websearch_to_tsquery('simple', coalesce(p_query, ''))) AS rank
          FROM cortech_documents d
         WHERE d.lifecycle IN ('submitted', 'reference')
           AND (NOT d.restricted OR (u.app_role = 'admin' AND u.can_view_restricted))
           AND (p_doc_types IS NULL OR d.doc_type = ANY (p_doc_types))
           AND (coalesce(p_query, '') = '' OR d.search_vector @@ websearch_to_tsquery('simple', p_query))
         ORDER BY rank DESC, d.document_date DESC NULLS LAST
         LIMIT LEAST(GREATEST(p_limit, 1), 100);
    GET DIAGNOSTICS n = ROW_COUNT;
    INSERT INTO bd_audit_log (actor, action, query, filters, result_count, client_ip, user_agent)
    VALUES (u.email, 'search', p_query, jsonb_build_object('doc_types', p_doc_types), n, p_client_ip, p_user_agent);
END $$;

CREATE OR REPLACE FUNCTION public.bd_authorize_download(
    p_actor TEXT, p_document_id UUID, p_ttl_seconds INT DEFAULT 300,
    p_client_ip TEXT DEFAULT NULL, p_user_agent TEXT DEFAULT NULL
) RETURNS TABLE (grant_id UUID, store TEXT, bucket TEXT, object_key TEXT, filename TEXT, expires_at TIMESTAMPTZ)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE u bd_app_users; d cortech_documents%ROWTYPE; o document_objects%ROWTYPE; g UUID; exp TIMESTAMPTZ;
BEGIN
    u := bd_user(p_actor);
    SELECT * INTO d FROM cortech_documents WHERE cortech_documents.id = p_document_id;
    IF u.email IS NULL OR NOT FOUND OR d.content_hash IS NULL
       OR (d.restricted AND NOT (u.app_role = 'admin' AND u.can_view_restricted)) THEN
        INSERT INTO bd_audit_log (actor, action, document_id, client_ip, user_agent, detail)
        VALUES (coalesce(p_actor, '?'), 'denied', p_document_id, p_client_ip, p_user_agent, 'download');
        RETURN;
    END IF;
    SELECT * INTO o FROM document_objects WHERE content_hash = d.content_hash;
    exp := NOW() + make_interval(secs => LEAST(GREATEST(p_ttl_seconds, 30), 300));
    INSERT INTO bd_download_grants (actor, document_id, content_hash, expires_at)
    VALUES (u.email, d.id, d.content_hash, exp) RETURNING bd_download_grants.id INTO g;
    INSERT INTO bd_audit_log (actor, action, document_id, client_ip, user_agent, detail)
    VALUES (u.email, 'download', d.id, p_client_ip, p_user_agent, 'grant ' || g::text);
    RETURN QUERY SELECT g, o.store, o.bucket, o.object_key, d.original_filename, exp;
END $$;

-- ── Grants ─────────────────────────────────────────────────────────────────
DO $$
DECLARE t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY['bd_app_users', 'bd_audit_log', 'bd_download_grants', 'ingestion_queue', 'ingestion_cursors']
    LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC', t);
    END LOOP;
END $$;
-- Editors review the queue (read); the ingester keeps its cursor; nobody edits the audit log.
GRANT SELECT ON public.ingestion_queue TO bd_writer, bd_dashboard;
DROP POLICY IF EXISTS bd_read ON public.ingestion_queue;
CREATE POLICY bd_read ON public.ingestion_queue FOR SELECT TO bd_writer, bd_dashboard
    USING (proposed_doc_type NOT IN ('financial_proposal', 'contract') OR pg_has_role(current_user, 'bd_restricted_reader', 'MEMBER'));
GRANT SELECT, INSERT, UPDATE ON public.ingestion_cursors TO bd_ingester;
DROP POLICY IF EXISTS bd_cursor ON public.ingestion_cursors;
CREATE POLICY bd_cursor ON public.ingestion_cursors FOR ALL TO bd_ingester USING (true) WITH CHECK (true);
GRANT SELECT ON public.bd_audit_log TO bd_admin;
DROP POLICY IF EXISTS bd_read ON public.bd_audit_log;
CREATE POLICY bd_read ON public.bd_audit_log FOR SELECT TO bd_admin USING (true);
GRANT SELECT ON public.bd_app_users TO bd_admin;
DROP POLICY IF EXISTS bd_read ON public.bd_app_users;
CREATE POLICY bd_read ON public.bd_app_users FOR SELECT TO bd_admin USING (true);

DO $$
DECLARE f TEXT;
BEGIN
    FOREACH f IN ARRAY ARRAY['bd_user(text)', 'bd_stage_ingestion(jsonb)', 'bd_approve_ingestion(text,uuid,jsonb)',
        'bd_reject_ingestion(text,uuid,text)', 'bd_search_documents(text,text,text[],integer,text,text)',
        'bd_authorize_download(text,uuid,integer,text,text)']
    LOOP
        EXECUTE format('REVOKE ALL ON FUNCTION public.%s FROM PUBLIC', f);
    END LOOP;
END $$;
GRANT EXECUTE ON FUNCTION public.bd_stage_ingestion(jsonb) TO bd_ingester;
GRANT EXECUTE ON FUNCTION public.bd_approve_ingestion(text,uuid,jsonb), public.bd_reject_ingestion(text,uuid,text),
    public.bd_search_documents(text,text,text[],integer,text,text),
    public.bd_authorize_download(text,uuid,integer,text,text) TO bd_dashboard;
-- The local model never downloads raw files and never approves; it reads chunks and saves drafts (bd_model, 001).
