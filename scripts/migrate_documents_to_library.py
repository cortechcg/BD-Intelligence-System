"""Import the Cortech document estate into the canonical BD.Cortech library.

Drive and the old bucket are one-time IMPORT SOURCES. After this runs and the
verification passes, cortech_documents + document_objects are the only
catalogue; Drive is archived read-only and new documents go straight to the
library through the dashboard upload (bd_register_document).

Sources
  * data_library_documents  - Drive import index (478 files; metadata + text)
  * library_documents       - earlier uploads to the Cortech-documents bucket
  * a manifest CSV          - offline planning only (no database, no downloads)

Steps (the default is a dry run that writes nothing):
  plan        classify, dedup, label outcomes, print counts per target table
  --apply     for each file: fetch bytes (Drive API or old bucket), sha256,
              store once in the object store, read back + verify, register the
              object and the document through bd_* functions, link the legacy row
  --verify    counts per table, every row has verified bytes, bd_integrity_issues
  --rollback BATCH_ID   delete one batch's documents and now-orphaned objects

Engine-agnostic: BD_DATABASE_URL (Supabase Postgres or self-hosted PostgreSQL)
and OBJECT_STORE_BACKEND (supabase | r2 | s3 | fs). Writes need
BD_CORTECH_MIGRATION_CONFIRM=yes. Run on a server that has the .env, never
against production without the owner's go-ahead.

    python scripts/migrate_documents_to_library.py --manifest manifest_by_project.csv
    python scripts/migrate_documents_to_library.py --live                       # read-only plan
    BD_CORTECH_MIGRATION_CONFIRM=yes python scripts/migrate_documents_to_library.py --live --apply --limit 20
"""
from __future__ import annotations

import argparse
import collections
import csv
import json
import os
import re
import sys
import uuid
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from intelligence.document_classifier import (  # noqa: E402
    RESTRICTED_TYPES,
    classify,
    label_project_outcomes,
)

CLASSIFIER_VERSION = "bd-cortech-classifier-v1"
MIN_TEXT_CHARS = 300            # below this a PDF is treated as scanned -> needs_ocr
CONFIRM_ENV = "BD_CORTECH_MIGRATION_CONFIRM"
BUCKET = "Cortech-documents"
TRAINABLE_TYPES = {"technical_proposal", "eoi", "deliverable"}  # CVs are restricted personal data
SUBTYPE_TABLES = {
    "technical_proposal": "technical_proposals",
    "financial_proposal": "financial_proposals",
    "eoi": "eois",
    "cv": "cv_library",
    "certificate": "certificates",
    "contract": "contracts",
    "deliverable": "project_deliverables",
    "corporate": "corporate_documents",
    "financial_record": "corporate_documents",
}
_CONTRACT_KINDS = (
    ("award_letter", r"award|notification of award|letter of acceptance"),
    ("purchase_order", r"\blpo\b|purchase order"),
    ("amendment", r"amendment|addendum|extension"),
    ("consortium", r"consortium|joint venture|\bjv\b|teaming"),
    ("subcontract", r"sub-?contract"),
    ("mou", r"\bmou\b|memorandum of understanding"),
    ("contract", r"contract|agreement|signed"),
)


@dataclass
class SourceRecord:
    """One file from any source, normalised."""
    source: str                       # 'drive' | 'bucket' | 'manifest'
    filename: str
    category: str = ""
    project_folder: str = ""
    subject: str = ""
    drive_file_id: str | None = None
    drive_path: str | None = None
    storage_path: str | None = None
    library_document_id: str | None = None
    library_kind: str | None = None   # 'proposal' | 'cv' for bucket rows
    library_outcome: str | None = None
    mime_type: str = "application/octet-stream"
    size_bytes: int = 0
    content_hash: str | None = None
    extracted_text: str | None = None
    restricted_hint: bool = False
    metadata: dict = field(default_factory=dict)

    @property
    def extension(self) -> str:
        suffix = Path(self.filename).suffix.lower().lstrip(".")
        return suffix[:12]


