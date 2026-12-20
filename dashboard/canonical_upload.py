"""Dashboard uploads into the BD.Cortech canonical flow (sql/bd_cortech/005).

    bytes -> object store (content-addressed key, read back and hash-checked)
          -> bd_stage_upload(): document_objects row (marked staged) + ingestion_queue row
             (source dashboard_upload, status pending_review), deduplicated by sha256,
             audit row written.

Nothing uploaded this way is canonical, searchable or trainable until an editor or
admin approves it in the review queue (bd_approve_ingestion). The legacy
library_documents path stays in place until BD_DASHBOARD_DATABASE_URL is set, so
switching over is a settings change on a Tuesday, not a code change.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from intelligence.document_classifier import classify
from intelligence.restriction_rules import restriction_reason

DB_URL_ENV = "BD_DASHBOARD_DATABASE_URL"
TOR_WORDS = ("tor", "terms of reference", "rfp", "rfq", "request for proposal", "request for proposals",
             "invitation to bid", "itb")


def enabled() -> bool:
    return bool((os.getenv(DB_URL_ENV) or "").strip())


def proposed_type(kind: str, filename: str, meta: dict) -> str:
    if kind == "cv":
        return "cv"
    chosen = str(meta.get("proposal_type") or "").strip().lower()
    mapped = {"technical": "technical_proposal", "eoi": "eoi", "financial": "financial_proposal"}.get(chosen)
    if mapped:
        return mapped
    detected = classify("", filename).doc_type
    if detected in ("technical_proposal", "financial_proposal", "eoi", "contract", "certificate", "deliverable",
                    "corporate", "financial_record", "bid_annex"):
        return detected
    return "technical_proposal" if kind == "proposal" else "other"


def looks_like_tor(filename: str, meta: dict) -> bool:
    text = f"{Path(filename).stem} {meta.get('title') or ''}".lower().replace("_", " ").replace("-", " ")
    if any(w in text for w in ("proposal", "eoi", "expression of interest")):
        return False
    return any(f" {w} " in f" {text} " for w in TOR_WORDS)


def stage_dashboard_upload(conn, store, *, actor: str, kind: str, filename: str, data: bytes, mime_type: str,
                           meta: dict, consultant_id: str | None = None) -> dict:
    from database.object_store import object_key_for, sha256_hex

    if looks_like_tor(filename, meta):
        return {"ok": False, "filename": filename,
                "reason": "ToRs and RFPs stay in the opportunity pipeline; upload the tender there instead"}
    doc_type = proposed_type(kind, filename, meta)
    digest = sha256_hex(data)
    key = object_key_for(digest, filename)
    if not store.exists(key):
        store.put(key, data, mime_type)
    if sha256_hex(store.get(key)) != digest:
        raise IOError(f"read-back hash mismatch for {key}")
    restricted = doc_type in ("financial_proposal", "financial_record", "contract", "cv") or bool(restriction_reason(filename))
    text = None
    if not restricted:
        try:
            from dashboard.data_library import extract_document_text
            text = extract_document_text(filename, data) or None
        except Exception:  # noqa: BLE001 - extraction is best effort; approval can re-extract
            text = None
    payload = {
        "source": "dashboard_upload",
        "content_hash": digest,
        "store": store.name,
        "bucket": store.bucket,
        "object_key": key,
        "size_bytes": len(data),
        "mime_type": mime_type,
        "original_filename": filename,
        "proposed_doc_type": doc_type,
        "proposed_metadata": {k: v for k, v in {
            "title": str(meta.get("title") or "").strip() or None,
            "client": str(meta.get("client") or "").strip() or None,
            "donor": str(meta.get("donor") or "").strip() or None,
            "country": str(meta.get("country") or "").strip() or None,
            "submission_date": str(meta.get("submission_date") or "").strip() or None,
            "restricted": restricted or None,
        }.items() if v},
        "classification_reason": f"dashboard upload ({kind})",
        "extracted_text": text,
        "upload_meta": {k: v for k, v in {
            "kind": kind, "consultant_id": consultant_id, "outcome": meta.get("outcome"),
            "proposal_type": meta.get("proposal_type"), "sectors": meta.get("sectors"),
        }.items() if v},
    }
    result = conn.execute("SELECT bd_stage_upload(%s, %s::jsonb) AS r", (actor, json.dumps(payload, default=str))).fetchone()["r"]
    conn.commit()
    status = result.get("status")
    if status == "denied":
        return {"ok": False, "filename": filename, "reason": result.get("reason") or "Not allowed to upload"}
    if status == "duplicate":
        return {"ok": True, "duplicate": True, "filename": filename,
                "existing_id": result.get("duplicate_of") or result.get("id"),
                "reason": "Already in the library or waiting for review"}
    if status == "skipped":
        return {"ok": False, "filename": filename, "reason": result.get("reason")}
    return {"ok": True, "filename": filename, "ingestion_id": result.get("id"), "status": "pending_review",
            "reason": "Uploaded and waiting for review"}
