-- BD.Cortech canonical document library: portable core (plain PostgreSQL 16/17 + pgvector).
--
-- Runs unchanged on self-hosted PostgreSQL or on Supabase. No auth.*, storage.*
-- or Supabase-only roles here: access is plain Postgres roles, grants and RLS.
-- Supabase-specific grants live in 002_supabase_compat.sql; the legacy-table
-- links (data_library_documents, library_documents) live in 003_legacy_links.sql.
--
-- Rules this schema enforces (one canonical copy, no contradictions):
--   * every raw file is one row in document_objects, keyed by its sha256;
--   * every document row points at exactly one object and every object is
--     used by at most one document (UNIQUE content_hash FK);
--   * a new version of a document supersedes the old row, never duplicates it;
--   * types, outcomes and lifecycle states are CHECK-constrained;
--   * restricted types (financial proposals, budgets, invoices, bank/tax records,
--     contracts, and CVs as personal data) are always restricted and never trainable;
--   * training_eligible is GENERATED, so it cannot disagree with the row;
--   * an unreviewed draft never enters training (lifecycle 'draft');
--   * application roles cannot INSERT/UPDATE/DELETE tables directly: all
--     writes go through the SECURITY DEFINER functions below.
--
-- Apply:   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f sql/bd_cortech/001_bd_cortech_library.sql
-- Idempotent: safe to re-run. Reverse (manual, owner only): drop the bd_* functions,
-- views and the tables in reverse order of creation; legacy tables are untouched.

CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- ── Roles (group roles; login users are created by the owner, see docs) ─────
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bd_reader') THEN CREATE ROLE bd_reader NOLOGIN; END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bd_restricted_reader') THEN CREATE ROLE bd_restricted_reader NOLOGIN; END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bd_model') THEN CREATE ROLE bd_model NOLOGIN; END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bd_writer') THEN CREATE ROLE bd_writer NOLOGIN; END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bd_admin') THEN CREATE ROLE bd_admin NOLOGIN; END IF;
END $$;
GRANT bd_reader TO bd_model;
GRANT bd_reader TO bd_writer;
GRANT bd_writer TO bd_admin;
GRANT bd_restricted_reader TO bd_admin;

-- ── Raw file bytes: one row per object in the object store ─────────────────
CREATE TABLE IF NOT EXISTS public.document_objects (
    content_hash TEXT PRIMARY KEY CHECK (content_hash ~ '^[0-9a-f]{64}$'),   -- sha256 of the bytes
    store TEXT NOT NULL CHECK (store IN ('supabase', 's3', 'r2', 'fs')),
    bucket TEXT NOT NULL,
    object_key TEXT NOT NULL,                     -- '<hash[0:2]>/<hash>/<safe filename>'
    size_bytes BIGINT NOT NULL CHECK (size_bytes >= 0),
    mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    verified_at TIMESTAMPTZ,                      -- last time the reconcile job re-hashed it
    UNIQUE (store, bucket, object_key)
);