@dataclass
class PlannedDocument:
    record: SourceRecord
    doc_type: str
    target_table: str | None
    restricted: bool
    reason: str
    project_code: str | None
    project_name: str | None
    client: str | None
    country: str | None
    sectors: list[str]
    tender_reference: str | None
    document_date: str | None
    outcome: str
    outcome_source: str
    extraction_status: str
    training_eligible: bool
    subtype: dict
    lifecycle: str = "reference"
    duplicate_of: str | None = None

    def document_payload(self, batch_id: str, content_hash: str | None, extracted_text: str | None) -> dict:
        """JSON for bd_register_document()."""
        r = self.record
        text = None if self.restricted else (extracted_text or None)
        status = self.extraction_status
        if not self.restricted and status in ("pending", "needs_ocr", "failed") and text:
            status = "ready" if len(text.strip()) >= MIN_TEXT_CHARS else "needs_ocr"
        return {
            "doc_type": self.doc_type,
            "lifecycle": self.lifecycle,
            "origin": "drive_import" if r.source in ("drive", "manifest") else "bucket_import",
            "title": Path(r.filename).stem.replace("_", " ")[:300],
            "original_filename": r.filename,
            "file_extension": r.extension,
            "content_hash": content_hash,
            "dedup_key": dedup_key(r.filename),
            "source_drive_file_id": r.drive_file_id,
            "source_drive_path": r.drive_path,
            "legacy_library_document_id": r.library_document_id,
            "project_code": self.project_code,
            "project_name": self.project_name,
            "drive_folder": (r.project_folder or "").split("/")[0] or None,
            "client": self.client,
            "country": self.country,
            "sectors": self.sectors,
            "tender_reference": self.tender_reference,
            "document_date": self.document_date,
            "submission_date": self.document_date if self.lifecycle == "submitted" else None,
            "outcome": self.outcome,
            "outcome_source": self.outcome_source,
            "restricted": self.restricted,
            "third_party": bool(r.metadata.get("third_party")),
            "classification_reason": self.reason[:300],
            "classifier_version": CLASSIFIER_VERSION,
            "extraction_status": "restricted" if self.restricted else status,
            "extraction_method": ("drive_import" if r.source == "drive" else "library_ingest") if text else None,
            "extracted_text": text,
            "created_by": "migrate_documents_to_library",
            "migration_batch_id": batch_id,
            "metadata": {**r.metadata, "source": r.source, "category": r.category,
                         "project_folder": r.project_folder, "size_bytes": r.size_bytes},
            "subtype": self.subtype,
        }


# ── Sources ────────────────────────────────────────────────────────────────

def records_from_manifest(path: Path) -> list[SourceRecord]:
    """Offline: the Drive index (manifest_by_project.csv) or its classified copy."""
    with Path(path).open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    return [
        SourceRecord(
            source="manifest",
            filename=row.get("filename", ""),
            category=row.get("category", ""),
            project_folder=row.get("project_folder", ""),
            subject=row.get("subject", ""),
            drive_path=f"{row.get('project_folder', '')}/{row.get('filename', '')}".strip("/"),
        )
        for row in rows
    ]


def records_from_drive_rows(rows: Iterable[dict]) -> list[SourceRecord]:
    """data_library_documents rows -> SourceRecord. Uses the stored manifest metadata."""
    out = []
    for row in rows:
        meta = row.get("manifest_metadata") or {}
        out.append(SourceRecord(
            source="drive",
            filename=row.get("filename") or "",
            category=meta.get("category", ""),
            project_folder=meta.get("project_folder") or row.get("project") or "",
            subject=meta.get("subject", ""),
            drive_file_id=row.get("drive_file_id"),
            drive_path=row.get("drive_path"),
            mime_type=row.get("mime_type") or "application/octet-stream",
            size_bytes=int(row.get("size_bytes") or 0),
            extracted_text=row.get("extracted_text"),
            restricted_hint=bool(row.get("restricted")),
            metadata={"legacy_document_type": row.get("document_type"),
                      "legacy_outcome_status": row.get("outcome_status"),
                      "third_party": bool(row.get("third_party"))},
        ))
    return out


