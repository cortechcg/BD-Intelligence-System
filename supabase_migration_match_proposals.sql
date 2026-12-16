-- Server-side past-proposal similarity search used by database.supabase_client.search_past_proposals.
-- Without it the worker logs "match_proposals RPC unavailable — scoring client-side" and pulls every
-- embedding row over the network. Requires pgvector (proposal_embeddings.embedding is vector(1536)).
--
-- Finished, idempotent setup (safe to run any number of times):
--   1. enables pgvector,
--   2. creates proposal_embeddings only if it does not exist yet (the live table was
--      created by hand before migrations were tracked; an existing table is left as is),
--   3. adds the cosine HNSW index the RPC needs to stay fast,
--   4. (re)creates match_proposals with the exact signature supabase_client calls,
--   5. locks the table and the function to the service role.
--   python scripts/apply_sql_migration.py supabase_migration_match_proposals.sql
-- Verify afterwards:
--   select count(*) from public.proposal_embeddings where embedding is not null;
--   select * from public.match_proposals((select embedding from public.proposal_embeddings
--          where embedding is not null limit 1), 0.0, 3);
create extension if not exists vector;

create table if not exists public.proposal_embeddings (
  id uuid primary key default gen_random_uuid(),
  airtable_proposal_id text,
  project_title text,
  content_chunk text,
  metadata jsonb not null default '{}'::jsonb,
  won boolean not null default false,
  embedding vector(1536),
  created_at timestamptz not null default now()
);

create index if not exists proposal_embeddings_lookup_idx
  on public.proposal_embeddings (airtable_proposal_id);
create index if not exists proposal_embeddings_embedding_hnsw
  on public.proposal_embeddings using hnsw (embedding vector_cosine_ops);

create or replace function public.match_proposals(
  query_embedding vector(1536),
  match_threshold float default 0.30,
  match_count int default 8
)
returns table (id uuid, airtable_proposal_id text, project_title text, content_chunk text,
               metadata jsonb, won boolean, similarity float)
language sql stable
set search_path = public, extensions
as $$
  select p.id, p.airtable_proposal_id::text, p.project_title::text, p.content_chunk::text,
         p.metadata::jsonb, p.won, (1 - (p.embedding <=> query_embedding))::float as similarity
  from public.proposal_embeddings p
  where p.embedding is not null
    and 1 - (p.embedding <=> query_embedding) >= match_threshold
  order by p.embedding <=> query_embedding
  limit match_count;
$$;

alter table public.proposal_embeddings enable row level security;
revoke all on table public.proposal_embeddings from public, anon, authenticated;
grant select, insert, update, delete on table public.proposal_embeddings to service_role;

revoke all on function public.match_proposals(vector, float, int) from public, anon;
grant execute on function public.match_proposals(vector, float, int) to authenticated, service_role;

notify pgrst, 'reload schema';
