-- 005: dashboard uploads go through the review queue; CVs and restricted objects are closed to the model.
-- Portable SQL (plain PostgreSQL 16/17 and Supabase). Idempotent: safe to run twice.
-- Apply after 001-004. On Supabase, re-run 002_supabase_compat.sql afterwards.

-- Dashboard uploads may stage every library type, including CVs. Email stays limited to the five accepted types.
ALTER TABLE public.ingestion_queue DROP CONSTRAINT IF EXISTS ingestion_queue_proposed_doc_type_check;
ALTER TABLE public.ingestion_queue ADD CONSTRAINT ingestion_queue_proposed_doc_type_check CHECK (
    proposed_doc_type IN ('technical_proposal', 'financial_proposal', 'eoi', 'contract', 'certificate')
    OR (source = 'dashboard_upload' AND proposed_doc_type IN (
        'cv', 'deliverable', 'corporate', 'financial_record', 'bid_annex', 'archive', 'other')));

ALTER TABLE public.ingestion_queue ADD COLUMN IF NOT EXISTS uploaded_by TEXT;
ALTER TABLE public.ingestion_queue ADD COLUMN IF NOT EXISTS upload_meta JSONB NOT NULL DEFAULT '{}'::jsonb;

-- Objects registered while they wait for review. They become canonical only when approved.
ALTER TABLE public.document_objects ADD COLUMN IF NOT EXISTS staged_at TIMESTAMPTZ;

CREATE OR REPLACE FUNCTION public.bd_stage_ingestion(p JSONB) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    h TEXT := p->>'content_hash';
    existing_doc UUID;
    existing_stage UUID;
    new_id UUID;
    st TEXT := 'pending_review';
BEGIN
    IF coalesce(p->>'proposed_doc_type', '') NOT IN ('technical_proposal', 'financial_proposal', 'eoi', 'contract', 'certificate')
       AND NOT (p->>'source' = 'dashboard_upload'
                AND coalesce(p->>'proposed_doc_type', '') IN ('cv', 'deliverable', 'corporate', 'financial_record', 'bid_annex', 'archive', 'other')) THEN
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

CREATE OR REPLACE FUNCTION public.bd_stage_upload(p_actor TEXT, p JSONB) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    u bd_app_users;
    h TEXT := p->>'content_hash';
    t TEXT := coalesce(p->>'proposed_doc_type', '');
    existing_doc UUID;
    existing_stage UUID;
    staged JSONB;
BEGIN
    u := bd_user(p_actor);
    IF u.email IS NULL OR u.app_role NOT IN ('editor', 'admin') THEN
        INSERT INTO bd_audit_log (actor, action, detail)
        VALUES (coalesce(p_actor, '?'), 'denied', 'upload: ' || left(coalesce(p->>'original_filename', ''), 200));
        RETURN jsonb_build_object('status', 'denied', 'reason', 'only editors and admins can upload');
    END IF;
    IF t NOT IN ('technical_proposal', 'financial_proposal', 'eoi', 'contract', 'certificate',
                 'cv', 'deliverable', 'corporate', 'financial_record', 'bid_annex', 'archive', 'other') THEN
        RETURN jsonb_build_object('status', 'skipped', 'reason', 'not a library document type (ToRs stay in the opportunity pipeline)');
    END IF;
    SELECT id INTO existing_doc FROM cortech_documents WHERE content_hash = h;
    SELECT id INTO existing_stage FROM ingestion_queue WHERE content_hash = h AND status = 'pending_review';
    IF existing_doc IS NOT NULL OR existing_stage IS NOT NULL THEN
        INSERT INTO bd_audit_log (actor, action, ingestion_id, document_id, detail)
        VALUES (u.email, 'stage', existing_stage, existing_doc, 'upload duplicate: ' || left(coalesce(p->>'original_filename', ''), 200));
        RETURN jsonb_build_object('status', 'duplicate', 'id', existing_stage, 'duplicate_of', existing_doc);
    END IF;
    -- One document_objects row per hash, marked as staged until approval registers it as canonical.
    INSERT INTO document_objects (content_hash, store, bucket, object_key, size_bytes, mime_type, staged_at)
    VALUES (h, p->>'store', p->>'bucket', p->>'object_key', (p->>'size_bytes')::bigint,
            coalesce(p->>'mime_type', 'application/octet-stream'), NOW())
    ON CONFLICT (content_hash) DO NOTHING;
    staged := bd_stage_ingestion((p - 'source') || jsonb_build_object('source', 'dashboard_upload'));
    UPDATE ingestion_queue SET uploaded_by = u.email, upload_meta = coalesce(p->'upload_meta', '{}'::jsonb)
     WHERE id = (staged->>'id')::uuid;
    INSERT INTO bd_audit_log (actor, action, ingestion_id, detail)
    VALUES (u.email, 'stage', (staged->>'id')::uuid, 'dashboard upload ' || (staged->>'status') || ': ' || left(coalesce(p->>'original_filename', ''), 200));
    RETURN staged || jsonb_build_object('uploaded_by', u.email);
