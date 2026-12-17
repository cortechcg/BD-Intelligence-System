"""BD.Cortech library against a real PostgreSQL + pgvector (never production).

Runs only when BD_TEST_DATABASE_URL points at a disposable database that the
test may wipe (it drops and recreates the bd tables). Skipped otherwise.
    BD_TEST_DATABASE_URL=postgresql://postgres@/bdtest?host=/tmp&port=55432 pytest tests/test_bd_cortech_pg.py
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

URL = os.getenv("BD_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="BD_TEST_DATABASE_URL not set")
ROOT = Path(__file__).resolve().parents[1]
SQL = ROOT / "sql" / "bd_cortech" / "001_bd_cortech_library.sql"
SQL4 = ROOT / "sql" / "bd_cortech" / "004_ingestion_and_access.sql"
SQL5 = ROOT / "sql" / "bd_cortech" / "005_dashboard_upload_and_cv_access.sql"
TABLES = ("bd_download_grants bd_audit_log bd_app_users ingestion_queue ingestion_cursors learning_events model_versions training_runs training_pairs training_dataset_versions style_artifacts "
          "document_chunks corporate_documents project_deliverables contracts certificates cv_library eois "
          "financial_proposals technical_proposals cortech_documents cortech_projects document_objects").split()


@pytest.fixture()
def conn():
    import psycopg
    from psycopg.rows import dict_row

    c = psycopg.connect(URL, row_factory=dict_row, autocommit=True)
    for t in TABLES:
        c.execute(f"DROP TABLE IF EXISTS public.{t} CASCADE")
    c.execute(SQL.read_text())
    c.execute(SQL.read_text())  # idempotent
    c.execute(SQL4.read_text())
    c.execute(SQL4.read_text())
    c.execute(SQL5.read_text())
    c.execute(SQL5.read_text())
    c.autocommit = False
    yield c
    c.rollback()
    c.close()


def _obj(conn, store, name: str, data: bytes) -> str:
    from database.object_store import store_bytes
    return store_bytes(store, conn, data, name, "application/pdf")


def _doc(**kw):
    base = {"doc_type": "technical_proposal", "lifecycle": "submitted", "origin": "drive_import",
            "original_filename": "TP.docx", "project_code": "040", "outcome": "won",
            "extraction_status": "ready", "extracted_text": "Methodology text " * 50,
            "subtype": {"submission_kind": "technical"}}
    base.update(kw)
    return base


@pytest.fixture()
def store(tmp_path):
    from database.object_store import LocalFSStore
    return LocalFSStore(tmp_path / "objects")


def test_one_canonical_copy_and_generated_eligibility(conn, store):
    from database import bd_db

    h = _obj(conn, store, "TP.docx", b"proposal bytes")
    assert _obj(conn, store, "copy.docx", b"proposal bytes") == h  # same bytes, one object
    a = bd_db.register_document(conn, _doc(content_hash=h))
    b = bd_db.register_document(conn, _doc(content_hash=h, original_filename="other.docx"))
    assert a == b
    row = conn.execute("SELECT training_eligible FROM cortech_documents WHERE id = %s", (a,)).fetchone()
    assert row["training_eligible"] is True
    assert conn.execute("SELECT count(*) AS n FROM technical_proposals").fetchone()["n"] == 1
    assert conn.execute("SELECT event FROM learning_events").fetchone()["event"] == "became_eligible"


def test_constraints_block_contradictions(conn, store):
    import psycopg
    from database import bd_db

    h = _obj(conn, store, "FP.xlsx", b"money")
    doc_id = bd_db.register_document(conn, _doc(doc_type="financial_proposal", content_hash=h, restricted=False))
    row = conn.execute("SELECT restricted, extracted_text, training_eligible FROM cortech_documents WHERE id = %s", (doc_id,)).fetchone()
    assert row == {"restricted": True, "extracted_text": None, "training_eligible": False}
    conn.commit()
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE cortech_documents SET restricted = false WHERE id = %s", (doc_id,))
    conn.rollback()
    with pytest.raises(psycopg.errors.CheckViolation):  # non-draft without bytes
        bd_db.register_document(conn, _doc(content_hash=None))
    conn.rollback()
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE cortech_documents SET outcome = 'maybe' WHERE id = %s", (doc_id,))
    conn.rollback()


def test_drafts_never_train_until_submitted(conn, store):
    import psycopg
    from database import bd_db
    from intelligence.training_pairs import build_pairs

    draft_id = bd_db.submit_draft(conn, {"doc_type": "technical_proposal", "title": "Draft", "project_code": "050",
                                         "extracted_text": "1. METHODOLOGY\n" + "We will survey districts. " * 40,
                                         "content_hash": "f" * 64, "lifecycle": "submitted"})
    row = conn.execute("SELECT lifecycle, content_hash, training_eligible, origin FROM cortech_documents WHERE id = %s", (draft_id,)).fetchone()
    assert row == {"lifecycle": "draft", "content_hash": None, "training_eligible": False, "origin": "bd_cortech_draft"}
    conn.commit()
    pair = build_pairs({"id": draft_id, "doc_type": "technical_proposal", "outcome": "won", "project_code": "050",
                        "extracted_text": "1. METHODOLOGY\n" + "We will survey districts. " * 40})[0].as_row()
    with pytest.raises(psycopg.errors.CheckViolation):
        bd_db.add_training_pairs(conn, [pair])
    conn.rollback()
    final = _obj(conn, store, "final.docx", b"final submitted bytes")
    bd_db.mark_submitted(conn, draft_id, final, "2026-12-15")
    row = conn.execute("SELECT lifecycle, outcome, training_eligible FROM cortech_documents WHERE id = %s", (draft_id,)).fetchone()
    assert row == {"lifecycle": "submitted", "outcome": "pending", "training_eligible": True}
    assert bd_db.add_training_pairs(conn, [pair]) == 1
    assert bd_db.add_training_pairs(conn, [pair]) == 0  # pair_hash unique


def test_supersede_and_integrity_view(conn, store):
    from database import bd_db

    v1 = bd_db.register_document(conn, _doc(content_hash=_obj(conn, store, "v1.docx", b"v1")))
    v2 = bd_db.supersede_document(conn, v1, _doc(content_hash=_obj(conn, store, "v2.docx", b"v2")))
    rows = {r["id"]: r for r in conn.execute("SELECT id, lifecycle, supersedes_id, version_no FROM cortech_documents")}
    assert rows[uuid.UUID(v1)]["lifecycle"] == "superseded"
    assert rows[uuid.UUID(v2)]["supersedes_id"] == uuid.UUID(v1) and rows[uuid.UUID(v2)]["version_no"] == 2
    assert bd_db.integrity_issues(conn) == []
    bd_db.register_object(conn, "e" * 64, "fs", store.bucket, "ee/orphan", 3)
    assert [i["issue"] for i in bd_db.integrity_issues(conn)] == ["orphan_object"]


def test_roles_read_scoped_and_write_only_through_functions(conn, store):
    import psycopg
    from database import bd_db

    bd_db.register_document(conn, _doc(content_hash=_obj(conn, store, "a.docx", b"a")))
    bd_db.register_document(conn, _doc(doc_type="contract", content_hash=_obj(conn, store, "c.pdf", b"c")))
    conn.commit()
    conn.execute("SET ROLE bd_model")
    visible = conn.execute("SELECT doc_type FROM cortech_documents").fetchall()
    assert [r["doc_type"] for r in visible] == ["technical_proposal"]
    assert bd_db.submit_draft(conn, {"doc_type": "eoi", "title": "EOI draft", "extracted_text": "x" * 200})
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("INSERT INTO cortech_documents (doc_type, origin, original_filename) VALUES ('cv','manual','x')")
    conn.rollback()
    conn.execute("SET ROLE bd_model")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        bd_db.register_document(conn, _doc(content_hash="a" * 64))
    conn.rollback()
    conn.execute("RESET ROLE")


def test_migration_apply_verify_rollback(conn, store, monkeypatch):
    from scripts import migrate_documents_to_library as m
    from scripts.bd_reconcile import reconcile

    monkeypatch.setenv("BD_CORTECH_MIGRATION_CONFIRM", "yes")
    recs = [
        m.SourceRecord(source="drive", filename="2025-03-01_x_Technical Proposal - Survey.docx",
                       project_folder="040 GIZ - Survey", drive_file_id="f1", extracted_text="Methodology " * 100),
        m.SourceRecord(source="drive", filename="2025-03-01_x_Financial Proposal.xlsx",
                       project_folder="040 GIZ - Survey", drive_file_id="f2"),
        m.SourceRecord(source="drive", filename="2024-02-26_x_service-license.pdf", category="certificates_registration",
                       project_folder="00 Company Corporate Documents/01 Registration and Licences", drive_file_id="f3"),
    ]

    class FakeBytes(m.ByteSource):
        def fetch(self, record):
            return f"bytes of {record.drive_file_id}".encode()

    monkeypatch.setattr(m, "_link_legacy", lambda *a, **k: None)
    planned, _ = m.plan(recs)
    batch = str(uuid.uuid4())
    stats = m.apply_plan(conn, store, planned, batch, byte_source=FakeBytes())
    assert stats["imported"] == 3 and stats["failed"] == 0
    again = m.apply_plan(conn, store, planned, str(uuid.uuid4()), byte_source=FakeBytes())
    assert again["duplicate"] == 3
    report = reconcile(conn, store, rehash=True)
    assert report["ok"], report
    gone = m.rollback(conn, store, batch, delete_objects=True)
    assert gone["orphaned_objects"] == 3
    assert conn.execute("SELECT count(*) AS n FROM cortech_documents").fetchone()["n"] == 0


# ── Email ingestion and access control ─────────────────────────────────────

def _stage(conn, store, name, data, doc_type="technical_proposal", msg="m1", part="1"):
    from database.object_store import object_key_for, sha256_hex
    import json as _json
    h = sha256_hex(data)
    key = object_key_for(h, name)
    store.put(key, data, "application/pdf")
    payload = {"source": "gmail", "content_hash": h, "store": store.name, "bucket": store.bucket, "object_key": key,
               "size_bytes": len(data), "original_filename": name, "mailbox": "cortechconsultinggroup@gmail.com",
               "gmail_message_id": msg, "gmail_attachment_part": part, "sender": "Client <x@client.org>",
               "subject": "Signed docs", "received_at": "2026-12-10T09:00:00+00:00", "proposed_doc_type": doc_type,
               "extracted_text": "Methodology text " * 50}
    return conn.execute("SELECT bd_stage_ingestion(%s::jsonb) AS r", (_json.dumps(payload),)).fetchone()["r"]


def _users(conn):
    conn.execute("INSERT INTO bd_app_users (email, app_role, can_view_restricted) VALUES "
                 "('viewer@cortechcgl.com','viewer',false), ('editor@cortechcgl.com','editor',false), "
                 "('fin@cortechcgl.com','admin',true)")


def test_email_staging_requires_approval_and_dedupes(conn, store):
    _users(conn)
    r = _stage(conn, store, "Technical Proposal.pdf", b"tp bytes")
    assert r["status"] == "pending_review"
    assert conn.execute("SELECT count(*) AS n FROM cortech_documents").fetchone()["n"] == 0
    assert _stage(conn, store, "Technical Proposal.pdf", b"tp bytes", msg="m1")["status"] == "already_staged"
    assert _stage(conn, store, "copy.pdf", b"tp bytes", msg="m2")["status"] == "duplicate"
    assert _stage(conn, store, "ToR.pdf", b"tor", doc_type="tor", msg="m3")["status"] == "skipped"
    from database import bd_db
    with pytest.raises(PermissionError):
        bd_db.approve_ingestion(conn, "viewer@cortechcgl.com", r["id"])
    doc = conn.execute("SELECT bd_approve_ingestion('editor@cortechcgl.com', %s, '{\"project_code\": \"060\"}') AS d",
                       (r["id"],)).fetchone()["d"]
    row = conn.execute("SELECT origin, lifecycle, training_eligible, metadata FROM cortech_documents WHERE id = %s", (doc,)).fetchone()
    assert row["origin"] == "email_import" and row["lifecycle"] == "submitted" and row["training_eligible"] is True
    assert row["metadata"]["email"]["message_id"] == "m1"
    actions = [a["action"] for a in conn.execute("SELECT action FROM bd_audit_log ORDER BY id")]
    assert "denied" in actions and "approve" in actions


def test_restricted_approval_search_and_download_are_scoped_and_audited(conn, store):
    import psycopg
    _users(conn)
    fin = _stage(conn, store, "Financial Proposal.xlsx", b"fp", doc_type="financial_proposal")
    from database import bd_db
    with pytest.raises(PermissionError):
        bd_db.approve_ingestion(conn, "editor@cortechcgl.com", fin["id"])
    fin_doc = conn.execute("SELECT bd_approve_ingestion('fin@cortechcgl.com', %s) AS d", (fin["id"],)).fetchone()["d"]
    tp = _stage(conn, store, "Technical Proposal Survey.pdf", b"tp2", msg="m9")
    tp_doc = conn.execute("SELECT bd_approve_ingestion('editor@cortechcgl.com', %s) AS d", (tp["id"],)).fetchone()["d"]
    viewer = [r["id"] for r in conn.execute("SELECT * FROM bd_search_documents('viewer@cortechcgl.com', '')")]
    admin = [r["id"] for r in conn.execute("SELECT * FROM bd_search_documents('fin@cortechcgl.com', '')")]
    assert fin_doc not in viewer and tp_doc in viewer and fin_doc in admin
    assert bd_db.search_documents(conn, "stranger@gmail.com", "x") == []
    with pytest.raises(PermissionError):
        bd_db.authorize_download(conn, "viewer@cortechcgl.com", fin_doc)
    g = conn.execute("SELECT * FROM bd_authorize_download('viewer@cortechcgl.com', %s, 3600)", (tp_doc,)).fetchone()
    ttl = conn.execute("SELECT expires_at - created_at AS t FROM bd_download_grants WHERE id = %s", (g["grant_id"],)).fetchone()["t"]
    assert ttl.total_seconds() <= 300 and g["object_key"]
    counts = {r["action"]: r["count"] for r in conn.execute("SELECT action, count(*) FROM bd_audit_log GROUP BY 1")}
    assert counts.get("search", 0) >= 2 and counts.get("download") == 1 and counts.get("denied", 0) >= 3
    conn.commit()
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("DELETE FROM bd_audit_log")
    conn.rollback()


def test_ingester_role_can_only_stage(conn, store):
    import psycopg
    conn.commit()
    conn.execute("SET ROLE bd_ingester")
    assert _stage(conn, store, "EOI Cortech.pdf", b"eoi", doc_type="eoi", msg="m5")["status"] == "pending_review"
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("SELECT * FROM cortech_documents")
    conn.rollback()
    conn.execute("SET ROLE bd_model")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("SELECT * FROM bd_authorize_download('fin@cortechcgl.com', gen_random_uuid())")
    conn.rollback()
    conn.execute("RESET ROLE")


def test_email_draft_is_superseded_by_sent_version_and_tax_cert_is_restricted(conn, store):
    from database import bd_db
    from database.object_store import object_key_for, sha256_hex
    import json as _json
    _users(conn)

    def stage(name, data, state, msg, doc_type="technical_proposal", restricted=None):
        h = sha256_hex(data); key = object_key_for(h, name); store.put(key, data, "application/pdf")
        meta = {"version_state": state}
        if restricted:
            meta["restricted"] = True
        return conn.execute("SELECT bd_stage_ingestion(%s::jsonb) AS r", (_json.dumps({
            "source": "gmail", "content_hash": h, "store": store.name, "bucket": store.bucket, "object_key": key,
            "size_bytes": len(data), "original_filename": name, "mailbox": "cortechconsultinggroup@gmail.com",
            "gmail_message_id": msg, "gmail_thread_id": "thr1", "gmail_attachment_part": "1",
            "sender": "info@cortechcgl.com", "proposed_doc_type": doc_type, "proposed_metadata": meta,
            "extracted_text": "Our approach " * 60}),)).fetchone()["r"]

    d1 = stage("Technical Proposal v1.pdf", b"v1", "draft", "m1")
    draft_doc = bd_db.approve_ingestion(conn, "editor@cortechcgl.com", d1["id"])
    row = conn.execute("SELECT lifecycle, origin, training_eligible FROM cortech_documents WHERE id = %s", (draft_doc,)).fetchone()
    assert (row["lifecycle"], row["origin"], row["training_eligible"]) == ("draft", "email_draft", False)
    d2 = stage("Technical Proposal v2.pdf", b"v2", "draft", "m2")
    sent = stage("Technical Proposal final.pdf", b"final", "sent", "m3")
    assert conn.execute("SELECT status FROM ingestion_queue WHERE id = %s", (d2["id"],)).fetchone()["status"] == "duplicate"
    final_doc = bd_db.approve_ingestion(conn, "editor@cortechcgl.com", sent["id"])
    rows = {str(r["id"]): r for r in conn.execute("SELECT id, lifecycle, supersedes_id, version_no, training_eligible FROM cortech_documents")}
    assert rows[draft_doc]["lifecycle"] == "superseded"
    assert str(rows[final_doc]["supersedes_id"]) == draft_doc and rows[final_doc]["version_no"] == 2
    assert rows[final_doc]["training_eligible"] is True
    tax = stage("KRA Tax Compliance Certificate.pdf", b"kra", "sent", "m4", doc_type="certificate", restricted=True)
    assert conn.execute("SELECT extracted_text FROM ingestion_queue WHERE id = %s", (tax["id"],)).fetchone()["extracted_text"] is None
    with pytest.raises(PermissionError):
        bd_db.approve_ingestion(conn, "editor@cortechcgl.com", tax["id"])
    tax_doc = bd_db.approve_ingestion(conn, "fin@cortechcgl.com", tax["id"])
    assert conn.execute("SELECT restricted FROM cortech_documents WHERE id = %s", (tax_doc,)).fetchone()["restricted"] is True


def test_cvs_are_restricted_personal_data(conn):
    import psycopg
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO cortech_documents (doc_type, lifecycle, origin, original_filename, content_hash, restricted) "
                     "VALUES ('cv', 'reference', 'manual', 'a.pdf', NULL, FALSE)")
    conn.rollback()


# ── Dashboard upload through the canonical flow (005) ──────────────────────

def test_dashboard_upload_stages_for_review_with_dedupe_and_audit(conn, store):
    from dashboard import canonical_upload
    from database import bd_db
    _users(conn)
    data = b"%PDF-1.4 technical proposal bytes"
    r = canonical_upload.stage_dashboard_upload(conn, store, actor="editor@cortechcgl.com", kind="proposal",
                                                filename="Technical Proposal Upload.pdf", data=data,
                                                mime_type="application/pdf", meta={"proposal_type": "technical"})
    assert r["ok"] and r["status"] == "pending_review"
    q = conn.execute("SELECT source, status, uploaded_by, proposed_doc_type FROM ingestion_queue").fetchone()
    assert (q["source"], q["status"], q["uploaded_by"], q["proposed_doc_type"]) == ("dashboard_upload", "pending_review", "editor@cortechcgl.com", "technical_proposal")
    obj = conn.execute("SELECT staged_at FROM document_objects").fetchone()
    assert obj["staged_at"] is not None
    assert conn.execute("SELECT count(*) AS n FROM cortech_documents").fetchone()["n"] == 0
    assert conn.execute("SELECT count(*) AS n FROM bd_integrity_issues WHERE issue = 'orphan_object'").fetchone()["n"] == 0
    again = canonical_upload.stage_dashboard_upload(conn, store, actor="editor@cortechcgl.com", kind="proposal",
                                                    filename="Technical Proposal Upload (1).pdf", data=data,
                                                    mime_type="application/pdf", meta={})
    assert again["duplicate"] is True
    assert conn.execute("SELECT count(*) AS n FROM ingestion_queue").fetchone()["n"] == 1
    denied = canonical_upload.stage_dashboard_upload(conn, store, actor="viewer@cortechcgl.com", kind="proposal",
                                                     filename="Another.pdf", data=b"other", mime_type="application/pdf", meta={})
    assert denied["ok"] is False
    tor = canonical_upload.stage_dashboard_upload(conn, store, actor="editor@cortechcgl.com", kind="proposal",
                                                  filename="Terms of Reference Endline.pdf", data=b"tor", mime_type="application/pdf", meta={})
    assert tor["ok"] is False and "opportunity pipeline" in tor["reason"]
    doc = bd_db.approve_ingestion(conn, "editor@cortechcgl.com", r["ingestion_id"])
    row = conn.execute("SELECT origin, lifecycle FROM cortech_documents WHERE id = %s", (doc,)).fetchone()
    assert (row["origin"], row["lifecycle"]) == ("dashboard_upload", "submitted")
    assert conn.execute("SELECT staged_at FROM document_objects").fetchone()["staged_at"] is None
    dup = canonical_upload.stage_dashboard_upload(conn, store, actor="editor@cortechcgl.com", kind="proposal",
                                                  filename="again.pdf", data=data, mime_type="application/pdf", meta={})
    assert dup["duplicate"] is True and str(dup["existing_id"]) == str(doc)
    actions = [a["detail"] for a in conn.execute("SELECT detail FROM bd_audit_log WHERE action IN ('stage', 'denied') ORDER BY id")]
    assert any("dashboard upload pending_review" in (a or "") for a in actions)
    assert any("upload duplicate" in (a or "") for a in actions)
    assert any((a or "").startswith("upload:") for a in actions)


def test_dashboard_cv_upload_is_restricted_and_needs_restricted_admin(conn, store):
    from dashboard import canonical_upload
    from database import bd_db
    _users(conn)
    r = canonical_upload.stage_dashboard_upload(conn, store, actor="editor@cortechcgl.com", kind="cv",
                                                filename="Jane Doe CV.pdf", data=b"cv bytes", mime_type="application/pdf",
                                                meta={}, consultant_id=None)
    assert r.get("status") == "pending_review", r
    q = conn.execute("SELECT proposed_doc_type, extracted_text FROM ingestion_queue").fetchone()
    assert q["proposed_doc_type"] == "cv" and q["extracted_text"] is None
    with pytest.raises(PermissionError):
        bd_db.approve_ingestion(conn, "editor@cortechcgl.com", r["ingestion_id"])
    doc = bd_db.approve_ingestion(conn, "fin@cortechcgl.com", r["ingestion_id"])
    assert conn.execute("SELECT restricted FROM cortech_documents WHERE id = %s", (doc,)).fetchone()["restricted"] is True