def records_from_library_rows(rows: Iterable[dict]) -> list[SourceRecord]:
    """library_documents rows (bucket uploads) -> SourceRecord."""
    out = []
    for row in rows:
        path = row.get("storage_path") or ""
        out.append(SourceRecord(
            source="bucket",
            filename=row.get("filename") or row.get("original_filename") or Path(path).name,
            category="cv" if row.get("kind") == "cv" else (row.get("proposal_type") or "proposal"),
            storage_path=path or None,
            library_document_id=row.get("id"),
            library_kind=row.get("kind"),
            library_outcome=row.get("outcome"),
            content_hash=row.get("content_hash"),
            mime_type=row.get("mime_type") or "application/octet-stream",
            size_bytes=int(row.get("size_bytes") or 0),
        ))
    return out


# ── Planning (pure) ────────────────────────────────────────────────────────

def dedup_key(filename: str) -> str:
    name = re.sub(r"^20\d{2}-\d{2}-\d{2}_[^_]*_", "", str(filename or "")).casefold()
    name = re.sub(r"\s*\(\d+\)(?=\.[a-z0-9]+$)", "", name)
    return re.sub(r"[^a-z0-9.]+", "", name)


def _subtype(doc_type: str, c, record: SourceRecord) -> dict:
    name = record.filename.casefold()
    if doc_type == "technical_proposal":
        kind = "combined_technical_financial" if c.has_financial_content else (
            "concept_note" if "concept note" in name else "technical")
        return {"submission_kind": kind, "assignment_title": c.project_name}
    if doc_type == "eoi":
        return {"assignment_title": c.project_name}
    if doc_type == "certificate":
        return {"certificate_kind": c.certificate_kind or "other", "legal_entity": _legal_entity(name),
                "jurisdiction": _jurisdiction(name)}
    if doc_type == "contract":
        kind = next((k for k, pattern in _CONTRACT_KINDS if re.search(pattern, name)), "other")
        return {"contract_kind": kind, "counterparty": c.client}
    if doc_type == "deliverable":
        return {"deliverable_kind": c.deliverable_kind or "other",
                "is_final": bool(re.search(r"final", name)) and not re.search(r"draft", name)}
    if doc_type in ("corporate", "financial_record"):
        if doc_type == "financial_record":
            kind = "financial_record"
        elif re.search(r"profile|capability", name):
            kind = "company_profile"
        elif re.search(r"reference|testimonial", name):
            kind = "references"
        elif re.search(r"policy|code of conduct|safeguard|psea", name):
            kind = "policy"
        else:
            kind = "other"
        return {"corporate_kind": kind}
    if doc_type == "cv":
        return {"full_name": None, "is_current": True}
    return {}


def _legal_entity(name: str) -> str | None:
    if re.search(r"\bkenya|\bkra\b|nairobi", name):
        return "Cortech Kenya"
    if re.search(r"\buk\b|united kingdom|companies house", name):
        return "Cortech UK"
    if re.search(r"somali|mogadishu|\bfgs\b|banadir", name):
        return "Cortech Somalia"
    return None


def _jurisdiction(name: str) -> str | None:
    entity = _legal_entity(name)
    return {"Cortech Kenya": "Kenya", "Cortech UK": "United Kingdom", "Cortech Somalia": "Somalia"}.get(entity or "")