END $$;

-- Approval accepts the wider dashboard types and keeps the upload origin.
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
    IF q.source = 'gmail' AND doc_type NOT IN ('technical_proposal', 'financial_proposal', 'eoi', 'contract', 'certificate') THEN
        RAISE EXCEPTION 'email documents can only be approved as a proposal, EOI, contract or certificate';
    END IF;
    is_restricted := doc_type IN ('financial_proposal', 'financial_record', 'contract', 'cv')
        OR coalesce((q.proposed_metadata->>'restricted')::boolean, FALSE)
        OR coalesce((p_overrides->>'restricted')::boolean, FALSE);
    is_draft := q.proposed_metadata->>'version_state' = 'draft' AND doc_type IN ('technical_proposal', 'eoi') AND NOT is_restricted;
    IF is_restricted AND NOT (u.app_role = 'admin' AND u.can_view_restricted) THEN
        INSERT INTO bd_audit_log (actor, action, ingestion_id, detail) VALUES (u.email, 'denied', p_id, 'approve restricted');
        RETURN NULL;
    END IF;
    PERFORM bd_register_object(q.content_hash, q.store, q.bucket, q.object_key, q.size_bytes, q.mime_type);
    UPDATE document_objects SET staged_at = NULL WHERE content_hash = q.content_hash;
    payload := ((q.proposed_metadata - 'restricted' - 'version_state' - 'gmail_labels') || (p_overrides - 'note' - 'restricted'))
        || jsonb_build_object(
            'doc_type', doc_type,
            'restricted', is_restricted,
            'lifecycle', CASE WHEN is_draft THEN 'draft'
                              WHEN doc_type IN ('technical_proposal', 'financial_proposal', 'eoi') THEN 'submitted'
                              ELSE 'reference' END,
            'origin', CASE WHEN is_draft THEN 'email_draft'
                           WHEN q.source = 'dashboard_upload' THEN 'dashboard_upload'
                           ELSE 'email_import' END,
            'original_filename', q.original_filename,
            'content_hash', q.content_hash,
            'extracted_text', q.extracted_text,
            'extraction_status', CASE WHEN q.extracted_text IS NULL THEN 'pending' ELSE 'ready' END,
            'created_by', u.email,
            'metadata', CASE WHEN q.source = 'dashboard_upload'
                THEN jsonb_build_object('upload', q.upload_meta || jsonb_build_object('uploaded_by', q.uploaded_by), 'ingestion_id', q.id)
                ELSE jsonb_build_object('email', jsonb_build_object(
                    'mailbox', q.mailbox, 'message_id', q.gmail_message_id, 'thread_id', q.gmail_thread_id, 'sender', q.sender,
                    'subject', q.subject, 'received_at', q.received_at), 'ingestion_id', q.id) END);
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

-- The row trigger does not see TRUNCATE; block it too.
DROP TRIGGER IF EXISTS bd_audit_log_no_truncate ON public.bd_audit_log;
CREATE TRIGGER bd_audit_log_no_truncate BEFORE TRUNCATE ON public.bd_audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION public.bd_audit_append_only();

-- CV rows are personal data: only restricted readers (admins) may read cv_library.
REVOKE SELECT ON public.cv_library FROM bd_reader;
GRANT SELECT ON public.cv_library TO bd_restricted_reader;
DROP POLICY IF EXISTS bd_read ON public.cv_library;
CREATE POLICY bd_read ON public.cv_library FOR SELECT TO bd_restricted_reader USING (true);

-- The object catalogue lists restricted files' keys; keep it away from the model.
REVOKE SELECT ON public.document_objects FROM bd_reader;
GRANT SELECT ON public.document_objects TO bd_writer;
DROP POLICY IF EXISTS bd_read ON public.document_objects;
CREATE POLICY bd_read ON public.document_objects FOR SELECT TO bd_writer USING (true);

-- Queue rows of restricted types are visible only to restricted readers.
DROP POLICY IF EXISTS bd_read ON public.ingestion_queue;
CREATE POLICY bd_read ON public.ingestion_queue FOR SELECT TO bd_writer, bd_dashboard
    USING (proposed_doc_type NOT IN ('financial_proposal', 'financial_record', 'contract', 'cv')
           OR pg_has_role(current_user, 'bd_restricted_reader', 'MEMBER'));

-- A staged object waits for review; it is not an orphan while its queue row is open or kept as a record.
CREATE OR REPLACE VIEW public.bd_integrity_issues WITH (security_invoker = true) AS
SELECT 'orphan_object'::text AS issue, NULL::uuid AS document_id, o.content_hash AS detail
  FROM document_objects o
 WHERE NOT EXISTS (SELECT 1 FROM cortech_documents d WHERE d.content_hash = o.content_hash)
   AND NOT (o.staged_at IS NOT NULL AND EXISTS (SELECT 1 FROM ingestion_queue q WHERE q.content_hash = o.content_hash))
