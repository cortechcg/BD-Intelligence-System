-- Supabase-only grants for the BD.Cortech library. Skip this file on plain PostgreSQL.
-- Requires 001_bd_cortech_library.sql. Idempotent. Re-run after every apply of 001 (it revokes the
-- default EXECUTE grants Supabase gives anon/authenticated on new functions).
--
-- * The dashboard and workers keep using the service key for now; service_role
--   gets bd_admin, so it can read everything but still writes through the
--   bd_* functions (no table INSERT/UPDATE/DELETE grants).
-- * anon and authenticated (Supabase's public API roles) get nothing.
-- * PostgREST reloads its schema cache so .rpc('bd_register_document') works.

GRANT bd_admin TO service_role;
-- Until the dashboard has its own login, the service key acts as the dashboard role (004).
DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bd_dashboard') THEN GRANT bd_dashboard TO service_role; END IF; END $$;
DO $$
DECLARE t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'document_objects', 'cortech_projects', 'cortech_documents', 'technical_proposals', 'financial_proposals',
        'eois', 'cv_library', 'certificates', 'contracts', 'project_deliverables', 'corporate_documents',
        'document_chunks', 'style_artifacts', 'training_dataset_versions', 'training_pairs', 'training_runs',
        'model_versions', 'learning_events', 'bd_cortech_training_corpus', 'bd_cortech_certificates_expiring',
        'bd_cortech_library_counts', 'bd_integrity_issues', 'bd_app_users', 'bd_audit_log', 'bd_download_grants',
        'ingestion_queue', 'ingestion_cursors']
    LOOP
        CONTINUE WHEN to_regclass('public.' || t) IS NULL;  -- 004 not applied yet
        EXECUTE format('REVOKE ALL ON TABLE public.%I FROM anon, authenticated', t);
        -- Supabase grants table rights to service_role by default; take the write rights back.
        EXECUTE format('REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE public.%I FROM service_role', t);
    END LOOP;
END $$;
-- Supabase grants EXECUTE on new functions to anon/authenticated by default; take it back.
DO $$
DECLARE f RECORD;
BEGIN
    FOR f IN SELECT p.oid::regprocedure AS sig FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
              WHERE n.nspname = 'public' AND (p.proname LIKE 'bd\_%' OR p.proname = 'match_document_chunks')
    LOOP
        EXECUTE format('REVOKE ALL ON FUNCTION %s FROM anon, authenticated', f.sig);
    END LOOP;
END $$;
NOTIFY pgrst, 'reload schema';
