"""database/library_store.py pg backend against real PostgreSQL 17 (+ PostgREST for supabase-py parity).

BD_LIBRARY_PG_TEST_URL       plain Postgres with the legacy library tables (e.g. bdlegacy)
BD_LIBRARY_PG_SUPA_TEST_URL  the same schema on a database with the Supabase roles (e.g. bdsupaleg)
BD_LIBRARY_POSTGREST_URL / BD_LIBRARY_POSTGREST_SUPA_URL  PostgREST in front of those databases
BD_LIBRARY_POSTGREST_JWT_SECRET                           the PostgREST jwt-secret (local test value)
Skipped when the URLs are not set. Never points at production.
"""
from __future__ import annotations

import os

import pytest

PG_URL = os.getenv("BD_LIBRARY_PG_TEST_URL")
SUPA_URL = os.getenv("BD_LIBRARY_PG_SUPA_TEST_URL")
REST_URL = os.getenv("BD_LIBRARY_POSTGREST_URL")
REST_SUPA_URL = os.getenv("BD_LIBRARY_POSTGREST_SUPA_URL")
JWT_SECRET = os.getenv("BD_LIBRARY_POSTGREST_JWT_SECRET")

pytestmark = pytest.mark.skipif(not PG_URL, reason="BD_LIBRARY_PG_TEST_URL not set")

TABLES = ("library_events", "library_documents", "cv_embeddings", "proposal_embeddings", "consultants", "data_library_documents")
DROP = {"id", "created_at", "updated_at", "at", "imported_at"}


def _reset(url):
    import psycopg
    with psycopg.connect(url, autocommit=True) as c:
        for t in TABLES:
            c.execute(f"DELETE FROM {t}")


def _strip(v):
    if hasattr(v, "data") and not isinstance(v, (dict, list, tuple)):
        v = v.data  # a nested .execute() result
    if isinstance(v, dict):
        return {k: _strip(x) for k, x in v.items() if k not in DROP}
    if isinstance(v, (list, tuple)):
        return [_strip(x) for x in v]
    return v


def _outcome(fn):
    try:
        return ("ok", _strip(fn()))
    except Exception as e:  # noqa: BLE001
        code = getattr(e, "code", None) or getattr(getattr(e, "diag", None), "sqlstate", None)
        return ("err", code)


def _pg(monkeypatch, url):
    from database import library_store
    monkeypatch.setenv("BD_LIBRARY_BACKEND", "pg")
    monkeypatch.setenv("BD_LIBRARY_DATABASE_URL", url)
    return library_store


def _sb(rest_url):
    import time
    import jwt
    from supabase import ClientOptions, create_client
    from yarl import URL
    token = jwt.encode({"role": "service_role", "exp": int(time.time()) + 3600}, JWT_SECRET, algorithm="HS256")
    client = create_client(rest_url, token, options=ClientOptions(schema="public"))
    client.postgrest.base_url = URL(rest_url)
    return client


VEC = [0.001 * i for i in range(1536)]
INS = {"kind": "proposal", "title": "TP", "original_filename": "tp.pdf", "storage_path": "p/1-tp.pdf", "mime_type": "application/pdf",
       "size_bytes": 10, "content_hash": "a" * 64, "uploaded_by_email": "e@x", "sectors": ["health", "wash"], "submission_date": "2026-01-02"}
PE = {"airtable_proposal_id": "library:1", "project_title": "P", "content_chunk": "c", "metadata": {"k": 1}, "won": True, "embedding": VEC}
CONS = {"name_key": "jane doe", "full_name": "Jane Doe", "languages": ["English", "Somali"], "legacy_ids": ["rec1", "rec2"], "years_experience": 7.5}
DL = {"drive_file_id": "f1", "title": "T", "filename": "t.pdf", "manifest_metadata": {"a": 1}, "restricted": True}

