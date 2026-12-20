-- Link the two legacy catalogues to the canonical library so neither stays a
-- second source of truth. Requires 001. Additive and idempotent.
--
-- data_library_documents becomes the Drive IMPORT INDEX: one row per Drive file
-- with the id of the canonical document it was imported as. After cutover its
-- extracted_text is cleared by the cutover runbook (not by this file), and no
-- code reads documents from it.
-- library_documents (bucket uploads) gets the same link; the dashboard upload
-- writes through bd_register_document after cutover.

DO $$
BEGIN
    IF to_regclass('public.data_library_documents') IS NOT NULL THEN
        ALTER TABLE public.data_library_documents
            ADD COLUMN IF NOT EXISTS canonical_document_id UUID REFERENCES public.cortech_documents(id) ON DELETE SET NULL,
            ADD COLUMN IF NOT EXISTS import_status TEXT NOT NULL DEFAULT 'pending',
            ADD COLUMN IF NOT EXISTS imported_at_canonical TIMESTAMPTZ;
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'data_library_documents_import_status_ck') THEN
            ALTER TABLE public.data_library_documents ADD CONSTRAINT data_library_documents_import_status_ck
                CHECK (import_status IN ('pending', 'imported', 'duplicate', 'skipped', 'failed'));
        END IF;
        COMMENT ON TABLE public.data_library_documents IS
            'Drive import index only. The canonical catalogue is cortech_documents; do not read documents from here.';
    END IF;
    IF to_regclass('public.library_documents') IS NOT NULL THEN
        ALTER TABLE public.library_documents
            ADD COLUMN IF NOT EXISTS canonical_document_id UUID REFERENCES public.cortech_documents(id) ON DELETE SET NULL;
        COMMENT ON TABLE public.library_documents IS
            'Legacy upload log. Canonical rows live in cortech_documents (linked by canonical_document_id).';
    END IF;
END $$;