-- ── Projects (one per bid folder) ──────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.cortech_projects (
    project_code TEXT PRIMARY KEY,                -- '040' from '040 GIZ - Somalia ...'
    project_name TEXT,
    client TEXT,
    donor TEXT,
    country TEXT,
    sectors TEXT[] NOT NULL DEFAULT '{}',
    tender_reference TEXT,
    outcome TEXT NOT NULL DEFAULT 'unknown' CHECK (outcome IN ('won', 'lost', 'pending', 'unknown')),
    outcome_confidence TEXT NOT NULL DEFAULT 'none'
        CHECK (outcome_confidence IN ('confirmed', 'high', 'medium', 'low', 'none', 'conflict')),
    outcome_evidence JSONB NOT NULL DEFAULT '[]'::jsonb,
    outcome_confirmed_by TEXT,
    score NUMERIC(6, 2),
    score_max NUMERIC(6, 2),
    drive_folder TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ── The canonical catalogue: one row per document version ──────────────────
CREATE TABLE IF NOT EXISTS public.cortech_documents (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    doc_type TEXT NOT NULL CHECK (doc_type IN (
        'technical_proposal', 'financial_proposal', 'eoi', 'cv', 'certificate', 'contract',
        'deliverable', 'corporate', 'financial_record', 'bid_annex', 'archive', 'other')),
    lifecycle TEXT NOT NULL DEFAULT 'reference' CHECK (lifecycle IN (
        'draft',        -- written by BD.Cortech or the hosted writer; not reviewed
        'submitted',    -- the version Cortech actually sent
        'reference',    -- non-bid documents (certificates, CVs, corporate, deliverables)
        'superseded',   -- replaced by a newer row (see supersedes_id on the newer row)
        'archived')),
    origin TEXT NOT NULL CHECK (origin IN (
        'drive_import', 'bucket_import', 'dashboard_upload', 'bd_cortech_draft', 'hosted_draft', 'manual')),
    title TEXT NOT NULL DEFAULT '',
    original_filename TEXT NOT NULL,
    file_extension TEXT NOT NULL DEFAULT '',
    content_hash TEXT UNIQUE REFERENCES public.document_objects(content_hash) ON DELETE RESTRICT,
    supersedes_id UUID UNIQUE REFERENCES public.cortech_documents(id) ON DELETE RESTRICT,
    version_no INTEGER NOT NULL DEFAULT 1 CHECK (version_no >= 1),
    dedup_key TEXT,                               -- normalised filename, for near-duplicate review
    -- Provenance only (not locations): where the row was imported from.
    source_drive_file_id TEXT UNIQUE,
    source_drive_path TEXT,
    legacy_library_document_id UUID UNIQUE,
    -- Shared bid metadata
    project_code TEXT REFERENCES public.cortech_projects(project_code) ON DELETE RESTRICT,
    client TEXT,
    donor TEXT,
    country TEXT,
    sectors TEXT[] NOT NULL DEFAULT '{}',
    tender_reference TEXT,
    document_date DATE,
    submission_date DATE,
    outcome TEXT NOT NULL DEFAULT 'unknown' CHECK (outcome IN ('won', 'lost', 'pending', 'unknown')),
    outcome_source TEXT,
    score NUMERIC(6, 2),
    score_max NUMERIC(6, 2),
    restricted BOOLEAN NOT NULL DEFAULT FALSE,
    third_party BOOLEAN NOT NULL DEFAULT FALSE,
    classification_reason TEXT,
    classifier_version TEXT,
    extraction_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (extraction_status IN ('pending', 'ready', 'needs_ocr', 'failed', 'restricted', 'skipped')),
    extraction_method TEXT,
    extraction_error TEXT,
    extracted_text TEXT,
    created_by TEXT,
    migration_batch_id UUID,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    training_eligible BOOLEAN GENERATED ALWAYS AS (
        NOT restricted
        AND extraction_status = 'ready'
        AND outcome <> 'lost'
        AND (
            (lifecycle = 'submitted' AND doc_type IN ('technical_proposal', 'eoi'))
            OR (lifecycle = 'reference' AND doc_type = 'deliverable')
        )
    ) STORED,
    search_vector TSVECTOR GENERATED ALWAYS AS (
        setweight(to_tsvector('simple'::regconfig, coalesce(title, '')), 'A') ||
        setweight(to_tsvector('simple'::regconfig, coalesce(original_filename, '')), 'A') ||
        setweight(to_tsvector('simple'::regconfig, coalesce(client, '') || ' ' || coalesce(tender_reference, '')), 'B') ||
        setweight(to_tsvector('english'::regconfig, left(coalesce(extracted_text, ''), 200000)), 'C')
    ) STORED,
    CONSTRAINT cortech_documents_bytes_ck CHECK (content_hash IS NOT NULL OR lifecycle = 'draft'),
    CONSTRAINT cortech_documents_restricted_types_ck CHECK (
        doc_type NOT IN ('financial_proposal', 'financial_record', 'contract', 'cv') OR restricted),
    CONSTRAINT cortech_documents_restricted_text_ck CHECK (
        NOT restricted OR extraction_status IN ('restricted', 'pending', 'skipped', 'ready')),
    CONSTRAINT cortech_documents_draft_types_ck CHECK (
        lifecycle <> 'draft' OR (doc_type IN ('technical_proposal', 'eoi') AND NOT restricted)),
    CONSTRAINT cortech_documents_draft_origin_ck CHECK (
        (lifecycle = 'draft') = (origin IN ('bd_cortech_draft', 'hosted_draft', 'email_draft'))
        OR lifecycle IN ('submitted', 'superseded', 'archived')),
    CONSTRAINT cortech_documents_not_self_ck CHECK (supersedes_id IS NULL OR supersedes_id <> id)
);
CREATE INDEX IF NOT EXISTS cortech_documents_type_idx ON public.cortech_documents (doc_type, lifecycle, outcome, restricted);
CREATE INDEX IF NOT EXISTS cortech_documents_project_idx ON public.cortech_documents (project_code);
CREATE INDEX IF NOT EXISTS cortech_documents_filter_idx ON public.cortech_documents (client, country, submission_date);
CREATE INDEX IF NOT EXISTS cortech_documents_sectors_idx ON public.cortech_documents USING GIN (sectors);
CREATE INDEX IF NOT EXISTS cortech_documents_search_idx ON public.cortech_documents USING GIN (search_vector);
CREATE INDEX IF NOT EXISTS cortech_documents_dedup_idx ON public.cortech_documents (dedup_key) WHERE lifecycle NOT IN ('superseded', 'archived');
CREATE INDEX IF NOT EXISTS cortech_documents_batch_idx ON public.cortech_documents (migration_batch_id) WHERE migration_batch_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS cortech_documents_eligible_idx ON public.cortech_documents (training_eligible) WHERE training_eligible;

-- ── One row per document type, 1:1 with cortech_documents ──────────────────
CREATE TABLE IF NOT EXISTS public.technical_proposals (
    document_id UUID PRIMARY KEY REFERENCES public.cortech_documents(id) ON DELETE CASCADE,
    assignment_title TEXT,
    submission_kind TEXT CHECK (submission_kind IN ('technical', 'combined_technical_financial', 'concept_note', 'other')),
    selection_method TEXT,
    lead_firm TEXT,
    partners TEXT[] NOT NULL DEFAULT '{}',
    key_experts TEXT[] NOT NULL DEFAULT '{}',
    page_count INTEGER,
    section_count INTEGER,
    tor_document_id UUID REFERENCES public.cortech_documents(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS public.financial_proposals (
    document_id UUID PRIMARY KEY REFERENCES public.cortech_documents(id) ON DELETE CASCADE,
    technical_proposal_id UUID REFERENCES public.cortech_documents(id) ON DELETE SET NULL,
    currency TEXT,
    total_amount NUMERIC(14, 2),
    level_of_effort_days NUMERIC(8, 1),
    pricing_basis TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS public.eois (
    document_id UUID PRIMARY KEY REFERENCES public.cortech_documents(id) ON DELETE CASCADE,
    assignment_title TEXT,
    firm_role TEXT CHECK (firm_role IN ('lead', 'partner', 'subconsultant', 'sole')),
    partners TEXT[] NOT NULL DEFAULT '{}',
    shortlisted BOOLEAN,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS public.cv_library (
    document_id UUID PRIMARY KEY REFERENCES public.cortech_documents(id) ON DELETE CASCADE,
    consultant_id UUID,                           -- consultants.id (legacy table; no FK so the core stays portable)
    full_name TEXT,
    role_title TEXT,
    years_experience NUMERIC(4, 1),
    highest_degree TEXT,
    languages TEXT[] NOT NULL DEFAULT '{}',
    countries TEXT[] NOT NULL DEFAULT '{}',
    sectors TEXT[] NOT NULL DEFAULT '{}',
    cv_date DATE,
    is_current BOOLEAN NOT NULL DEFAULT TRUE,
    consent_on_file BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS public.certificates (
    document_id UUID PRIMARY KEY REFERENCES public.cortech_documents(id) ON DELETE CASCADE,
    certificate_kind TEXT NOT NULL DEFAULT 'other' CHECK (certificate_kind IN (
        'registration', 'licence', 'tax_compliance', 'iso', 'permit', 'membership', 'completion', 'other')),
    legal_entity TEXT,
    jurisdiction TEXT,
    issuing_authority TEXT,
    certificate_number TEXT,
    standard TEXT,
    issued_on DATE,
    expires_on DATE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS certificates_expiry_idx ON public.certificates (expires_on);
CREATE TABLE IF NOT EXISTS public.contracts (
    document_id UUID PRIMARY KEY REFERENCES public.cortech_documents(id) ON DELETE CASCADE,
    contract_kind TEXT CHECK (contract_kind IN (
        'contract', 'award_letter', 'purchase_order', 'subcontract', 'consortium', 'mou', 'amendment', 'other')),
    counterparty TEXT,
    signed_on DATE,
    start_date DATE,
    end_date DATE,
    contract_value NUMERIC(14, 2),
    currency TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS public.project_deliverables (
    document_id UUID PRIMARY KEY REFERENCES public.cortech_documents(id) ON DELETE CASCADE,
    deliverable_kind TEXT CHECK (deliverable_kind IN (
        'inception', 'report', 'final_report', 'tool', 'presentation', 'work_plan', 'other')),
    is_final BOOLEAN,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS public.corporate_documents (
    document_id UUID PRIMARY KEY REFERENCES public.cortech_documents(id) ON DELETE CASCADE,
    corporate_kind TEXT CHECK (corporate_kind IN (
        'company_profile', 'references', 'policy', 'membership', 'office_admin', 'financial_record', 'other')),
    valid_until DATE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ── Retrieval ──────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.document_chunks (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    document_id UUID NOT NULL REFERENCES public.cortech_documents(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL CHECK (chunk_index >= 0),
    section_label TEXT,
    heading TEXT,
    content TEXT NOT NULL,
    token_estimate INTEGER,
    content_hash TEXT NOT NULL,
    restricted BOOLEAN NOT NULL DEFAULT FALSE,
    embedding vector(1536),
    embedding_model TEXT NOT NULL DEFAULT 'text-embedding-3-small',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (document_id, chunk_index)
);
CREATE INDEX IF NOT EXISTS document_chunks_section_idx ON public.document_chunks (section_label, restricted);
CREATE INDEX IF NOT EXISTS document_chunks_embedding_hnsw
    ON public.document_chunks USING hnsw (embedding vector_cosine_ops);

-- ── Generated style material (replaces committed style_guides/*.md) ────────
CREATE TABLE IF NOT EXISTS public.style_artifacts (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    kind TEXT NOT NULL CHECK (kind IN ('voice_exemplars', 'eoi_style', 'full_proposal_style')),
    version INTEGER NOT NULL CHECK (version >= 1),
    content TEXT NOT NULL,
    source_document_ids UUID[] NOT NULL DEFAULT '{}',
    generated_by TEXT NOT NULL,
    active BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (kind, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS style_artifacts_one_active_uidx ON public.style_artifacts (kind) WHERE active;

-- ── Training data and models ───────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.training_dataset_versions (
    version INTEGER PRIMARY KEY CHECK (version >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    pair_count INTEGER NOT NULL DEFAULT 0,
    train_count INTEGER NOT NULL DEFAULT 0,
    eval_count INTEGER NOT NULL DEFAULT 0,
    test_count INTEGER NOT NULL DEFAULT 0,
    new_pairs INTEGER NOT NULL DEFAULT 0,
    manifest_sha256 TEXT,
    trigger_reason TEXT,
    notes TEXT
);
CREATE TABLE IF NOT EXISTS public.training_pairs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    pair_hash TEXT NOT NULL UNIQUE,
    pair_kind TEXT NOT NULL DEFAULT 'sft' CHECK (pair_kind IN ('sft', 'preference')),
    task TEXT NOT NULL CHECK (task IN ('section_draft', 'eoi_draft', 'cv_summary', 'cover_letter',
                                       'compliance_row', 'executive_summary', 'rewrite_to_house_style')),
    system_prompt TEXT,
    instruction TEXT NOT NULL,
    input TEXT NOT NULL DEFAULT '',
    response TEXT NOT NULL,
    rejected_response TEXT,
    source_document_id UUID NOT NULL REFERENCES public.cortech_documents(id) ON DELETE CASCADE,
    project_code TEXT,
    section_label TEXT,
    outcome TEXT NOT NULL DEFAULT 'unknown' CHECK (outcome IN ('won', 'lost', 'pending', 'unknown')),
    weight REAL NOT NULL DEFAULT 1.0 CHECK (weight >= 0),
    split TEXT NOT NULL CHECK (split IN ('train', 'eval', 'test')),
    synthetic BOOLEAN NOT NULL DEFAULT FALSE,
    dataset_version INTEGER REFERENCES public.training_dataset_versions(version),
    retired_in_version INTEGER REFERENCES public.training_dataset_versions(version),
    generator_version TEXT,
    quality_flags JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT training_pairs_preference_ck CHECK (pair_kind <> 'preference' OR rejected_response IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS training_pairs_version_idx ON public.training_pairs (dataset_version, split) WHERE retired_in_version IS NULL;
CREATE INDEX IF NOT EXISTS training_pairs_source_idx ON public.training_pairs (source_document_id);

CREATE TABLE IF NOT EXISTS public.training_runs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    dataset_version INTEGER NOT NULL REFERENCES public.training_dataset_versions(version),
    base_model TEXT NOT NULL,
    method TEXT NOT NULL DEFAULT 'bf16_lora' CHECK (method IN ('bf16_lora', 'qlora', 'full', 'dpo', 'orpo')),
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN (
        'queued', 'provisioning', 'running', 'evaluating', 'passed', 'failed', 'cancelled')),
    trigger_reason TEXT,
    gpu_provider TEXT,
    gpu_type TEXT,
    gpu_hours NUMERIC(6, 2),
    cost_usd NUMERIC(8, 2),
    hyperparameters JSONB NOT NULL DEFAULT '{}'::jsonb,
    metrics JSONB NOT NULL DEFAULT '{}'::jsonb,
    eval_report JSONB,
    artifact_uri TEXT,
    instance_deleted_at TIMESTAMPTZ,
    requested_by TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS training_runs_one_active_uidx
    ON public.training_runs ((TRUE)) WHERE status IN ('queued', 'provisioning', 'running', 'evaluating');

CREATE TABLE IF NOT EXISTS public.model_versions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    model_name TEXT NOT NULL DEFAULT 'bd.cortech',
    version TEXT NOT NULL,
    ollama_tag TEXT NOT NULL,
    training_run_id UUID REFERENCES public.training_runs(id) ON DELETE SET NULL,
    base_model TEXT NOT NULL,
    quantization TEXT,
    gguf_sha256 TEXT,
    size_bytes BIGINT,
    eval_score NUMERIC(6, 4),
    baseline_score NUMERIC(6, 4),
    status TEXT NOT NULL DEFAULT 'candidate' CHECK (status IN (
        'candidate', 'approved', 'deployed', 'retired', 'rolled_back', 'rejected')),
    deployed_host TEXT,
    deployed_at TIMESTAMPTZ,
    notes TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (model_name, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS model_versions_one_deployed_uidx
    ON public.model_versions (model_name) WHERE status = 'deployed';

CREATE TABLE IF NOT EXISTS public.learning_events (
    id BIGSERIAL PRIMARY KEY,
    document_id UUID NOT NULL REFERENCES public.cortech_documents(id) ON DELETE CASCADE,
    event TEXT NOT NULL CHECK (event IN ('became_eligible', 'outcome_changed', 'no_longer_eligible')),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'processing', 'done', 'skipped', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    processed_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS learning_events_pending_idx ON public.learning_events (status, created_at) WHERE status = 'pending';

-- ── Triggers ───────────────────────────────────────────────────────────────
CREATE OR REPLACE FUNCTION public.bd_touch_updated_at() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
    NEW.updated_at := NOW();
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS cortech_documents_touch ON public.cortech_documents;
CREATE TRIGGER cortech_documents_touch BEFORE UPDATE ON public.cortech_documents
    FOR EACH ROW EXECUTE FUNCTION public.bd_touch_updated_at();
DROP TRIGGER IF EXISTS cortech_projects_touch ON public.cortech_projects;
CREATE TRIGGER cortech_projects_touch BEFORE UPDATE ON public.cortech_projects
    FOR EACH ROW EXECUTE FUNCTION public.bd_touch_updated_at();

-- Queue learning work when a row becomes trainable, stops being trainable, or its outcome changes.
CREATE OR REPLACE FUNCTION public.bd_enqueue_learning() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.training_eligible THEN
            INSERT INTO learning_events (document_id, event) VALUES (NEW.id, 'became_eligible');
        END IF;
    ELSIF NEW.training_eligible AND NOT OLD.training_eligible THEN
        INSERT INTO learning_events (document_id, event) VALUES (NEW.id, 'became_eligible');
    ELSIF OLD.training_eligible AND NOT NEW.training_eligible THEN
        INSERT INTO learning_events (document_id, event) VALUES (NEW.id, 'no_longer_eligible');
    ELSIF NEW.training_eligible AND NEW.outcome IS DISTINCT FROM OLD.outcome THEN
        INSERT INTO learning_events (document_id, event) VALUES (NEW.id, 'outcome_changed');
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS cortech_documents_learning ON public.cortech_documents;
CREATE TRIGGER cortech_documents_learning AFTER INSERT OR UPDATE ON public.cortech_documents
    FOR EACH ROW EXECUTE FUNCTION public.bd_enqueue_learning();

-- A training pair may only come from a trainable document.
CREATE OR REPLACE FUNCTION public.bd_guard_training_pair() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM cortech_documents d WHERE d.id = NEW.source_document_id AND d.training_eligible) THEN
        RAISE EXCEPTION 'training pair source % is not training_eligible (draft, restricted, lost or not extracted)',
            NEW.source_document_id USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS training_pairs_guard ON public.training_pairs;
CREATE TRIGGER training_pairs_guard BEFORE INSERT ON public.training_pairs
    FOR EACH ROW EXECUTE FUNCTION public.bd_guard_training_pair();

-- Chunks inherit the document's restriction.
CREATE OR REPLACE FUNCTION public.bd_chunk_restriction() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
    SELECT d.restricted INTO NEW.restricted FROM cortech_documents d WHERE d.id = NEW.document_id;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS document_chunks_restriction ON public.document_chunks;
CREATE TRIGGER document_chunks_restriction BEFORE INSERT OR UPDATE ON public.document_chunks
    FOR EACH ROW EXECUTE FUNCTION public.bd_chunk_restriction();

-- ── Controlled write functions (the only write path for app roles) ─────────
CREATE OR REPLACE FUNCTION public.bd_register_object(
    p_content_hash TEXT, p_store TEXT, p_bucket TEXT, p_object_key TEXT, p_size_bytes BIGINT,
    p_mime_type TEXT DEFAULT 'application/octet-stream'
) RETURNS TEXT
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE existing document_objects%ROWTYPE;
BEGIN
    SELECT * INTO existing FROM document_objects WHERE content_hash = p_content_hash;
    IF FOUND THEN
        IF existing.size_bytes <> p_size_bytes THEN
            RAISE EXCEPTION 'object % already registered with size % (got %)', p_content_hash, existing.size_bytes, p_size_bytes;
        END IF;
        RETURN p_content_hash;   -- same bytes already stored: no second copy
    END IF;
    INSERT INTO document_objects (content_hash, store, bucket, object_key, size_bytes, mime_type, verified_at)
    VALUES (p_content_hash, p_store, p_bucket, p_object_key, p_size_bytes, coalesce(p_mime_type, 'application/octet-stream'), NOW());
    RETURN p_content_hash;
END $$;

-- Insert one document (and its per-type row). Idempotent on content_hash and
-- on source_drive_file_id: re-running an import returns the existing id.
CREATE OR REPLACE FUNCTION public.bd_register_document(p JSONB) RETURNS UUID
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    new_id UUID;
    t TEXT := p->>'doc_type';
    sub JSONB := coalesce(p->'subtype', '{}'::jsonb);
BEGIN
    SELECT id INTO new_id FROM cortech_documents
     WHERE (p->>'content_hash' IS NOT NULL AND content_hash = p->>'content_hash')
        OR (p->>'source_drive_file_id' IS NOT NULL AND source_drive_file_id = p->>'source_drive_file_id')
        OR (p->>'legacy_library_document_id' IS NOT NULL AND legacy_library_document_id = (p->>'legacy_library_document_id')::uuid)
     LIMIT 1;
    IF new_id IS NOT NULL THEN
        RETURN new_id;
    END IF;
    IF p->>'project_code' IS NOT NULL THEN
        INSERT INTO cortech_projects (project_code, project_name, client, country, drive_folder)
        VALUES (p->>'project_code', p->>'project_name', p->>'client', p->>'country', p->>'drive_folder')
        ON CONFLICT (project_code) DO NOTHING;
    END IF;
    INSERT INTO cortech_documents (
        doc_type, lifecycle, origin, title, original_filename, file_extension, content_hash, dedup_key,
        source_drive_file_id, source_drive_path, legacy_library_document_id, project_code, client, donor,
        country, sectors, tender_reference, document_date, submission_date, outcome, outcome_source,
        restricted, third_party, classification_reason, classifier_version, extraction_status,
        extraction_method, extracted_text, created_by, migration_batch_id, metadata)
    VALUES (
        t, coalesce(p->>'lifecycle', 'reference'), p->>'origin', coalesce(p->>'title', ''),
        p->>'original_filename', coalesce(p->>'file_extension', ''), p->>'content_hash', p->>'dedup_key',
        p->>'source_drive_file_id', p->>'source_drive_path', (p->>'legacy_library_document_id')::uuid,
        p->>'project_code', p->>'client', p->>'donor', p->>'country',
        coalesce(ARRAY(SELECT jsonb_array_elements_text(p->'sectors')), '{}'), p->>'tender_reference',
        (p->>'document_date')::date, (p->>'submission_date')::date, coalesce(p->>'outcome', 'unknown'),
        p->>'outcome_source',
        coalesce((p->>'restricted')::boolean, FALSE) OR t IN ('financial_proposal', 'financial_record', 'contract', 'cv'),
        coalesce((p->>'third_party')::boolean, FALSE), p->>'classification_reason', p->>'classifier_version',
        coalesce(p->>'extraction_status', 'pending'), p->>'extraction_method',
        CASE WHEN t IN ('financial_proposal', 'financial_record', 'contract') THEN NULL ELSE p->>'extracted_text' END,
        p->>'created_by', (p->>'migration_batch_id')::uuid, coalesce(p->'metadata', '{}'::jsonb))
    RETURNING id INTO new_id;

    IF t = 'technical_proposal' THEN
        INSERT INTO technical_proposals (document_id, assignment_title, submission_kind)
        VALUES (new_id, sub->>'assignment_title', sub->>'submission_kind');
    ELSIF t = 'financial_proposal' THEN
        INSERT INTO financial_proposals (document_id, currency) VALUES (new_id, sub->>'currency');
    ELSIF t = 'eoi' THEN
        INSERT INTO eois (document_id, assignment_title) VALUES (new_id, sub->>'assignment_title');
    ELSIF t = 'cv' THEN
        INSERT INTO cv_library (document_id, full_name, role_title, consultant_id)
        VALUES (new_id, sub->>'full_name', sub->>'role_title', (sub->>'consultant_id')::uuid);
    ELSIF t = 'certificate' THEN
        INSERT INTO certificates (document_id, certificate_kind, legal_entity, jurisdiction)
        VALUES (new_id, coalesce(sub->>'certificate_kind', 'other'), sub->>'legal_entity', sub->>'jurisdiction');
    ELSIF t = 'contract' THEN
        INSERT INTO contracts (document_id, contract_kind, counterparty)
        VALUES (new_id, sub->>'contract_kind', sub->>'counterparty');
    ELSIF t = 'deliverable' THEN
        INSERT INTO project_deliverables (document_id, deliverable_kind, is_final)
        VALUES (new_id, sub->>'deliverable_kind', (sub->>'is_final')::boolean);
    ELSIF t IN ('corporate', 'financial_record') THEN
        INSERT INTO corporate_documents (document_id, corporate_kind) VALUES (new_id, sub->>'corporate_kind');
    END IF;
    RETURN new_id;
END $$;

-- New version of an existing document: the old row becomes 'superseded'.
CREATE OR REPLACE FUNCTION public.bd_supersede_document(p_old_id UUID, p JSONB) RETURNS UUID
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE old_row cortech_documents%ROWTYPE; new_id UUID;
BEGIN
    SELECT * INTO old_row FROM cortech_documents WHERE id = p_old_id FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'document % not found', p_old_id; END IF;
    IF old_row.lifecycle IN ('superseded', 'archived') THEN
        RAISE EXCEPTION 'document % is already %', p_old_id, old_row.lifecycle;
    END IF;
    new_id := bd_register_document(p || jsonb_build_object('doc_type', coalesce(p->>'doc_type', old_row.doc_type),
                                                           'project_code', coalesce(p->>'project_code', old_row.project_code)));
    IF new_id = p_old_id THEN RAISE EXCEPTION 'new version has the same bytes as the old one'; END IF;
    UPDATE cortech_documents SET lifecycle = 'superseded' WHERE id = p_old_id;
    UPDATE cortech_documents SET supersedes_id = p_old_id, version_no = old_row.version_no + 1 WHERE id = new_id;
    RETURN new_id;
END $$;

-- The model (or the hosted writer) saves a draft. Drafts never train.
CREATE OR REPLACE FUNCTION public.bd_submit_draft(p JSONB) RETURNS UUID
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    IF coalesce(p->>'doc_type', '') NOT IN ('technical_proposal', 'eoi') THEN
        RAISE EXCEPTION 'drafts must be technical_proposal or eoi';
    END IF;
    RETURN bd_register_document(
        (p - 'content_hash' - 'restricted' - 'lifecycle' - 'source_drive_file_id' - 'legacy_library_document_id')
        || jsonb_build_object(
            'lifecycle', 'draft',
            'origin', CASE WHEN p->>'origin' = 'hosted_draft' THEN 'hosted_draft' ELSE 'bd_cortech_draft' END,
            'restricted', FALSE,
            'extraction_status', 'ready',
            'extraction_method', 'generated',
            'original_filename', coalesce(p->>'original_filename', 'draft.md')));
END $$;

-- A person marks the reviewed, final file as submitted. Only now can it train.
CREATE OR REPLACE FUNCTION public.bd_mark_submitted(
    p_document_id UUID, p_final_content_hash TEXT, p_submission_date DATE, p_final_text TEXT DEFAULT NULL
) RETURNS VOID
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM document_objects WHERE content_hash = p_final_content_hash) THEN
        RAISE EXCEPTION 'register the final file with bd_register_object first';
    END IF;
    UPDATE cortech_documents
       SET lifecycle = 'submitted',
           content_hash = p_final_content_hash,
           submission_date = p_submission_date,
           outcome = CASE WHEN outcome = 'unknown' THEN 'pending' ELSE outcome END,
           outcome_source = coalesce(outcome_source, 'submitted'),
           extracted_text = coalesce(p_final_text, extracted_text)
     WHERE id = p_document_id AND lifecycle = 'draft';
    IF NOT FOUND THEN RAISE EXCEPTION 'document % is not a draft', p_document_id; END IF;
END $$;

CREATE OR REPLACE FUNCTION public.bd_set_outcome(
    p_project_code TEXT, p_outcome TEXT, p_source TEXT, p_confirmed_by TEXT DEFAULT NULL,
    p_score NUMERIC DEFAULT NULL, p_score_max NUMERIC DEFAULT NULL
) RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE n INTEGER;
BEGIN
    UPDATE cortech_projects
       SET outcome = p_outcome,
           outcome_confidence = CASE WHEN p_confirmed_by IS NOT NULL THEN 'confirmed' ELSE outcome_confidence END,
           outcome_confirmed_by = coalesce(p_confirmed_by, outcome_confirmed_by),
           score = coalesce(p_score, score), score_max = coalesce(p_score_max, score_max)
     WHERE project_code = p_project_code;
    UPDATE cortech_documents
       SET outcome = p_outcome, outcome_source = p_source,
           score = coalesce(p_score, score), score_max = coalesce(p_score_max, score_max)
     WHERE project_code = p_project_code
       AND doc_type IN ('technical_proposal', 'financial_proposal', 'eoi')
       AND lifecycle IN ('submitted', 'superseded');
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END $$;

CREATE OR REPLACE FUNCTION public.bd_set_extraction(
    p_document_id UUID, p_status TEXT, p_method TEXT, p_text TEXT, p_error TEXT DEFAULT NULL
) RETURNS VOID
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    UPDATE cortech_documents
       SET extraction_status = CASE WHEN restricted AND doc_type <> 'cv' THEN 'restricted' ELSE p_status END,
           extraction_method = p_method,
           extracted_text = CASE WHEN restricted AND doc_type <> 'cv' THEN NULL ELSE p_text END,  -- CV text kept for admin team matching
           extraction_error = p_error
     WHERE id = p_document_id;
END $$;

CREATE OR REPLACE FUNCTION public.bd_replace_chunks(p_document_id UUID, p_chunks JSONB) RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE n INTEGER;
BEGIN
    DELETE FROM document_chunks WHERE document_id = p_document_id;
    INSERT INTO document_chunks (document_id, chunk_index, section_label, heading, content, token_estimate,
                                 content_hash, embedding, embedding_model)
    SELECT p_document_id, (c->>'chunk_index')::int, c->>'section_label', c->>'heading', c->>'content',
           (c->>'token_estimate')::int, c->>'content_hash', (c->>'embedding')::vector,
           coalesce(c->>'embedding_model', 'text-embedding-3-small')
      FROM jsonb_array_elements(p_chunks) AS c;
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END $$;

CREATE OR REPLACE FUNCTION public.bd_add_training_pairs(p_pairs JSONB) RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE n INTEGER;
BEGIN
    INSERT INTO training_pairs (pair_hash, pair_kind, task, system_prompt, instruction, input, response,
        rejected_response, source_document_id, project_code, section_label, outcome, weight, split,
        synthetic, generator_version, quality_flags)
    SELECT r->>'pair_hash', coalesce(r->>'pair_kind', 'sft'), r->>'task', r->>'system_prompt', r->>'instruction',
           coalesce(r->>'input', ''), r->>'response', r->>'rejected_response', (r->>'source_document_id')::uuid,
           r->>'project_code', r->>'section_label', coalesce(r->>'outcome', 'unknown'),
           coalesce((r->>'weight')::real, 1.0), r->>'split', coalesce((r->>'synthetic')::boolean, FALSE),
           r->>'generator_version', coalesce(r->'quality_flags', '{}'::jsonb)
      FROM jsonb_array_elements(p_pairs) AS r
    ON CONFLICT (pair_hash) DO NOTHING;
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END $$;

-- Retire pairs whose source stopped being trainable (and reweight on outcome change).
CREATE OR REPLACE FUNCTION public.bd_sync_pairs_with_source(p_document_id UUID, p_retire_version INTEGER DEFAULT NULL)
RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE d cortech_documents%ROWTYPE; n INTEGER;
BEGIN
    SELECT * INTO d FROM cortech_documents WHERE id = p_document_id;
    IF NOT FOUND OR NOT d.training_eligible THEN
        UPDATE training_pairs SET weight = 0, retired_in_version = coalesce(p_retire_version, retired_in_version)
         WHERE source_document_id = p_document_id AND retired_in_version IS NULL;
    ELSE
        UPDATE training_pairs
           SET outcome = d.outcome,
               weight = CASE d.outcome WHEN 'won' THEN 1.0 WHEN 'pending' THEN 0.8 ELSE 0.7 END
         WHERE source_document_id = p_document_id AND retired_in_version IS NULL;
    END IF;
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END $$;

CREATE OR REPLACE FUNCTION public.bd_archive_document(p_document_id UUID, p_reason TEXT) RETURNS VOID
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    UPDATE cortech_documents
       SET lifecycle = 'archived', metadata = metadata || jsonb_build_object('archived_reason', p_reason)
     WHERE id = p_document_id;
END $$;

CREATE OR REPLACE FUNCTION public.bd_publish_style_artifact(p_kind TEXT, p_content TEXT, p_sources UUID[], p_generated_by TEXT)
RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE v INTEGER;
BEGIN
    SELECT coalesce(max(version), 0) + 1 INTO v FROM style_artifacts WHERE kind = p_kind;
    UPDATE style_artifacts SET active = FALSE WHERE kind = p_kind AND active;
    INSERT INTO style_artifacts (kind, version, content, source_document_ids, generated_by, active)
    VALUES (p_kind, v, p_content, coalesce(p_sources, '{}'), p_generated_by, TRUE);
    RETURN v;
END $$;

CREATE OR REPLACE FUNCTION public.bd_mark_object_verified(p_content_hash TEXT) RETURNS VOID
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
    UPDATE document_objects SET verified_at = NOW() WHERE content_hash = p_content_hash;
$$;

-- Undo one scripted import batch (admin only). Returns objects left without a document.
CREATE OR REPLACE FUNCTION public.bd_rollback_batch(p_batch UUID)
RETURNS TABLE (content_hash TEXT, store TEXT, bucket TEXT, object_key TEXT)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE hashes TEXT[];
BEGIN
    SELECT array_agg(d.content_hash) INTO hashes FROM cortech_documents d
     WHERE d.migration_batch_id = p_batch AND d.content_hash IS NOT NULL;
    IF EXISTS (SELECT 1 FROM cortech_documents n JOIN cortech_documents o ON o.id = n.supersedes_id
                WHERE o.migration_batch_id = p_batch AND n.migration_batch_id IS DISTINCT FROM p_batch) THEN
        RAISE EXCEPTION 'batch % has documents superseded by later rows; roll those back first', p_batch;
    END IF;
    DELETE FROM learning_events e USING cortech_documents d WHERE e.document_id = d.id AND d.migration_batch_id = p_batch;
    DELETE FROM cortech_documents d WHERE d.migration_batch_id = p_batch;
    RETURN QUERY
        DELETE FROM document_objects o
         WHERE o.content_hash = ANY (coalesce(hashes, '{}'))
           AND NOT EXISTS (SELECT 1 FROM cortech_documents d WHERE d.content_hash = o.content_hash)
        RETURNING o.content_hash, o.store, o.bucket, o.object_key;
END $$;

-- ── Retrieval function (SECURITY INVOKER: RLS decides what the caller sees) ─
CREATE OR REPLACE FUNCTION public.match_document_chunks(
    query_embedding vector(1536),
    match_threshold FLOAT DEFAULT 0.3,
    match_count INT DEFAULT 8,
    p_doc_types TEXT[] DEFAULT NULL,
    p_section_labels TEXT[] DEFAULT NULL,
    p_outcomes TEXT[] DEFAULT NULL
) RETURNS TABLE (
    chunk_id UUID, document_id UUID, doc_type TEXT, title TEXT, client TEXT, outcome TEXT,
    section_label TEXT, heading TEXT, content TEXT, similarity FLOAT
)
LANGUAGE sql STABLE SET search_path = public, pg_temp AS $$
    SELECT c.id, d.id, d.doc_type, d.title, d.client, d.outcome, c.section_label, c.heading, c.content,
           1 - (c.embedding <=> query_embedding) AS similarity
      FROM document_chunks c
      JOIN cortech_documents d ON d.id = c.document_id
     WHERE c.embedding IS NOT NULL
       AND d.lifecycle IN ('submitted', 'reference')
       AND NOT c.restricted
       AND (p_doc_types IS NULL OR d.doc_type = ANY (p_doc_types))
       AND (p_section_labels IS NULL OR c.section_label = ANY (p_section_labels))
       AND (p_outcomes IS NULL OR d.outcome = ANY (p_outcomes))
       AND 1 - (c.embedding <=> query_embedding) >= match_threshold
     ORDER BY c.embedding <=> query_embedding
     LIMIT LEAST(GREATEST(match_count, 1), 50);
$$;

-- ── Views ──────────────────────────────────────────────────────────────────
CREATE OR REPLACE VIEW public.bd_cortech_training_corpus WITH (security_invoker = true) AS
SELECT d.id, d.doc_type, d.title, d.client, d.donor, d.country, d.sectors, d.tender_reference,
       d.project_code, d.outcome, d.restricted, d.extracted_text, d.updated_at, cv.role_title
  FROM cortech_documents d
  LEFT JOIN cv_library cv ON cv.document_id = d.id
 WHERE d.training_eligible;

CREATE OR REPLACE VIEW public.bd_cortech_certificates_expiring WITH (security_invoker = true) AS
SELECT d.id, d.title, c.certificate_kind, c.legal_entity, c.jurisdiction, c.expires_on
  FROM certificates c JOIN cortech_documents d ON d.id = c.document_id
 WHERE d.lifecycle = 'reference' AND c.expires_on IS NOT NULL AND c.expires_on <= CURRENT_DATE + 60;

CREATE OR REPLACE VIEW public.bd_cortech_library_counts WITH (security_invoker = true) AS
SELECT doc_type, lifecycle, outcome, restricted, count(*) AS documents,
       count(*) FILTER (WHERE training_eligible) AS trainable
  FROM cortech_documents GROUP BY 1, 2, 3, 4;

-- Everything the reconcile job must flag. Empty view = consistent catalogue.
CREATE OR REPLACE VIEW public.bd_integrity_issues WITH (security_invoker = true) AS
SELECT 'orphan_object'::text AS issue, NULL::uuid AS document_id, o.content_hash AS detail
  FROM document_objects o
 WHERE NOT EXISTS (SELECT 1 FROM cortech_documents d WHERE d.content_hash = o.content_hash)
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

-- ── Access: read via grants + RLS, write only via functions ────────────────
DO $$
DECLARE t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'document_objects', 'cortech_projects', 'cortech_documents', 'technical_proposals', 'financial_proposals',
        'eois', 'cv_library', 'certificates', 'contracts', 'project_deliverables', 'corporate_documents',
        'document_chunks', 'style_artifacts', 'training_dataset_versions', 'training_pairs', 'training_runs',
        'model_versions', 'learning_events']
    LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC', t);
        EXECUTE format('GRANT SELECT ON TABLE public.%I TO bd_reader', t);
    END LOOP;
END $$;
REVOKE SELECT ON public.financial_proposals, public.contracts FROM bd_reader;
GRANT SELECT ON public.financial_proposals, public.contracts TO bd_restricted_reader;
-- Run-bookkeeping tables have no restricted content; workers update them directly.
GRANT INSERT, UPDATE ON public.training_dataset_versions, public.training_runs, public.model_versions, public.learning_events TO bd_writer;
GRANT USAGE ON SEQUENCE public.learning_events_id_seq TO bd_writer;
GRANT UPDATE (dataset_version, retired_in_version) ON public.training_pairs TO bd_writer;

DO $$
DECLARE t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'document_objects', 'cortech_projects', 'technical_proposals', 'eois', 'cv_library', 'certificates',
        'project_deliverables', 'corporate_documents', 'style_artifacts', 'training_dataset_versions',
        'training_pairs', 'training_runs', 'model_versions', 'learning_events']
    LOOP
        EXECUTE format('DROP POLICY IF EXISTS bd_read ON public.%I', t);
        EXECUTE format('CREATE POLICY bd_read ON public.%I FOR SELECT TO bd_reader USING (true)', t);
        EXECUTE format('DROP POLICY IF EXISTS bd_write ON public.%I', t);
        EXECUTE format('CREATE POLICY bd_write ON public.%I FOR ALL TO bd_writer USING (true) WITH CHECK (true)', t);
    END LOOP;
END $$;
DROP POLICY IF EXISTS bd_read_unrestricted ON public.cortech_documents;
CREATE POLICY bd_read_unrestricted ON public.cortech_documents FOR SELECT TO bd_reader USING (NOT restricted);
DROP POLICY IF EXISTS bd_read_restricted ON public.cortech_documents;
CREATE POLICY bd_read_restricted ON public.cortech_documents FOR SELECT TO bd_restricted_reader USING (true);
DROP POLICY IF EXISTS bd_read_unrestricted ON public.document_chunks;
CREATE POLICY bd_read_unrestricted ON public.document_chunks FOR SELECT TO bd_reader USING (NOT restricted);
DROP POLICY IF EXISTS bd_read_restricted ON public.document_chunks;
CREATE POLICY bd_read_restricted ON public.document_chunks FOR SELECT TO bd_restricted_reader USING (true);
DROP POLICY IF EXISTS bd_read_restricted ON public.financial_proposals;
CREATE POLICY bd_read_restricted ON public.financial_proposals FOR SELECT TO bd_restricted_reader USING (true);
DROP POLICY IF EXISTS bd_read_restricted ON public.contracts;
CREATE POLICY bd_read_restricted ON public.contracts FOR SELECT TO bd_restricted_reader USING (true);

DO $$
DECLARE f TEXT;
BEGIN
    FOREACH f IN ARRAY ARRAY[
        'bd_register_object(text,text,text,text,bigint,text)', 'bd_register_document(jsonb)',
        'bd_supersede_document(uuid,jsonb)', 'bd_submit_draft(jsonb)', 'bd_mark_submitted(uuid,text,date,text)',
        'bd_set_outcome(text,text,text,text,numeric,numeric)', 'bd_set_extraction(uuid,text,text,text,text)',
        'bd_replace_chunks(uuid,jsonb)', 'bd_add_training_pairs(jsonb)', 'bd_sync_pairs_with_source(uuid,integer)',
        'bd_archive_document(uuid,text)', 'bd_publish_style_artifact(text,text,uuid[],text)',
        'bd_mark_object_verified(text)', 'bd_rollback_batch(uuid)']
    LOOP
        EXECUTE format('REVOKE ALL ON FUNCTION public.%s FROM PUBLIC', f);
    END LOOP;
END $$;
GRANT EXECUTE ON FUNCTION public.bd_submit_draft(jsonb) TO bd_model;
GRANT EXECUTE ON FUNCTION public.bd_register_object(text,text,text,text,bigint,text), public.bd_register_document(jsonb),
    public.bd_supersede_document(uuid,jsonb), public.bd_submit_draft(jsonb), public.bd_mark_submitted(uuid,text,date,text),
    public.bd_set_extraction(uuid,text,text,text,text), public.bd_replace_chunks(uuid,jsonb),
    public.bd_add_training_pairs(jsonb), public.bd_sync_pairs_with_source(uuid,integer),
    public.bd_publish_style_artifact(text,text,uuid[],text), public.bd_mark_object_verified(text) TO bd_writer;
GRANT EXECUTE ON FUNCTION public.bd_set_outcome(text,text,text,text,numeric,numeric),
    public.bd_archive_document(uuid,text), public.bd_rollback_batch(uuid) TO bd_admin;
GRANT EXECUTE ON FUNCTION public.match_document_chunks(vector,float,int,text[],text[],text[]) TO bd_reader;
GRANT SELECT ON public.bd_cortech_training_corpus, public.bd_cortech_certificates_expiring,
    public.bd_cortech_library_counts, public.bd_integrity_issues TO bd_reader;
