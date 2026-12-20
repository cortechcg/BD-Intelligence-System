"""Engine-agnostic access to the BD.Cortech canonical library.

Talks plain PostgreSQL through psycopg and a connection URL, so the same code
runs against Supabase's Postgres (direct or pooler connection string) or a
self-hosted PostgreSQL 16/17 with pgvector. Switching engines is a change of
BD_DATABASE_URL, nothing else.

Every write goes through a bd_* SQL function (see sql/bd_cortech/001_*.sql);
this module never issues INSERT/UPDATE/DELETE on the catalogue tables.

URLs, by role (create the login users with docs/BD_CORTECH_DATABASE.md):
  BD_DATABASE_URL         workers, dashboard, migration (bd_writer / bd_admin)
  BD_MODEL_DATABASE_URL   the laptop's local BD.Cortech service (bd_model: read + drafts)
"""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from typing import Any, Iterable, Iterator

DEFAULT_URL_ENV = "BD_DATABASE_URL"
MODEL_URL_ENV = "BD_MODEL_DATABASE_URL"


class NotConfigured(RuntimeError):
    pass


def database_url(env: str = DEFAULT_URL_ENV) -> str:
    url = (os.getenv(env) or "").strip()
    if not url and env == DEFAULT_URL_ENV:
        url = (os.getenv("DATABASE_URL") or "").strip()
    if not url:
        raise NotConfigured(f"{env} is not set")
    return url


def configured(env: str = DEFAULT_URL_ENV) -> bool:
    try:
        database_url(env)
        return True
    except NotConfigured:
        return False


@contextmanager
def connect(url: str | None = None, *, env: str = DEFAULT_URL_ENV, autocommit: bool = False) -> Iterator[Any]:
    import psycopg
    from psycopg.rows import dict_row

    conn = psycopg.connect(url or database_url(env), row_factory=dict_row, autocommit=autocommit,
                           application_name="bd-cortech", connect_timeout=15)
    try:
        yield conn
        if not autocommit:
            conn.commit()
    except Exception:
        if not autocommit:
            conn.rollback()
        raise
    finally:
        conn.close()


def vector_literal(values: Iterable[float]) -> str:
    return "[" + ",".join(f"{float(v):.7g}" for v in values) + "]"


def _scalar(conn, sql: str, params: tuple) -> Any:
    row = conn.execute(sql, params).fetchone()
    return next(iter(row.values())) if row else None


# ── Writes (functions only) ───────────────────────────────────────────────

def register_object(conn, content_hash: str, store: str, bucket: str, object_key: str,
                    size_bytes: int, mime_type: str = "application/octet-stream") -> str:
    return _scalar(conn, "SELECT bd_register_object(%s, %s, %s, %s, %s, %s)",
                   (content_hash, store, bucket, object_key, size_bytes, mime_type))


def register_document(conn, document: dict) -> str:
    return str(_scalar(conn, "SELECT bd_register_document(%s::jsonb)", (json.dumps(document, default=str),)))


def supersede_document(conn, old_id: str, document: dict) -> str:
    return str(_scalar(conn, "SELECT bd_supersede_document(%s, %s::jsonb)", (old_id, json.dumps(document, default=str))))


def submit_draft(conn, draft: dict) -> str:
    return str(_scalar(conn, "SELECT bd_submit_draft(%s::jsonb)", (json.dumps(draft, default=str),)))


def mark_submitted(conn, document_id: str, final_content_hash: str, submission_date, final_text: str | None = None) -> None:
    conn.execute("SELECT bd_mark_submitted(%s, %s, %s, %s)", (document_id, final_content_hash, submission_date, final_text))


def set_outcome(conn, project_code: str, outcome: str, source: str, confirmed_by: str | None = None,
                score: float | None = None, score_max: float | None = None) -> int:
    return int(_scalar(conn, "SELECT bd_set_outcome(%s, %s, %s, %s, %s, %s)",
                       (project_code, outcome, source, confirmed_by, score, score_max)) or 0)


def set_extraction(conn, document_id: str, status: str, method: str | None, text: str | None, error: str | None = None) -> None:
    conn.execute("SELECT bd_set_extraction(%s, %s, %s, %s, %s)", (document_id, status, method, text, error))


def replace_chunks(conn, document_id: str, chunks: list[dict]) -> int:
    payload = [{**c, "embedding": vector_literal(c["embedding"]) if c.get("embedding") is not None else None}
               for c in chunks]
    return int(_scalar(conn, "SELECT bd_replace_chunks(%s, %s::jsonb)", (document_id, json.dumps(payload))) or 0)


def add_training_pairs(conn, rows: list[dict]) -> int:
    if not rows:
        return 0
    return int(_scalar(conn, "SELECT bd_add_training_pairs(%s::jsonb)", (json.dumps(rows, default=str),)) or 0)


def sync_pairs_with_source(conn, document_id: str, retire_version: int | None = None) -> int:
    return int(_scalar(conn, "SELECT bd_sync_pairs_with_source(%s, %s)", (document_id, retire_version)) or 0)


