"""Hardening tests for the BD.Cortech schema on real PostgreSQL 17 + pgvector (never production).

Runs only when BD_TEST_DATABASE_URL points at a disposable database.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import uuid
from pathlib import Path

import pytest

URL = os.getenv("BD_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="BD_TEST_DATABASE_URL not set")
ROOT = Path(__file__).resolve().parents[1]
SQL_DIR = ROOT / "sql" / "bd_cortech"
TABLES = ("bd_download_grants bd_audit_log bd_app_users ingestion_queue ingestion_cursors learning_events model_versions training_runs training_pairs training_dataset_versions style_artifacts "
          "document_chunks corporate_documents project_deliverables contracts certificates cv_library eois "
          "financial_proposals technical_proposals cortech_documents cortech_projects document_objects proposal_embeddings").split()


@pytest.fixture()
def conn():
    import psycopg
    from psycopg.rows import dict_row

    c = psycopg.connect(URL, row_factory=dict_row, autocommit=True)
    for t in TABLES:
        c.execute(f"DROP TABLE IF EXISTS public.{t} CASCADE")
    for name in ("001_bd_cortech_library.sql", "004_ingestion_and_access.sql", "005_dashboard_upload_and_cv_access.sql"):
        c.execute((SQL_DIR / name).read_text())
        c.execute((SQL_DIR / name).read_text())  # idempotent
    c.execute((ROOT / "supabase_migration_match_proposals.sql").read_text())
    c.autocommit = False
    yield c
    try:
        c.rollback()
        c.execute("RESET ROLE")
    finally:
        c.close()


@pytest.fixture()
def store(tmp_path):
    from database.object_store import LocalFSStore
    return LocalFSStore(tmp_path / "objects")


def _hash(seed: str) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()


def _object(conn, seed: str) -> str:
    h = _hash(seed)
    conn.execute("SELECT bd_register_object(%s, 'fs', 'b', %s, 10, 'application/pdf')", (h, f"{h[:2]}/{h}/{seed}.pdf"))
    return h


def _register(conn, seed: str, **kw) -> str:
    doc = {"doc_type": "technical_proposal", "lifecycle": "submitted", "origin": "drive_import", "original_filename": f"{seed}.pdf",
           "project_code": "040", "outcome": "won", "extraction_status": "ready", "extracted_text": "Methodology text " * 60,
           "content_hash": _object(conn, seed)}
    doc.update(kw)
    return str(conn.execute("SELECT bd_register_document(%s::jsonb) AS id", (json.dumps(doc),)).fetchone()["id"])


def _denied(conn, sql, params=()):
    import psycopg
    conn.execute("SAVEPOINT s")
    try:
        conn.execute(sql, params)
    except psycopg.errors.InsufficientPrivilege:
        conn.execute("ROLLBACK TO SAVEPOINT s")
        return True
    conn.execute("RELEASE SAVEPOINT s")
    return False


def _as(conn, role):
    conn.execute("RESET ROLE")
    conn.execute(f"SET ROLE {role}")


# ── Roles, RLS and grants ──────────────────────────────────────────────────

def test_bd_model_cannot_read_restricted_rows_or_write_canonical_tables(conn):
    tp = _register(conn, "tp")
    fin = _register(conn, "fin", doc_type="financial_proposal", original_filename="Financial Proposal.xlsx")
    cv = _register(conn, "cv", doc_type="cv", lifecycle="reference", original_filename="Jane CV.pdf")
    contract = _register(conn, "ct", doc_type="contract", lifecycle="reference", original_filename="Contract.pdf")
    for doc, restricted in ((tp, False), (fin, True), (cv, True), (contract, True)):
        conn.execute("INSERT INTO document_chunks (document_id, chunk_index, content, content_hash, restricted) VALUES (%s, 0, 'text', %s, %s)",
                     (doc, _hash(doc), restricted))
    conn.commit()
    _as(conn, "bd_model")
    visible = {str(r["id"]) for r in conn.execute("SELECT id FROM cortech_documents")}
    assert tp in visible and not ({fin, cv, contract} & visible)
    assert conn.execute("SELECT count(*) AS n FROM document_chunks").fetchone()["n"] == 1
    assert _denied(conn, "SELECT * FROM cv_library"), "CVs are personal data"
    assert _denied(conn, "SELECT * FROM financial_proposals")
    assert _denied(conn, "SELECT * FROM contracts")
    assert _denied(conn, "SELECT * FROM document_objects"), "object keys of restricted files"
    for sql in ("INSERT INTO cortech_documents (doc_type, origin, original_filename) VALUES ('eoi', 'manual', 'x.pdf')",
                "UPDATE cortech_documents SET outcome = 'lost'",
                "DELETE FROM cortech_documents",
                "INSERT INTO document_chunks (document_id, chunk_index, content, content_hash) VALUES (gen_random_uuid(), 0, 'x', 'y')",
                "INSERT INTO training_pairs DEFAULT VALUES",
                "INSERT INTO document_objects (content_hash, store, bucket, object_key, size_bytes) VALUES ('" + "0" * 64 + "', 'fs', 'b', 'k', 1)"):
        assert _denied(conn, sql), sql
    assert _denied(conn, "SELECT bd_register_document('{}'::jsonb)")
    assert _denied(conn, "SELECT bd_approve_ingestion('x', gen_random_uuid(), '{}'::jsonb)")
    assert _denied(conn, "SELECT * FROM bd_authorize_download('x', gen_random_uuid(), 60)")
    conn.execute("RESET ROLE")


def test_bd_ingest_can_only_stage(conn):
    _register(conn, "tp2")
    conn.execute("INSERT INTO bd_app_users (email, app_role) VALUES ('editor@cortechcgl.com', 'editor')")
    conn.commit()
    _as(conn, "bd_ingester")
    payload = {"source": "gmail", "content_hash": _hash("email"), "store": "fs", "bucket": "b", "object_key": "e/mail.pdf",
               "size_bytes": 5, "original_filename": "EOI Cortech.pdf", "gmail_message_id": "m1", "gmail_attachment_part": "1",
               "proposed_doc_type": "eoi"}
    assert conn.execute("SELECT bd_stage_ingestion(%s::jsonb) AS r", (json.dumps(payload),)).fetchone()["r"]["status"] == "pending_review"
    conn.execute("INSERT INTO ingestion_cursors (mailbox) VALUES ('cortechconsultinggroup@gmail.com')")
    for sql in ("SELECT * FROM cortech_documents", "SELECT * FROM ingestion_queue", "SELECT * FROM document_objects",
                "SELECT * FROM bd_audit_log", "UPDATE ingestion_queue SET status = 'approved'",
                "SELECT bd_approve_ingestion('editor@cortechcgl.com', gen_random_uuid(), '{}'::jsonb)",
                "SELECT bd_stage_upload('editor@cortechcgl.com', '{}'::jsonb)",
                "SELECT * FROM bd_search_documents('editor@cortechcgl.com', '')",
                "INSERT INTO cortech_documents (doc_type, origin, original_filename) VALUES ('eoi', 'manual', 'x.pdf')"):
        assert _denied(conn, sql), sql
    conn.execute("RESET ROLE")


def test_bd_dashboard_reviews_but_cannot_write_canonical_tables_directly(conn):
    conn.execute("INSERT INTO bd_app_users (email, app_role, can_view_restricted) VALUES "
                 "('editor@cortechcgl.com', 'editor', false), ('fin@cortechcgl.com', 'admin', true)")
    h = _hash("upload")
    payload = {"content_hash": h, "store": "fs", "bucket": "b", "object_key": f"{h[:2]}/{h}/u.pdf", "size_bytes": 3,
               "original_filename": "Technical Proposal.pdf", "proposed_doc_type": "technical_proposal"}
    conn.commit()
    _as(conn, "bd_dashboard")
    staged = conn.execute("SELECT bd_stage_upload('editor@cortechcgl.com', %s::jsonb) AS r", (json.dumps(payload),)).fetchone()["r"]
    assert staged["status"] == "pending_review"
    doc = conn.execute("SELECT bd_approve_ingestion('editor@cortechcgl.com', %s, '{}'::jsonb) AS d", (staged["id"],)).fetchone()["d"]
    assert doc is not None
    assert len(conn.execute("SELECT * FROM bd_search_documents('editor@cortechcgl.com', '')").fetchall()) == 1
    for sql in ("INSERT INTO cortech_documents (doc_type, origin, original_filename) VALUES ('eoi', 'manual', 'x.pdf')",
                "UPDATE cortech_documents SET lifecycle = 'archived'",
                "INSERT INTO document_objects (content_hash, store, bucket, object_key, size_bytes) VALUES ('" + "1" * 64 + "', 'fs', 'b', 'k2', 1)",
                "INSERT INTO bd_audit_log (actor, action) VALUES ('x', 'search')",
                "DELETE FROM bd_audit_log",
                "SELECT bd_stage_ingestion('{}'::jsonb)"):
        assert _denied(conn, sql), sql
    conn.execute("RESET ROLE")
    actions = [r["action"] for r in conn.execute("SELECT action FROM bd_audit_log ORDER BY id")]
    assert "stage" in actions and "approve" in actions and "search" in actions


def test_audit_log_is_append_only_even_for_the_owner(conn):
    import psycopg
    conn.execute("INSERT INTO bd_audit_log (actor, action) VALUES ('a', 'search')")
    conn.commit()
    for sql in ("UPDATE bd_audit_log SET actor = 'b'", "DELETE FROM bd_audit_log"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(sql)
        conn.rollback()
    assert conn.execute("SELECT count(*) AS n FROM bd_audit_log").fetchone()["n"] == 1


def test_supabase_public_roles_get_nothing(conn):
    roles = {r["rolname"] for r in conn.execute("SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated')")}
    if not roles:
        pytest.skip("not a Supabase-style database (no anon/authenticated roles)")
    conn.commit()
    conn.autocommit = True
    conn.execute((SQL_DIR / "002_supabase_compat.sql").read_text())
    conn.autocommit = False
    for role in sorted(roles):
        for table in ("cortech_documents", "ingestion_queue", "bd_audit_log", "bd_app_users", "document_objects"):
            assert not conn.execute("SELECT has_table_privilege(%s, %s, 'SELECT') AS ok", (role, table)).fetchone()["ok"], (role, table)
        for fn in ("bd_stage_ingestion(jsonb)", "bd_stage_upload(text,jsonb)", "bd_search_documents(text,text,text[],integer,text,text)"):
            assert not conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE') AS ok", (role, fn)).fetchone()["ok"], (role, fn)


# ── pgvector match_proposals with HNSW ─────────────────────────────────────

def _vec(rng, dim=1536):
    v = [rng.gauss(0, 1) for _ in range(dim)]
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v]


def _lit(v):
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"


def test_match_proposals_uses_hnsw_and_returns_nearest(conn):
    rng = random.Random(7)
    vectors = [_vec(rng) for _ in range(300)]
    for i, v in enumerate(vectors):
        conn.execute("INSERT INTO proposal_embeddings (airtable_proposal_id, project_title, content_chunk, won, embedding) "
                     "VALUES (%s, %s, 'chunk', %s, %s::vector)", (f"p{i}", f"Proposal {i}", i % 2 == 0, _lit(v)))
    conn.execute("ANALYZE proposal_embeddings")
    idx = conn.execute("SELECT indexdef FROM pg_indexes WHERE indexname = 'proposal_embeddings_embedding_hnsw'").fetchone()
    assert idx and "USING hnsw" in idx["indexdef"] and "vector_cosine_ops" in idx["indexdef"]

    query = vectors[42]
    rows = conn.execute("SELECT airtable_proposal_id, similarity FROM match_proposals(%s::vector, 0.0, 5)", (_lit(query),)).fetchall()
    assert rows[0]["airtable_proposal_id"] == "p42" and rows[0]["similarity"] > 0.999
    sims = [r["similarity"] for r in rows]
    assert sims == sorted(sims, reverse=True)
    exact = conn.execute("SELECT airtable_proposal_id FROM proposal_embeddings ORDER BY embedding <=> %s::vector LIMIT 5", (_lit(query),)).fetchall()
    assert [r["airtable_proposal_id"] for r in rows] == [r["airtable_proposal_id"] for r in exact]

    high = conn.execute("SELECT count(*) AS n FROM match_proposals(%s::vector, 0.99, 50)", (_lit(query),)).fetchone()["n"]
    assert high == 1
    conn.execute("SET LOCAL enable_seqscan = off")
    plan = "\n".join(r["QUERY PLAN"] for r in conn.execute(
        "EXPLAIN SELECT id FROM proposal_embeddings ORDER BY embedding <=> %s::vector LIMIT 5", (_lit(query),)).fetchall())
    assert "proposal_embeddings_embedding_hnsw" in plan, plan


# ── Learning loop exclusions ───────────────────────────────────────────────

def _pair(doc_id: str, seed: str) -> dict:
    return {"pair_hash": _hash("pair" + seed), "task": "section_draft", "instruction": "Draft the methodology",
            "response": "Our methodology " * 30, "source_document_id": doc_id, "split": "train"}


def test_learning_loop_excludes_drafts_unapproved_items_and_cvs(conn, store, monkeypatch):
    import psycopg
    from scripts import bd_cortech_learning_loop as loop

    submitted = _register(conn, "submitted")
    draft = str(conn.execute("SELECT bd_submit_draft(%s::jsonb) AS id", (json.dumps(
        {"doc_type": "technical_proposal", "title": "Draft", "extracted_text": "Draft methodology " * 60, "project_code": "040"}),)).fetchone()["id"])
    cv = _register(conn, "cvx", doc_type="cv", lifecycle="reference", original_filename="John CV.pdf")
    lost = _register(conn, "lost", outcome="lost", project_code="041")

    # An email attachment waiting for review: staged, never canonical.
    staged_hash = _hash("staged")
    staged = conn.execute("SELECT bd_stage_ingestion(%s::jsonb) AS r", (json.dumps(
        {"source": "gmail", "content_hash": staged_hash, "store": "fs", "bucket": "b", "object_key": "s/t.pdf", "size_bytes": 4,
         "original_filename": "Technical Proposal staged.pdf", "gmail_message_id": "s1", "gmail_attachment_part": "1",
         "proposed_doc_type": "technical_proposal", "extracted_text": "Staged text " * 60}),)).fetchone()["r"]
    assert staged["status"] == "pending_review"

    corpus = {str(r["id"]) for r in conn.execute("SELECT id FROM bd_cortech_training_corpus")}
    assert submitted in corpus
    assert draft not in corpus and cv not in corpus and lost not in corpus
    assert conn.execute("SELECT count(*) AS n FROM cortech_documents WHERE content_hash = %s", (staged_hash,)).fetchone()["n"] == 0

    for doc, seed in ((draft, "draft"), (cv, "cv"), (lost, "lost")):
        conn.execute("SAVEPOINT p")
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("SELECT bd_add_training_pairs(%s::jsonb)", (json.dumps([_pair(doc, seed)]),))
        conn.execute("ROLLBACK TO SAVEPOINT p")
    assert conn.execute("SELECT bd_add_training_pairs(%s::jsonb) AS n", (json.dumps([_pair(submitted, "ok")]),)).fetchone()["n"] == 1

    monkeypatch.setenv(loop.CONFIRM_ENV, "yes")
    stats = loop.cmd_process_events(conn, 100)
    sources = {str(r["source_document_id"]) for r in conn.execute("SELECT source_document_id FROM training_pairs WHERE retired_in_version IS NULL")}
    assert sources == {submitted}, (sources, stats)
    exported = conn.execute(
        "SELECT p.source_document_id FROM training_pairs p JOIN cortech_documents d ON d.id = p.source_document_id "
        "WHERE p.retired_in_version IS NULL AND d.training_eligible").fetchall()
    assert {str(r["source_document_id"]) for r in exported} == {submitted}