def plan(records: list[SourceRecord], today: date | None = None) -> tuple[list[PlannedDocument], dict]:
    rows = []
    for record in records:
        if record.source == "bucket" and record.library_kind == "cv":
            c = classify("cv", record.filename, "", "")
            c.doc_type, c.target_table = "cv", "cv_library"
        else:
            c = classify(record.category, record.filename, record.project_folder, record.subject)
        rows.append({"category": record.category, "filename": record.filename,
                     "project_folder": record.project_folder, "subject": record.subject,
                     "classification": c, "record": record})
    labels = label_project_outcomes(rows, today=today)

    planned: list[PlannedDocument] = []
    seen_hash: dict[str, str] = {}
    seen_key: dict[tuple[str, int], str] = {}
    for row in rows:
        c, record = row["classification"], row["record"]
        restricted = bool(c.restricted or record.restricted_hint or c.doc_type in RESTRICTED_TYPES)
        label = labels.get(c.project_code or "")
        if record.library_outcome in ("won", "lost") and c.doc_type in ("technical_proposal", "financial_proposal", "eoi"):
            outcome, source = record.library_outcome, "library_documents"
        elif label and c.doc_type in ("technical_proposal", "financial_proposal", "eoi", "deliverable", "contract"):
            outcome, source = label["outcome"], f"project_evidence:{label['confidence']}"
        else:
            outcome, source = "unknown", "none"
        text = record.extracted_text or ""
        if restricted:
            extraction = "restricted"
        elif record.extension == "zip":
            extraction = "skipped"
        elif text and len(text.strip()) >= MIN_TEXT_CHARS:
            extraction = "ready"
        elif text or record.source == "drive":
            extraction = "needs_ocr" if record.extension in ("pdf", "") else "failed"
        else:
            extraction = "pending"
        doc = PlannedDocument(
            record=record, doc_type=c.doc_type, target_table=SUBTYPE_TABLES.get(c.doc_type),
            restricted=restricted, reason=c.reason, project_code=c.project_code,
            project_name=c.project_name, client=c.client, country=c.country, sectors=list(c.sectors),
            tender_reference=c.tender_reference, document_date=c.document_date,
            outcome=outcome, outcome_source=source, extraction_status=extraction,
            training_eligible=(not restricted and c.doc_type in TRAINABLE_TYPES and outcome != "lost"
                               and extraction != "skipped"),
            subtype=_subtype(c.doc_type, c, record),
            lifecycle="submitted" if c.doc_type in ("technical_proposal", "financial_proposal", "eoi") else "reference",
        )
        ident = record.drive_file_id or record.storage_path or record.filename
        if record.content_hash and record.content_hash in seen_hash:
            doc.duplicate_of = seen_hash[record.content_hash]
        else:
            key = (dedup_key(record.filename), int(record.size_bytes or 0))
            if key in seen_key and (record.size_bytes or record.source == "manifest"):
                doc.duplicate_of = seen_key[key]
            seen_key.setdefault(key, ident)
            if record.content_hash:
                seen_hash[record.content_hash] = ident
        if doc.duplicate_of:
            doc.training_eligible = False
        planned.append(doc)
    return planned, labels


def summarise(planned: list[PlannedDocument], labels: dict) -> dict:
    live = [p for p in planned if not p.duplicate_of]
    return {
        "files": len(planned),
        "duplicates_skipped": len(planned) - len(live),
        "cortech_documents": len(live),
        "by_target_table": dict(collections.Counter(p.target_table or "cortech_documents only" for p in live).most_common()),
        "by_doc_type": dict(collections.Counter(p.doc_type for p in live).most_common()),
        "restricted": sum(p.restricted for p in live),
        "training_eligible": sum(p.training_eligible for p in live),
        "extraction_status": dict(collections.Counter(p.extraction_status for p in live).most_common()),
        "technical_proposals_by_outcome": dict(collections.Counter(
            p.outcome for p in live if p.doc_type == "technical_proposal").most_common()),
        "projects": len(labels),
        "project_outcomes": dict(collections.Counter(v["outcome"] for v in labels.values()).most_common()),
        "by_source": dict(collections.Counter(p.record.source for p in live).most_common()),
    }


def project_rows(planned: list[PlannedDocument], labels: dict) -> list[dict]:
    rows = {}
    for p in planned:
        if not p.project_code or p.project_code in rows:
            continue
        label = labels.get(p.project_code, {})
        rows[p.project_code] = {
            "project_code": p.project_code,
            "project_name": p.project_name,
            "client": p.client,
            "country": p.country,
            "sectors": p.sectors,
            "tender_reference": p.tender_reference,
            "outcome": label.get("outcome", "unknown"),
            "outcome_confidence": label.get("confidence", "none"),
            "outcome_evidence": label.get("evidence", []),
            "drive_folder": p.record.project_folder.split("/")[0] or None,
        }
    return list(rows.values())


# ── Live (engine-agnostic: psycopg + object store) ─────────────────────────

def require_confirmation() -> None:
    if os.getenv(CONFIRM_ENV, "").strip().lower() != "yes":
        raise SystemExit(f"Refusing to write: set {CONFIRM_ENV}=yes after reviewing the dry-run plan.")


def load_live_records(conn) -> list[SourceRecord]:
    drive, library = [], []
    if conn.execute("SELECT to_regclass('public.data_library_documents') AS t").fetchone()["t"]:
        drive = conn.execute(
            "SELECT drive_file_id, filename, mime_type, size_bytes, drive_path, project, document_type, "
            "outcome_status, third_party, restricted, extracted_text, manifest_metadata FROM data_library_documents"
        ).fetchall()
    if conn.execute("SELECT to_regclass('public.library_documents') AS t").fetchone()["t"]:
        library = conn.execute("SELECT * FROM library_documents").fetchall()
    return records_from_drive_rows(drive) + records_from_library_rows([{**r, "id": str(r["id"])} for r in library])