UNION ALL
SELECT 'object_never_verified', d.id, o.content_hash
  FROM document_objects o JOIN cortech_documents d ON d.content_hash = o.content_hash
 WHERE o.verified_at IS NULL OR o.verified_at < NOW() - INTERVAL '35 days'
UNION ALL
SELECT 'missing_type_row', d.id, d.doc_type
  FROM cortech_documents d
 WHERE (d.doc_type = 'technical_proposal' AND NOT EXISTS (SELECT 1 FROM technical_proposals x WHERE x.document_id = d.id))
    OR (d.doc_type = 'financial_proposal' AND NOT EXISTS (SELECT 1 FROM financial_proposals x WHERE x.document_id = d.id))
    OR (d.doc_type = 'eoi' AND NOT EXISTS (SELECT 1 FROM eois x WHERE x.document_id = d.id))
    OR (d.doc_type = 'cv' AND NOT EXISTS (SELECT 1 FROM cv_library x WHERE x.document_id = d.id))
    OR (d.doc_type = 'certificate' AND NOT EXISTS (SELECT 1 FROM certificates x WHERE x.document_id = d.id))
    OR (d.doc_type = 'contract' AND NOT EXISTS (SELECT 1 FROM contracts x WHERE x.document_id = d.id))
    OR (d.doc_type = 'deliverable' AND NOT EXISTS (SELECT 1 FROM project_deliverables x WHERE x.document_id = d.id))
    OR (d.doc_type IN ('corporate', 'financial_record') AND NOT EXISTS (SELECT 1 FROM corporate_documents x WHERE x.document_id = d.id))
UNION ALL
SELECT 'type_row_mismatch', d.id, d.doc_type || ' has a technical_proposals row'
  FROM technical_proposals x JOIN cortech_documents d ON d.id = x.document_id WHERE d.doc_type <> 'technical_proposal'
UNION ALL
SELECT 'type_row_mismatch', d.id, d.doc_type || ' has a financial_proposals row'
  FROM financial_proposals x JOIN cortech_documents d ON d.id = x.document_id WHERE d.doc_type <> 'financial_proposal'
UNION ALL
SELECT 'type_row_mismatch', d.id, d.doc_type || ' has a cv_library row'
  FROM cv_library x JOIN cortech_documents d ON d.id = x.document_id WHERE d.doc_type <> 'cv'
UNION ALL
SELECT 'superseded_without_successor', d.id, d.title
  FROM cortech_documents d
 WHERE d.lifecycle = 'superseded' AND NOT EXISTS (SELECT 1 FROM cortech_documents n WHERE n.supersedes_id = d.id)
UNION ALL
SELECT 'successor_of_live_row', n.id, 'supersedes ' || o.id::text || ' which is still ' || o.lifecycle
  FROM cortech_documents n JOIN cortech_documents o ON o.id = n.supersedes_id
 WHERE o.lifecycle NOT IN ('superseded', 'archived')
UNION ALL
SELECT 'possible_duplicate', min(d.id::text)::uuid, d.dedup_key || ' x' || count(*)
  FROM cortech_documents d
 WHERE d.dedup_key IS NOT NULL AND d.lifecycle NOT IN ('superseded', 'archived', 'draft')
 GROUP BY d.dedup_key, d.project_code HAVING count(*) > 1
UNION ALL
SELECT 'pair_from_ineligible_source', p.source_document_id, p.pair_hash
  FROM training_pairs p JOIN cortech_documents d ON d.id = p.source_document_id
 WHERE p.retired_in_version IS NULL AND p.weight > 0 AND NOT d.training_eligible
UNION ALL
SELECT 'chunks_on_inactive_document', d.id, d.lifecycle
  FROM cortech_documents d
 WHERE d.lifecycle IN ('superseded', 'archived', 'draft') AND EXISTS (SELECT 1 FROM document_chunks c WHERE c.document_id = d.id)
UNION ALL
SELECT 'project_outcome_mismatch', d.id, d.outcome || ' vs project ' || p.outcome
  FROM cortech_documents d JOIN cortech_projects p ON p.project_code = d.project_code
 WHERE d.lifecycle = 'submitted' AND d.doc_type IN ('technical_proposal', 'eoi', 'financial_proposal')
   AND p.outcome_confidence = 'confirmed' AND d.outcome <> p.outcome;
GRANT SELECT ON public.bd_integrity_issues TO bd_reader;

REVOKE ALL ON FUNCTION public.bd_stage_upload(text,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.bd_stage_upload(text,jsonb) TO bd_dashboard;
