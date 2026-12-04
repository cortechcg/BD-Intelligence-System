-- Drive-backed historical document catalogue.
-- Additive: source bytes remain in Google Drive; only file metadata and bounded
-- extracted text are stored here. Apply with the existing Supabase SQL process.

CREATE TABLE IF NOT EXISTS public.data_library_documents (
    drive_file_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    filename TEXT NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    file_extension TEXT NOT NULL DEFAULT '',
    size_bytes BIGINT NOT NULL DEFAULT 0 CHECK (size_bytes >= 0),
    drive_path TEXT NOT NULL DEFAULT '',
    client TEXT,
    project TEXT,
    document_type TEXT NOT NULL DEFAULT 'other'
        CHECK (document_type IN ('technical_proposal', 'financial_proposal', 'contract', 'certificate_of_completion', 'other')),
    date_written DATE,
    outcome_status TEXT NOT NULL DEFAULT 'unknown'
        CHECK (outcome_status IN ('won', 'lost', 'submitted', 'awarded', 'completed', 'unknown')),
    third_party BOOLEAN NOT NULL DEFAULT FALSE,
    restricted BOOLEAN NOT NULL DEFAULT FALSE,
    extracted_text TEXT,
    extraction_status TEXT NOT NULL DEFAULT 'ready'
        CHECK (extraction_status IN ('ready', 'restricted', 'failed')),
    extraction_error TEXT,
    manifest_metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    drive_created_at TIMESTAMPTZ,
    drive_modified_at TIMESTAMPTZ,
    imported_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    search_vector TSVECTOR GENERATED ALWAYS AS (
        setweight(to_tsvector('simple'::regconfig, coalesce(title, '')), 'A') ||
        setweight(to_tsvector('simple'::regconfig, coalesce(filename, '')), 'A') ||
        setweight(to_tsvector('simple'::regconfig, coalesce(client, '')), 'B') ||
        setweight(to_tsvector('simple'::regconfig, coalesce(project, '')), 'B') ||
        setweight(to_tsvector('simple'::regconfig, coalesce(extracted_text, '')), 'C')
    ) STORED
);

CREATE INDEX IF NOT EXISTS data_library_search_vector_idx
    ON public.data_library_documents USING GIN (search_vector);
CREATE INDEX IF NOT EXISTS data_library_filter_idx
    ON public.data_library_documents (date_written, client, document_type, outcome_status, third_party);
CREATE INDEX IF NOT EXISTS data_library_restricted_idx
    ON public.data_library_documents (restricted, drive_path);

ALTER TABLE public.data_library_documents ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.data_library_documents FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.data_library_documents TO service_role;

CREATE OR REPLACE FUNCTION public.data_library_search(
    p_query TEXT DEFAULT '',
    p_year INTEGER DEFAULT NULL,
    p_client TEXT DEFAULT NULL,
    p_document_type TEXT DEFAULT NULL,
    p_outcome TEXT DEFAULT NULL,
    p_third_party BOOLEAN DEFAULT NULL,
    p_include_restricted BOOLEAN DEFAULT FALSE,
    p_page INTEGER DEFAULT 1,
    p_page_size INTEGER DEFAULT 20
)
RETURNS TABLE (
    drive_file_id TEXT,
    title TEXT,
    filename TEXT,
    mime_type TEXT,
    file_extension TEXT,
    drive_path TEXT,
    client TEXT,
    project TEXT,
    document_type TEXT,
    date_written DATE,
    outcome_status TEXT,
    third_party BOOLEAN,
    restricted BOOLEAN,
    snippet TEXT,
    total_count BIGINT
)
LANGUAGE SQL
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
    WITH query_value AS (
        SELECT CASE
            WHEN NULLIF(BTRIM(p_query), '') IS NULL THEN NULL::tsquery
            ELSE websearch_to_tsquery('simple'::regconfig, p_query)
        END AS query
    ), matching AS (
        SELECT d.*, q.query
        FROM public.data_library_documents AS d
        CROSS JOIN query_value AS q
        WHERE (p_include_restricted OR d.restricted IS FALSE)
          AND (p_year IS NULL OR EXTRACT(YEAR FROM d.date_written)::INTEGER = p_year)
          AND (NULLIF(BTRIM(p_client), '') IS NULL OR lower(d.client) = lower(p_client))
          AND (NULLIF(BTRIM(p_document_type), '') IS NULL OR d.document_type = p_document_type)
          AND (NULLIF(BTRIM(p_outcome), '') IS NULL OR d.outcome_status = p_outcome)
          AND (p_third_party IS NULL OR d.third_party = p_third_party)
          AND (q.query IS NULL OR d.search_vector @@ q.query)
    )
    SELECT
        m.drive_file_id,
        m.title,
        m.filename,
        m.mime_type,
        m.file_extension,
        m.drive_path,
        m.client,
        m.project,
        m.document_type,
        m.date_written,
        m.outcome_status,
        m.third_party,
        m.restricted,
        CASE
            WHEN m.query IS NULL THEN left(coalesce(m.extracted_text, ''), 240)
            ELSE ts_headline(
                'simple'::regconfig,
                concat_ws(' ', m.title, m.filename, m.client, m.project, m.extracted_text),
                m.query,
                'MaxWords=32, MinWords=12, ShortWord=2, MaxFragments=2, StartSel=⟦, StopSel=⟧'
            )
        END AS snippet,
        count(*) OVER () AS total_count
    FROM matching AS m
    ORDER BY
        CASE WHEN m.query IS NULL THEN 0 ELSE ts_rank_cd(m.search_vector, m.query) END DESC,
        m.date_written DESC NULLS LAST,
        m.title ASC
    LIMIT greatest(1, least(coalesce(p_page_size, 20), 100))
    OFFSET greatest(coalesce(p_page, 1) - 1, 0) * greatest(1, least(coalesce(p_page_size, 20), 100));
$$;

CREATE OR REPLACE FUNCTION public.data_library_filter_options(p_include_restricted BOOLEAN DEFAULT FALSE)
RETURNS TABLE (years INTEGER[], clients TEXT[], document_types TEXT[], outcomes TEXT[])
LANGUAGE SQL
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
    SELECT
        ARRAY(SELECT DISTINCT EXTRACT(YEAR FROM d.date_written)::INTEGER
              FROM public.data_library_documents d
              WHERE (p_include_restricted OR d.restricted IS FALSE) AND d.date_written IS NOT NULL
              ORDER BY 1 DESC),
        ARRAY(SELECT DISTINCT d.client
              FROM public.data_library_documents d
              WHERE (p_include_restricted OR d.restricted IS FALSE) AND NULLIF(BTRIM(d.client), '') IS NOT NULL
              ORDER BY 1),
        ARRAY(SELECT DISTINCT d.document_type
              FROM public.data_library_documents d
              WHERE p_include_restricted OR d.restricted IS FALSE
              ORDER BY 1),
        ARRAY(SELECT DISTINCT d.outcome_status
              FROM public.data_library_documents d
              WHERE p_include_restricted OR d.restricted IS FALSE
              ORDER BY 1)
    ;
$$;

REVOKE ALL ON FUNCTION public.data_library_search(TEXT, INTEGER, TEXT, TEXT, TEXT, BOOLEAN, BOOLEAN, INTEGER, INTEGER)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.data_library_search(TEXT, INTEGER, TEXT, TEXT, TEXT, BOOLEAN, BOOLEAN, INTEGER, INTEGER)
    TO service_role;
REVOKE ALL ON FUNCTION public.data_library_filter_options(BOOLEAN) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.data_library_filter_options(BOOLEAN) TO service_role;