class ByteSource:
    """Fetches the original bytes of a planned file from where it lives today."""

    def __init__(self, drive=None, legacy_bucket=None):
        self._drive = drive
        self._legacy = legacy_bucket

    def fetch(self, record: SourceRecord) -> bytes:
        if record.drive_file_id:
            if self._drive is None:
                from dashboard.data_library import create_drive_client
                self._drive = create_drive_client()
            from dashboard.data_library import _export_mime
            export = _export_mime({"mimeType": record.mime_type}, record.filename)
            return self._drive.download_bytes(record.drive_file_id, export_mime_type=export)
        if record.storage_path:
            if self._legacy is None:
                from database.object_store import SupabaseStorageStore
                self._legacy = SupabaseStorageStore(BUCKET)
            return self._legacy.get(record.storage_path)
        raise ValueError(f"no byte source for {record.filename}")


def _extract(record: SourceRecord, data: bytes) -> str:
    if record.extracted_text:
        return record.extracted_text
    try:
        from dashboard.data_library import extract_document_text
        return extract_document_text(record.filename, data) or ""
    except Exception:  # noqa: BLE001 - unreadable files become needs_ocr / failed
        return ""


def apply_plan(conn, store, planned: list[PlannedDocument], batch_id: str, *, byte_source: ByteSource | None = None,
               limit: int | None = None) -> collections.Counter:
    """Import each non-duplicate file. Commits per document so a failure loses one file, not the batch."""
    require_confirmation()
    from database import bd_db
    from database.object_store import store_bytes

    byte_source = byte_source or ByteSource()
    stats: collections.Counter = collections.Counter()
    todo = [p for p in planned if not p.duplicate_of]  # zips and scans too: every file gets one canonical copy
    for p in todo[: limit or None]:
        r = p.record
        try:
            data = byte_source.fetch(r)
            digest = store_bytes(store, conn, data, r.filename, r.mime_type)
            existing = conn.execute("SELECT id FROM cortech_documents WHERE content_hash = %s", (digest,)).fetchone()
            text = None if p.restricted else _extract(r, data)
            doc_id = bd_db.register_document(conn, p.document_payload(batch_id, digest, text))
            status = "duplicate" if existing else "imported"
            _link_legacy(conn, r, doc_id, status)
            conn.commit()
            stats[status] += 1
            stats[p.target_table or "cortech_documents only"] += 0 if existing else 1
        except Exception as exc:  # noqa: BLE001 - record and continue
            conn.rollback()
            _link_legacy(conn, r, None, "failed")
            conn.commit()
            stats["failed"] += 1
            print(json.dumps({"failed": r.filename, "error": str(exc)[:300]}))
    return stats


def _link_legacy(conn, record: SourceRecord, doc_id: str | None, status: str) -> None:
    if record.drive_file_id:
        conn.execute("UPDATE data_library_documents SET canonical_document_id = %s, import_status = %s, "
                     "imported_at_canonical = NOW() WHERE drive_file_id = %s", (doc_id, status, record.drive_file_id))
    elif record.library_document_id and doc_id:
        conn.execute("UPDATE library_documents SET canonical_document_id = %s WHERE id = %s",
                     (doc_id, record.library_document_id))