def publish_style_artifact(conn, kind: str, content: str, source_ids: list[str], generated_by: str) -> int:
    return int(_scalar(conn, "SELECT bd_publish_style_artifact(%s, %s, %s::uuid[], %s)",
                       (kind, content, source_ids, generated_by)))


def mark_object_verified(conn, content_hash: str) -> None:
    conn.execute("SELECT bd_mark_object_verified(%s)", (content_hash,))


# ── Reads ─────────────────────────────────────────────────────────────────

def match_chunks(conn, embedding: list[float], *, threshold: float = 0.3, count: int = 8,
                 doc_types: list[str] | None = None, sections: list[str] | None = None,
                 outcomes: list[str] | None = None) -> list[dict]:
    return conn.execute(
        "SELECT * FROM match_document_chunks(%s::vector, %s, %s, %s, %s, %s)",
        (vector_literal(embedding), threshold, count, doc_types, sections, outcomes),
    ).fetchall()


def corpus_documents(conn, doc_types: Iterable[str] = ("technical_proposal", "eoi"),
                     lifecycles: Iterable[str] = ("submitted",), limit: int | None = None) -> list[dict]:
    """Canonical documents with their object location, newest first."""
    sql = """
        SELECT d.id, d.doc_type, d.title, d.original_filename, d.document_date, d.submission_date,
               d.client, d.outcome, d.project_code, d.extracted_text, d.content_hash,
               o.store, o.bucket, o.object_key, o.size_bytes, o.mime_type
          FROM cortech_documents d
          LEFT JOIN document_objects o ON o.content_hash = d.content_hash
         WHERE d.doc_type = ANY(%s) AND d.lifecycle = ANY(%s) AND NOT d.restricted
         ORDER BY coalesce(d.submission_date, d.document_date) DESC NULLS LAST, d.created_at DESC
    """
    params: list[Any] = [list(doc_types), list(lifecycles)]
    if limit:
        sql += " LIMIT %s"
        params.append(limit)
    return conn.execute(sql, params).fetchall()


def training_corpus(conn) -> list[dict]:
    return conn.execute("SELECT * FROM bd_cortech_training_corpus").fetchall()


def active_style_artifact(conn, kind: str) -> str:
    row = conn.execute("SELECT content FROM style_artifacts WHERE kind = %s AND active", (kind,)).fetchone()
    return (row or {}).get("content") or ""


def integrity_issues(conn) -> list[dict]:
    return conn.execute("SELECT issue, document_id, detail FROM bd_integrity_issues ORDER BY issue").fetchall()


def library_counts(conn) -> list[dict]:
    return conn.execute("SELECT * FROM bd_cortech_library_counts ORDER BY doc_type, lifecycle").fetchall()


def objects(conn) -> list[dict]:
    return conn.execute("SELECT content_hash, store, bucket, object_key, size_bytes, verified_at FROM document_objects").fetchall()


# ── Email ingestion and access control (004) ───────────────────────────────

def stage_ingestion(conn, payload: dict) -> dict:
    """bd_ingester: stage an email/dashboard attachment as pending_review (never canonical)."""
    return _scalar(conn, "SELECT bd_stage_ingestion(%s::jsonb)", (json.dumps(payload, default=str),))


def approve_ingestion(conn, actor: str, ingestion_id: str, overrides: dict | None = None) -> str:
    doc_id = _scalar(conn, "SELECT bd_approve_ingestion(%s, %s, %s::jsonb)",
                     (actor, ingestion_id, json.dumps(overrides or {})))
    if doc_id is None:
        raise PermissionError(f"{actor} may not approve {ingestion_id} (denial audited)")
    return str(doc_id)


def reject_ingestion(conn, actor: str, ingestion_id: str, note: str) -> None:
    if not _scalar(conn, "SELECT bd_reject_ingestion(%s, %s, %s)", (actor, ingestion_id, note)):
        raise PermissionError(f"{actor} may not reject {ingestion_id} (denial audited)")


def search_documents(conn, actor: str, query: str, doc_types: list[str] | None = None, limit: int = 25,
                     client_ip: str | None = None, user_agent: str | None = None) -> list[dict]:
    """Audited search; restricted rows only for admins with can_view_restricted. Unknown actors get []."""
    return list(conn.execute("SELECT * FROM bd_search_documents(%s, %s, %s, %s, %s, %s)",
                             (actor, query, doc_types, limit, client_ip, user_agent)))


def authorize_download(conn, actor: str, document_id: str, ttl_seconds: int = 300,
                       client_ip: str | None = None, user_agent: str | None = None) -> dict:
    """Audited grant (30–300 s). Pair with ObjectStore.signed_url(key, ttl) for the short-lived link."""
    row = conn.execute("SELECT * FROM bd_authorize_download(%s, %s, %s, %s, %s)",
                       (actor, document_id, ttl_seconds, client_ip, user_agent)).fetchone()
    if not row:
        raise PermissionError(f"{actor} may not download {document_id} (denial audited)")
    return dict(row)
