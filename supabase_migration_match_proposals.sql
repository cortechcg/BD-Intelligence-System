-- Server-side past-proposal similarity search used by database.supabase_client.search_past_proposals.
-- Without it the worker logs "match_proposals RPC unavailable — scoring client-side" and pulls every
-- embedding row over the network. Requires pgvector (proposal_embeddings.embedding is vector(1536)).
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
revoke all on function public.match_proposals(vector, float, int) from public, anon;
grant execute on function public.match_proposals(vector, float, int) to authenticated, service_role;