def verify(conn, store, planned: list[PlannedDocument] | None = None, *, rehash: bool = False) -> dict:
    """Counts, byte checks and the integrity view. 'ok' is the cutover gate."""
    from database import bd_db
    from database.object_store import sha256_hex

    counts = {r["doc_type"]: 0 for r in []}
    for row in conn.execute("SELECT doc_type, count(*) AS n FROM cortech_documents WHERE lifecycle <> 'draft' GROUP BY 1"):
        counts[row["doc_type"]] = row["n"]
    missing, mismatched = [], []
    for obj in bd_db.objects(conn):
        if not store.exists(obj["object_key"]):
            missing.append(obj["content_hash"])
        elif rehash:
            if sha256_hex(store.get(obj["object_key"])) != obj["content_hash"]:
                mismatched.append(obj["content_hash"])
            else:
                bd_db.mark_object_verified(conn, obj["content_hash"])
    issues = bd_db.integrity_issues(conn)
    expected = None
    if planned is not None:
        expected = dict(collections.Counter(p.doc_type for p in planned
                                            if not p.duplicate_of))
    unimported = 0
    if conn.execute("SELECT to_regclass('public.data_library_documents') AS t").fetchone()["t"]:
        unimported = conn.execute("SELECT count(*) AS n FROM data_library_documents "
                                  "WHERE import_status NOT IN ('imported', 'duplicate', 'skipped')").fetchone()["n"]
    blocking = [i for i in issues if i["issue"] not in ("possible_duplicate", "object_never_verified")]
    ok = (not missing and not mismatched and not blocking and unimported == 0
          and (expected is None or all(counts.get(k, 0) >= v for k, v in expected.items())))
    return {"ok": ok, "documents_by_type": counts, "expected_by_type": expected, "objects_missing": len(missing),
            "objects_hash_mismatch": len(mismatched), "drive_rows_not_imported": unimported,
            "integrity_issues": dict(collections.Counter(i["issue"] for i in issues))}


def rollback(conn, store, batch_id: str, *, delete_objects: bool = False) -> dict:
    require_confirmation()
    uuid.UUID(batch_id)
    rows = conn.execute("SELECT * FROM bd_rollback_batch(%s)", (batch_id,)).fetchall()
    deleted_bytes = 0
    if delete_objects:
        for row in rows:
            try:
                store.delete(row["object_key"])  # type: ignore[attr-defined]
                deleted_bytes += 1
            except Exception:  # noqa: BLE001
                pass
    return {"orphaned_objects": len(rows), "object_bytes_deleted": deleted_bytes}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--manifest", type=Path, help="offline plan from a manifest CSV")
    source.add_argument("--live", action="store_true", help="read data_library_documents and library_documents")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--rehash", action="store_true", help="with --verify: download and re-hash every object")
    parser.add_argument("--rollback", metavar="BATCH_ID")
    parser.add_argument("--delete-objects", action="store_true", help="with --rollback: also delete orphaned bytes")
    parser.add_argument("--batch-id", default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--today", type=date.fromisoformat, default=None)
    parser.add_argument("--plan-out", type=Path, default=None, help="write the per-file plan as CSV")
    args = parser.parse_args(argv)

    if args.manifest and (args.apply or args.rollback or args.verify):
        parser.error("--apply/--verify/--rollback need --live")

    if args.manifest:
        planned, labels = plan(records_from_manifest(args.manifest), today=args.today)
        _report(planned, labels, args, None)
        return 0

    from database import bd_db
    from database.object_store import from_env

    store = from_env()
    with bd_db.connect() as conn:
        if args.rollback:
            print(json.dumps(rollback(conn, store, args.rollback, delete_objects=args.delete_objects)))
            return 0
        planned, labels = plan(load_live_records(conn), today=args.today)
        batch_id = args.batch_id or str(uuid.uuid4())
        _report(planned, labels, args, batch_id if args.apply else None)
        if args.apply:
            print(json.dumps({"batch_id": batch_id, "applied": apply_plan(conn, store, planned, batch_id, limit=args.limit)}, indent=2))
        if args.verify:
            print(json.dumps({"verify": verify(conn, store, planned, rehash=args.rehash)}, indent=2, default=str))
    return 0


def _report(planned, labels, args, batch_id) -> None:
    summary = summarise(planned, labels)
    summary["mode"] = "apply" if batch_id else "dry-run"
    summary["batch_id"] = batch_id
    print(json.dumps(summary, indent=2))
    if args.plan_out:
        with args.plan_out.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["filename", "source", "doc_type", "lifecycle", "target_table", "restricted", "outcome",
                             "extraction_status", "training_eligible", "duplicate_of"])
            for p in planned:
                writer.writerow([p.record.filename, p.record.source, p.doc_type, p.lifecycle, p.target_table or "",
                                 p.restricted, p.outcome, p.extraction_status, p.training_eligible, p.duplicate_of or ""])


if __name__ == "__main__":
    raise SystemExit(main())
