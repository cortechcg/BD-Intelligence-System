"""Email ingestion: Gmail attachments -> ingestion_queue (pending_review). Never canonical by itself.

Mailbox: cortechconsultinggroup@gmail.com (info@cortechcgl.com forwards there).
Accepted: technical and financial proposals, EOIs, contracts, certificates.
Senders:  allow-list only: Cortech's own sent mail (cortechconsultinggroup@gmail.com,
          info@cortechcgl.com) and known consultant addresses (GMAIL_INGEST_ALLOWED_SENDERS
          adds more). Anything else is ignored.
Skipped:  ToRs/RFPs/RFQs/ITBs (they stay in the opportunity pipeline); alerts, bills and
          invoices, vendor pitches and job applications; images, invites, signatures;
          anything the filter cannot place in an accepted type.
Zips:     bundles up to 25 MB are expanded and each member is judged on its own.
Drafts:   a Gmail draft is a version. If the same thread has a sent submission of the
          same type, the draft is skipped; otherwise it is staged as a draft, and a later
          sent version supersedes it (in the queue and, once approved, in the library).
Dedupe:   by sha256, so "(1)" re-sends and forwarded copies collapse to one row.
Portals:  submissions made through in-tend, Coupa, Jaggaer and other portals never
          arrive as attachments; upload those by hand in the dashboard (source
          dashboard_upload, same review queue).
Restricted: financial proposals, contracts and tax/KRA certificates are staged as
          restricted (no text stored; approval needs a named admin).

For each accepted attachment:
  bytes -> sha256 -> object store (content-addressed key, same as canonical)
  -> bd_stage_ingestion(): dedupe against canonical objects and staged rows,
     record provenance (message id, thread, sender, recipients, subject, date),
     status 'pending_review' (or 'duplicate').
An editor/admin approves in the dashboard (bd_approve_ingestion); only then the
document is registered in cortech_documents and can become training-eligible.

Runs every 10 minutes from cron on an Oracle VM (poll; no Pub/Sub needed):
    BD_INGEST_DATABASE_URL=postgresql://bd_ingest:...  GMAIL_INGEST_CLIENT_ID=... GMAIL_INGEST_CLIENT_SECRET=... \
    GMAIL_INGEST_REFRESH_TOKEN=...  python scripts/bd_email_ingest.py            # dry run: list what would be staged
    ... python scripts/bd_email_ingest.py --apply
The refresh token is for gmail.readonly only. The ingester's DB login has role
bd_ingester: EXECUTE bd_stage_ingestion and its cursor table, nothing else.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MAILBOX = os.getenv("GMAIL_INGEST_MAILBOX", "cortechconsultinggroup@gmail.com")
DB_URL_ENV = "BD_INGEST_DATABASE_URL"
ACCEPTED_TYPES = ("technical_proposal", "financial_proposal", "eoi", "contract", "certificate")
DOC_EXTENSIONS = {".pdf", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".zip", ".rtf"}
GMAIL_QUERY = ("has:attachment -in:chats -in:spam -in:trash -category:promotions -category:social "
               "(filename:pdf OR filename:docx OR filename:doc OR filename:xlsx OR filename:xls OR filename:zip OR filename:rtf)")
MAX_BYTES = 40 * 1024 * 1024
MAX_ZIP_BYTES = 25 * 1024 * 1024
MAX_ZIP_MEMBERS = 200
MAX_ZIP_UNCOMPRESSED = 200 * 1024 * 1024
ALLOWED_SENDERS = frozenset(a.strip().lower() for a in (
    "cortechconsultinggroup@gmail.com,info@cortechcgl.com,ianluke4@gmail.com,aden.diis@cortechcgl.com,asharahbiil@gmail.com,"
    + os.getenv("GMAIL_INGEST_ALLOWED_SENDERS", "")).split(",") if a.strip())
CORTECH_DOMAINS = ("@cortechcgl.com",)
_NOISE_SUBJECT = re.compile(
    r"\b(alert|security alert|sign-?in|verify|verification|newsletter|webinar|unsubscribe|digest|"
    r"invoice|bill|billing|statement of account|receipt|payment (reminder|confirmation|advice)|subscription|renewal|"
    r"job application|application for (the )?(position|post|role|job)|vacancy|internship|enumerator|research assistant|"
    r"curriculum vitae|\bcv\b|resume|opportunit(y|ies) (with|at)|"
    r"(our|chauffeur|cleaning|printing|catering|it|security|transport|car hire) services?|special offer|introducing|partnership proposal|"
    r"quotation for (our|your) services|demo)\b", re.I)
_NOISE_SENDER = re.compile(r"no-?reply|noreply|notifications?@|alerts?@|mailer-daemon|billing@|invoices?@|bookings?@|marketing@|news@", re.I)

_TOR = re.compile(
    r"\b(tors?|terms[\s_-]+of[\s_-]+reference|rfps?|request[\s_-]+for[\s_-]+(proposals?|quotations?|expressions?[\s_-]+of[\s_-]+interest)|"
    r"rfq|itb|invitation[\s_-]+to[\s_-]+(bid|tender)|tender[\s_-]+(notice|document|dossier)|solicitation|"
    r"scope[\s_-]+of[\s_-]+work|bidding[\s_-]+document|rfi|reoi)\b", re.I)
_OUR_SUBMISSION = re.compile(r"\b(cortech|kotech)\b.{0,40}\b(proposal|submission|eoi|expression of interest)\b|"
                             r"\b(technical|financial)[\s_-]+proposal\b|\bexpression[\s_-]+of[\s_-]+interest\b|\beoi\b", re.I)
_CERT = re.compile(r"certificate|certification|licen[cs]e|registration|tax[\s_-]+compliance|iso[\s_-]?\d{4,5}|permit|clearance", re.I)
_CONTRACT = re.compile(r"\bcontract\b|agreement|\blpo\b|purchase[\s_-]+order|award[\s_-]+letter|notification[\s_-]+of[\s_-]+award|"
                       r"letter[\s_-]+of[\s_-]+acceptance|\bmou\b|sub-?contract", re.I)
_FINANCIAL = re.compile(r"financial[\s_-]+(proposal|offer|bid)|price[\s_-]+(schedule|proposal)|budget[\s_-]+breakdown|bill[\s_-]+of[\s_-]+quantities", re.I)
_TECHNICAL = re.compile(r"technical[\s_-]+(proposal|offer|bid)|methodology|inception[\s_-]+proposal|concept[\s_-]+note", re.I)
_EOI = re.compile(r"\beoi\b|expression[\s_-]+of[\s_-]+interest", re.I)
_NOISE = re.compile(r"^(image\d*|outlook-|signature|logo|banner)|\.ics$|invite", re.I)


@dataclass
class Decision:
    accept: bool
    doc_type: str | None
    reason: str
    restricted: bool = False


def sender_address(sender: str | None) -> str:
    return (getaddresses([sender or ""])[0][1] or "").lower()


def sender_allowed(sender: str | None) -> bool:
    addr = sender_address(sender)
    return addr in ALLOWED_SENDERS or addr.endswith(CORTECH_DOMAINS)


def message_is_noise(sender: str | None, subject: str | None) -> str | None:
    """Alerts, bills, vendor pitches and job applications. Returns the reason, or None."""
    if _NOISE_SENDER.search(sender or ""):
        return "automated sender (alerts, bills, bookings)"
    if _NOISE_SUBJECT.search(subject or ""):
        return "alert, bill, vendor pitch or job application"
    return None


def clean_filename(filename: str) -> str:
    """'Technical Proposal (1).pdf' -> 'Technical Proposal.pdf'. Bytes decide duplicates; this tidies titles."""
    stem, ext = Path(filename).stem, Path(filename).suffix
    stem = re.sub(r"(\s*[\(\[]\d{1,2}[\)\]]|[\s_-]+copy(\s*\d+)?|\s*-\s*Copy)+$", "", stem, flags=re.I).strip()
    return f"{stem or 'document'}{ext}"


def _restricted(doc_type: str | None, filename: str) -> bool:
    from intelligence.document_classifier import RESTRICTED_NAME, RESTRICTED_TYPES
    return doc_type in RESTRICTED_TYPES or bool(RESTRICTED_NAME.search(Path(filename).stem))


def is_tor(filename: str, subject: str = "") -> bool:
    """ToRs/RFPs are skipped unless the file is clearly our own proposal/EOI responding to one."""
    name = Path(filename).stem
    if _OUR_SUBMISSION.search(name) or _FINANCIAL.search(name) or _TECHNICAL.search(name):
        return False
    return bool(_TOR.search(name) or (not name.strip() and _TOR.search(subject or "")))


def decide(filename: str, subject: str = "", mime_type: str = "", size: int = 0) -> Decision:
    d = _decide(filename, subject, mime_type, size)
    if d.accept and d.doc_type != "archive":
        d.restricted = _restricted(d.doc_type, filename)
    return d


def _decide(filename: str, subject: str = "", mime_type: str = "", size: int = 0) -> Decision:
    ext = Path(filename).suffix.lower()
    if ext not in DOC_EXTENSIONS:
        return Decision(False, None, f"not a document type ({ext or mime_type or 'no extension'})")
    if _NOISE.search(filename):
        return Decision(False, None, "signature/inline image or invite")
    if ext == ".zip":
        if size and size > MAX_ZIP_BYTES:
            return Decision(False, None, "zip larger than 25 MB")
        return Decision(True, "archive", "zip bundle: members judged one by one")
    if size and size > MAX_BYTES:
        return Decision(False, None, "larger than 40 MB")
    if is_tor(filename, subject):
        return Decision(False, None, "ToR/RFP: stays in the opportunity pipeline")
    name = Path(filename).stem
    both = f"{name} {subject or ''}"
    if _FINANCIAL.search(name):
        return _d("financial_proposal", "financial proposal in filename")
    if _TECHNICAL.search(name):
        return _d("technical_proposal", "technical proposal in filename")
    if _EOI.search(name):
        return _d("eoi", "EOI in filename")
    if _CONTRACT.search(name):
        return _d("contract", "contract/award in filename")
    if _CERT.search(name):
        return _d("certificate", "certificate/licence in filename")
    if re.search(r"\bproposal\b", name, re.I) and not _TOR.search(both):
        return _d("technical_proposal", "proposal in filename")
    # Filename says nothing: fall back to the subject, but only for strong signals.
    if _FINANCIAL.search(subject or ""):
        return _d("financial_proposal", "financial proposal in subject")
    if _EOI.search(subject or "") and not _TOR.search(subject or ""):
        return _d("eoi", "EOI in subject")
    if _CONTRACT.search(subject or ""):
        return _d("contract", "contract/award in subject")
    if _CERT.search(subject or ""):
        return _d("certificate", "certificate in subject")
    return Decision(False, None, "could not place it in an accepted type")


def _d(doc_type: str, reason: str, filename: str = "") -> Decision:
    return Decision(True, doc_type, reason)


def stage_payload(*, message: dict, part: dict, data: bytes, decision: Decision, store_name: str, bucket: str,
                  object_key: str, content_hash: str, extracted_text: str | None) -> dict:
    from intelligence.document_classifier import classify

    c = classify("", part["filename"], "", message.get("subject", ""))
    return {
        "source": "gmail",
        "content_hash": content_hash,
        "store": store_name,
        "bucket": bucket,
        "object_key": object_key,
        "size_bytes": len(data),
        "mime_type": part.get("mimeType") or "application/octet-stream",
        "original_filename": clean_filename(part["filename"]),
        "mailbox": MAILBOX,
        "gmail_message_id": message["id"],
        "gmail_thread_id": message.get("threadId"),
        "gmail_attachment_part": part.get("partId") or part.get("attachmentId"),
        "sender": message.get("from"),
        "recipients": message.get("to", []),
        "subject": message.get("subject"),
        "received_at": message.get("date"),
        "proposed_doc_type": decision.doc_type,
        "proposed_metadata": {k: v for k, v in {
            "client": c.client, "country": c.country, "sectors": c.sectors, "tender_reference": c.tender_reference,
            "document_date": (message.get("date") or "")[:10] or None,
            "restricted": decision.restricted or None,
            "version_state": "draft" if "DRAFT" in message.get("labels", []) else "sent",
            "gmail_labels": message.get("labels") or None,
            "zip_member_of": part.get("zip_member_of"),
        }.items() if v},
        "classification_reason": decision.reason,
        "extracted_text": None if decision.restricted else extracted_text,
    }


# ── Gmail API (read-only) ──────────────────────────────────────────────────

class Gmail:
    API = "https://gmail.googleapis.com/gmail/v1/users/me"

    def __init__(self, http=None):
        import httpx
        self.http = http or httpx.Client(timeout=60)
        self._token = None

    def _auth(self) -> dict:
        if not self._token:
            r = self.http.post("https://oauth2.googleapis.com/token", data={
                "client_id": os.environ["GMAIL_INGEST_CLIENT_ID"],
                "client_secret": os.environ["GMAIL_INGEST_CLIENT_SECRET"],
                "refresh_token": os.environ["GMAIL_INGEST_REFRESH_TOKEN"],
                "grant_type": "refresh_token"})
            r.raise_for_status()
            self._token = r.json()["access_token"]
        return {"Authorization": f"Bearer {self._token}"}

    def _get(self, path: str, **params) -> dict:
        r = self.http.get(f"{self.API}/{path}", params=params, headers=self._auth())
        r.raise_for_status()
        return r.json()

    def message_ids(self, query: str, after: datetime | None, limit: int) -> Iterator[str]:
        q = query + (f" after:{int(after.timestamp())}" if after else "")
        token, seen = None, 0
        while seen < limit:
            page = self._get("messages", q=q, maxResults=min(100, limit - seen), **({"pageToken": token} if token else {}))
            for m in page.get("messages", []):
                seen += 1
                yield m["id"]
            token = page.get("nextPageToken")
            if not token:
                return

    def message(self, message_id: str) -> dict:
        raw = self._get(f"messages/{message_id}", format="full")
        headers = {h["name"].lower(): h["value"] for h in raw.get("payload", {}).get("headers", [])}
        try:
            date = parsedate_to_datetime(headers.get("date", "")).astimezone(timezone.utc).isoformat()
        except Exception:  # noqa: BLE001
            date = datetime.fromtimestamp(int(raw.get("internalDate", "0")) / 1000, timezone.utc).isoformat()
        parts, stack = [], [raw.get("payload", {})]
        while stack:
            p = stack.pop()
            stack.extend(p.get("parts", []) or [])
            if p.get("filename") and p.get("body", {}).get("attachmentId"):
                parts.append({"filename": p["filename"], "mimeType": p.get("mimeType"), "partId": p.get("partId"),
                              "attachmentId": p["body"]["attachmentId"], "size": p["body"].get("size", 0)})
        return {"id": raw["id"], "threadId": raw.get("threadId"), "historyId": raw.get("historyId"), "labels": raw.get("labelIds", []),
                "from": headers.get("from"), "to": [a for _, a in getaddresses([headers.get("to", ""), headers.get("cc", "")]) if a],
                "subject": headers.get("subject", ""), "date": date, "parts": parts}

    def attachment(self, message_id: str, attachment_id: str) -> bytes:
        data = self._get(f"messages/{message_id}/attachments/{attachment_id}")["data"]
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def expand_zip(data: bytes) -> list[tuple[str, bytes]]:
    """Members of a zip bundle, with zip-bomb limits. Folders, __MACOSX and dot-files are dropped."""
    import io
    import zipfile

    out, total = [], 0
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for info in zf.infolist()[:MAX_ZIP_MEMBERS]:
            name = info.filename
            if info.is_dir() or name.startswith("__MACOSX/") or Path(name).name.startswith("."):
                continue
            total += info.file_size
            if info.file_size > MAX_BYTES or total > MAX_ZIP_UNCOMPRESSED:
                break
            out.append((name, zf.read(info)))
    return out


def plan_message(msg: dict, sent_types_by_thread: dict[str, set[str]]) -> tuple[list[tuple[dict, Decision]], dict[str, int]]:
    """Which attachments of one message to stage, and why the rest are skipped. Pure: no downloads."""
    skipped: dict[str, int] = {}

    def skip(reason: str, n: int = 1):
        skipped[reason] = skipped.get(reason, 0) + n

    if not sender_allowed(msg.get("from")):
        skip("sender not on the allow-list", len(msg["parts"]))
        return [], skipped
    noise = message_is_noise(msg.get("from"), msg.get("subject"))
    if noise:
        skip(noise, len(msg["parts"]))
        return [], skipped
    is_draft = "DRAFT" in msg.get("labels", [])
    keep = []
    for part in msg["parts"]:
        d = decide(part["filename"], msg.get("subject", ""), part.get("mimeType") or "", part.get("size") or 0)
        if not d.accept:
            skip(d.reason)
        elif is_draft and d.doc_type != "archive" and d.doc_type in sent_types_by_thread.get(msg.get("threadId") or "", set()):
            skip("draft: a sent version exists in the thread")
        elif is_draft and d.doc_type not in ("technical_proposal", "eoi", "archive"):
            skip("draft of a type that is only kept once sent")
        else:
            keep.append((part, d))
    return keep, skipped


def run(*, apply: bool, days: int, limit: int, gmail=None, store=None, conn=None) -> dict:
    from database.object_store import from_env, object_key_for, sha256_hex

    gmail = gmail or Gmail()
    summary = {"messages": 0, "attachments": 0, "skipped": {}, "would_stage": [], "staged": {}}
    after = None
    if conn is not None:
        row = conn.execute("SELECT last_polled_at FROM ingestion_cursors WHERE mailbox = %s", (MAILBOX,)).fetchone()
        after = row["last_polled_at"] if row and row["last_polled_at"] else None
    if after is None:
        after = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=days)
    started = datetime.now(timezone.utc)
    messages = [gmail.message(mid) for mid in gmail.message_ids(GMAIL_QUERY, after, limit)]
    # Sent submissions first, so drafts in the same thread can step aside.
    sent_types: dict[str, set[str]] = {}
    for msg in messages:
        if "DRAFT" not in msg.get("labels", []):
            for part in msg["parts"]:
                d = decide(part["filename"], msg.get("subject", ""), part.get("mimeType") or "", part.get("size") or 0)
                if d.accept:
                    sent_types.setdefault(msg.get("threadId") or "", set()).add(d.doc_type)
    messages.sort(key=lambda m: ("DRAFT" in m.get("labels", []), m.get("date") or ""))

    def add_skips(extra: dict[str, int]):
        for k, v in extra.items():
            summary["skipped"][k] = summary["skipped"].get(k, 0) + v

    for msg in messages:
        summary["messages"] += 1
        summary["attachments"] += len(msg["parts"])
        keep, skipped = plan_message(msg, sent_types)
        add_skips(skipped)
        for part, d in keep:
            if not apply:
                summary["would_stage"].append({"file": part["filename"], "type": d.doc_type, "from": sender_address(msg["from"]),
                                               "date": (msg.get("date") or "")[:10], "restricted": d.restricted,
                                               "draft": "DRAFT" in msg.get("labels", [])})
                continue
            data = gmail.attachment(msg["id"], part["attachmentId"])
            items = [(part, d, data)]
            if d.doc_type == "archive":
                items = []
                for member, blob in expand_zip(data):
                    md = decide(Path(member).name, msg.get("subject", ""), "", len(blob))
                    if not md.accept or md.doc_type == "archive":
                        add_skips({f"zip member: {md.reason}": 1})
                        continue
                    items.append(({**part, "filename": Path(member).name, "partId": f"{part.get('partId')}:{member}",
                                   "mimeType": None, "zip_member_of": part["filename"]}, md, blob))
            for item_part, item_d, blob in items:
                digest = sha256_hex(blob)
                store = store or from_env()
                key = object_key_for(digest, clean_filename(item_part["filename"]))
                if not store.exists(key):
                    store.put(key, blob, item_part.get("mimeType") or "application/octet-stream")
                if sha256_hex(store.get(key)) != digest:
                    raise IOError(f"read-back mismatch for {key}")
                text = None
                if not item_d.restricted:
                    try:
                        from dashboard.data_library import extract_document_text
                        text = extract_document_text(item_part["filename"], blob) or None
                    except Exception:  # noqa: BLE001
                        text = None
                payload = stage_payload(message=msg, part=item_part, data=blob, decision=item_d, store_name=store.name,
                                        bucket=store.bucket, object_key=key, content_hash=digest, extracted_text=text)
                result = conn.execute("SELECT bd_stage_ingestion(%s::jsonb) AS r", (json.dumps(payload),)).fetchone()["r"]
                summary["staged"][result["status"]] = summary["staged"].get(result["status"], 0) + 1
                conn.commit()
    if apply and conn is not None:
        conn.execute("INSERT INTO ingestion_cursors (mailbox, last_polled_at) VALUES (%s, %s) "
                     "ON CONFLICT (mailbox) DO UPDATE SET last_polled_at = EXCLUDED.last_polled_at", (MAILBOX, started))
        conn.commit()
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="download accepted attachments and stage them")
    parser.add_argument("--days", type=int, default=30, help="first run look-back")
    parser.add_argument("--limit", type=int, default=200)
    args = parser.parse_args(argv)
    if not args.apply:
        print(json.dumps(run(apply=False, days=args.days, limit=args.limit), indent=2))
        return 0
    from database import bd_db
    with bd_db.connect(env=DB_URL_ENV) as conn:
        print(json.dumps(run(apply=True, days=args.days, limit=args.limit, conn=conn), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