# Each case: (name, fn(api, table, rpc)) where api.table/api.rpc behave like the supabase client.
CASES = [
    ("insert library with text[]", lambda t, r: t("library_documents").insert(INS).execute().data),
    ("select *", lambda t, r: t("library_documents").select("*").execute().data),
    ("is null", lambda t, r: t("library_documents").select("id").is_("archived_at", "null").execute().data),
    ("not is null", lambda t, r: t("library_documents").select("id").not_.is_("archived_at", "null").execute().data),
    ("count exact", lambda t, r: t("library_documents").select("id", count="exact").limit(1).execute().count),
    ("duplicate error code", lambda t, r: (t("library_documents").insert(INS).execute(),
                                          t("library_documents").insert(dict(INS, storage_path="p/2.pdf")).execute().data)),
    ("update returning", lambda t, r: (t("library_documents").insert(INS).execute(),
                                       t("library_documents").update({"status": "ready"}).eq("content_hash", "a" * 64).execute().data)),
    ("update no match", lambda t, r: t("library_documents").update({"status": "ready"}).eq("content_hash", "b" * 64).execute().data),
    ("in_ filter", lambda t, r: t("library_documents").select("id").in_("kind", ["proposal", "cv"]).execute().data),
    ("order desc", lambda t, r: t("library_documents").select("title").order("created_at", desc=True).limit(5).execute().data),
    ("proposal embedding vector", lambda t, r: t("proposal_embeddings").insert(PE).execute().data),
    ("select embedding text form", lambda t, r: (t("proposal_embeddings").insert(PE).execute(),
                                                 t("proposal_embeddings").select("embedding").execute().data)),
    ("range", lambda t, r: (t("proposal_embeddings").insert(PE).execute(), t("proposal_embeddings").select("project_title").range(0, 0).execute().data)),
    ("match_proposals rpc", lambda t, r: (t("proposal_embeddings").insert(PE).execute(),
                                          [(x["project_title"], round(x["similarity"], 5), x["won"]) for x in
                                           r("match_proposals", {"query_embedding": VEC, "match_threshold": 0.3, "match_count": 3}).execute().data])),
    ("delete", lambda t, r: (t("proposal_embeddings").insert(PE).execute(),
                             t("proposal_embeddings").delete().eq("airtable_proposal_id", "library:1").execute(),
                             t("proposal_embeddings").select("id").execute().data)),
    ("cv upsert default pk", lambda t, r: t("cv_embeddings").upsert({"airtable_consultant_id": "c2", "consultant_name": "A"}).execute().data),
    ("cv upsert missing unique", lambda t, r: t("cv_embeddings").upsert({"airtable_consultant_id": "c1"}, on_conflict="airtable_consultant_id").execute().data),
    ("consultant jsonb + array", lambda t, r: t("consultants").insert(CONS).execute().data),
    ("contains array", lambda t, r: (t("consultants").insert(CONS).execute(),
                                     t("consultants").select("full_name").contains("legacy_ids", ["rec2"]).execute().data)),
    ("data library upsert", lambda t, r: t("data_library_documents").upsert(DL, on_conflict="drive_file_id").execute().data),
    ("data library upsert again", lambda t, r: (t("data_library_documents").upsert(DL, on_conflict="drive_file_id").execute(),
                                                t("data_library_documents").upsert(dict(DL, title="T2"), on_conflict="drive_file_id").execute(),
                                                t("data_library_documents").select("title,manifest_metadata,restricted").execute().data)),
    ("data_library_search rpc", lambda t, r: (t("data_library_documents").upsert(DL, on_conflict="drive_file_id").execute(),
                                              r("data_library_search", {"p_query": "T"}).execute().data)),
    ("filter options rpc", lambda t, r: r("data_library_filter_options", {"p_include_restricted": True}).execute().data),
    ("library event insert", lambda t, r: t("library_events").insert({"actor_email": "a@b", "action": "uploaded", "detail": {"x": 1}}).execute().data),
    ("bad uuid error code", lambda t, r: t("library_documents").select("*").eq("id", "not-a-uuid").execute().data),
]


@pytest.mark.parametrize("pg_url,rest_url", [(PG_URL, REST_URL), (SUPA_URL, REST_SUPA_URL)], ids=["plain-pg17", "supabase-roles"])
@pytest.mark.parametrize("name,case", CASES, ids=[c[0] for c in CASES])
def test_pg_backend_matches_supabase_py(monkeypatch, pg_url, rest_url, name, case):
    if not pg_url:
        pytest.skip("database URL not set")
    ls = _pg(monkeypatch, pg_url)
    _reset(pg_url)
    pg_result = _outcome(lambda: case(lambda n: ls.table(None, n), lambda n, p: ls.rpc(None, n, p)))
    if not rest_url or not JWT_SECRET:
        assert pg_result[0] in ("ok", "err")
        pytest.skip("PostgREST URL not set; pg backend ran but supabase-py comparison skipped")
    monkeypatch.setenv("BD_LIBRARY_BACKEND", "supabase")
    sb = _sb(rest_url)
    _reset(pg_url)
    sb_result = _outcome(lambda: case(lambda n: sb.table(n), lambda n, p: sb.rpc(n, p)))
    assert pg_result == sb_result, name


def test_default_backend_is_supabase(monkeypatch):
    from database import library_store
    monkeypatch.delenv("BD_LIBRARY_BACKEND", raising=False)
    assert not library_store.use_pg()


def test_unknown_table_is_refused(monkeypatch):
    ls = _pg(monkeypatch, PG_URL)
    with pytest.raises(ValueError):
        ls.table(None, "pg_authid; drop table x")
