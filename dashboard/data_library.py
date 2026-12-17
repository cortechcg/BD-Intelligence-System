"""Metadata-only Google Drive catalogue and on-demand file access.

The import path holds one document at a time in memory. Original document
bytes are never written to a local file, object store, or database. Only
metadata and a bounded text extract are persisted.
"""
from __future__ import annotations

from database import library_store

import base64
import csv
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
import io
import json
import os
from pathlib import PurePosixPath
from urllib.parse import quote
import re
import threading
import time
from typing import Any, Iterable
import zipfile
import xml.etree.ElementTree as ET

import httpx
import jwt

from config import MAX_EXTRACTED_TEXT_CHARS

DRIVE_API = "https://www.googleapis.com/drive/v3"
DRIVE_READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
DEFAULT_FOLDER_ID = "1-goVJUsYgYgYClF8zbiKfoSP6HBbrmBp"
MAX_IMPORT_FILE_BYTES = int(os.getenv("DATA_LIBRARY_MAX_FILE_BYTES") or (250 * 1024 * 1024))
MAX_UNCOMPRESSED_BYTES = int(os.getenv("DATA_LIBRARY_MAX_UNCOMPRESSED_BYTES") or (100 * 1024 * 1024))
PAGE_SIZE = 20

NATIVE_EXPORTS = {
    ("application/vnd.google-apps.document", ".docx"): (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
    ("application/vnd.google-apps.spreadsheet", ".xlsx"): (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ),
    ("application/vnd.google-apps.presentation", ".pptx"): (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ),
}
NATIVE_DEFAULT_EXTENSION = {
    "application/vnd.google-apps.document": ".docx",
    "application/vnd.google-apps.spreadsheet": ".xlsx",
    "application/vnd.google-apps.presentation": ".pptx",
}
EXTENSION_MIME = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".txt": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".rtf": "application/rtf",
    ".doc": "application/msword",
    ".xls": "application/vnd.ms-excel",
    ".ppt": "application/vnd.ms-powerpoint",
}
DOCUMENT_TYPES = (
    "technical_proposal",
    "financial_proposal",
    "contract",
    "certificate_of_completion",
    "other",
)
OUTCOMES = ("won", "lost", "submitted", "awarded", "completed", "unknown")


class DriveError(RuntimeError):
    """A Drive operation failed without exposing credentials or response bodies."""


class ExtractionError(RuntimeError):
    """A source document could not be read in memory."""


def restricted_allowlist() -> set[str]:
    raw = os.getenv("DATA_LIBRARY_RESTRICTED_ADMIN_EMAILS") or ""
    return {value.strip().lower() for value in re.split(r"[,;]", raw) if value.strip()}


def is_restricted_path(path: str) -> bool:
    """Data-driven rules shared with the BD.Cortech library (intelligence/restriction_rules.py).

    The old check only knew the folder name "00 Corporate/04 ...", so it missed
    "00 Company Corporate Documents/04 Audited Accounts and Banking" (9 files).
    """
    from intelligence.restriction_rules import is_restricted

    return is_restricted(path)


def is_third_party(filename: str, path: str = "") -> bool:
    haystack = f"{filename} {path}".casefold()
    patterns = (
        r"\b031\b.*\becs\b.*\baden\b.*\bdiis\b",
        r"\b015\b.*\bchip\b",
        r"\b008\b.*\bsomlits\b",
    )
    return any(re.search(pattern, haystack) for pattern in patterns)


def _extension(filename: str, mime_type: str = "") -> str:
    suffix = PurePosixPath(str(filename or "")).suffix.lower()
    if suffix:
        return suffix
    return NATIVE_DEFAULT_EXTENSION.get(mime_type, "")


def _safe_filename(value: str) -> str:
    # Keep a basename only; the original extension is preserved exactly.
    name = str(value or "document").replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip(" .")
    return name[:240] or "document"


def _decode_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-16", "cp1252"):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, UnicodeError):
            continue
    return data.decode("utf-8", errors="replace")


def _check_zip(data: bytes, kind: str) -> zipfile.ZipFile:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError) as exc:
        raise ExtractionError(f"invalid {kind.upper()} package") from exc
    try:
        if sum(item.file_size for item in archive.infolist()) > MAX_UNCOMPRESSED_BYTES:
            archive.close()
            raise ExtractionError(f"{kind.upper()} expands past the {MAX_UNCOMPRESSED_BYTES}-byte safety limit")
    except (zipfile.BadZipFile, OSError) as exc:
        archive.close()
        raise ExtractionError(f"invalid {kind.upper()} package") from exc
    return archive


def extract_document_text(filename: str, data: bytes) -> str:
    """Extract searchable text from supported formats without touching disk."""
    if not data:
        raise ExtractionError("empty file")
    if len(data) > MAX_IMPORT_FILE_BYTES:
        raise ExtractionError(f"file exceeds {MAX_IMPORT_FILE_BYTES}-byte in-memory import limit")
    ext = PurePosixPath(filename).suffix.lower()
    if ext == ".pdf":
        try:
            import pdfplumber

            parts: list[str] = []
            size = 0
            with pdfplumber.open(io.BytesIO(data)) as pdf:
                for page in pdf.pages:
                    extracted = page.extract_text() or ""
                    if extracted:
                        chunk = f"{extracted}"
                        parts.append(chunk[: max(0, MAX_EXTRACTED_TEXT_CHARS - size)])
                        size += len(parts[-1])
                    if size >= MAX_EXTRACTED_TEXT_CHARS:
                        break
            text = "\n".join(parts)
        except Exception as exc:
            raise ExtractionError("PDF parser could not read the file") from exc
    elif ext == ".docx":
        archive = _check_zip(data, "docx")
        if "word/document.xml" not in archive.namelist():
            archive.close()
            raise ExtractionError("DOCX package has no document body")
        archive.close()
        try:
            from docx import Document

            document = Document(io.BytesIO(data))
            parts = [paragraph.text for paragraph in document.paragraphs if paragraph.text]
            for table in document.tables:
                for row in table.rows:
                    parts.append(" | ".join(cell.text for cell in row.cells if cell.text))
            text = "\n".join(parts)
        except Exception as exc:
            raise ExtractionError("DOCX parser could not read the file") from exc
    elif ext == ".xlsx":
        archive = _check_zip(data, "xlsx")
        try:
            shared: list[str] = []
            if "xl/sharedStrings.xml" in archive.namelist():
                root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
                shared = ["".join(node.itertext()) for node in root]
            sheets = sorted(
                (name for name in archive.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", name)),
                key=lambda name: int(re.search(r"sheet(\d+)", name).group(1)),
            )
            if not sheets:
                raise ExtractionError("XLSX package has no worksheets")
            values: list[str] = []
            for sheet in sheets:
                root = ET.fromstring(archive.read(sheet))
                for cell in root.iter():
                    if not cell.tag.endswith("}c"):
                        continue
                    value = next((child.text or "" for child in cell if child.tag.endswith("}v")), "")
                    cell_type = cell.attrib.get("t")
                    if cell_type == "s" and value:
                        try:
                            value = shared[int(value)]
                        except (ValueError, IndexError):
                            value = ""
                    elif cell_type == "inlineStr":
                        value = "".join(cell.itertext())
                    if value:
                        values.append(value)
            text = "\n".join(values)
        except ExtractionError:
            raise
        except Exception as exc:
            raise ExtractionError("XLSX parser could not read the workbook") from exc
        finally:
            archive.close()
    elif ext == ".pptx":
        archive = _check_zip(data, "pptx")
        try:
            slides = sorted(
                (name for name in archive.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", name)),
                key=lambda name: int(re.search(r"slide(\d+)", name).group(1)),
            )
            if not slides:
                raise ExtractionError("PPTX package has no slides")
            values = []
            for slide in slides:
                root = ET.fromstring(archive.read(slide))
                values.extend(node.text or "" for node in root.iter() if node.tag.endswith("}t"))
            text = "\n".join(values)
        except ExtractionError:
            raise
        except Exception as exc:
            raise ExtractionError("PPTX parser could not read the presentation") from exc
        finally:
            archive.close()
    elif ext in {".txt", ".csv", ".md", ".rtf", ".html", ".htm", ".eml"}:
        text = _decode_text(data)
        if ext == ".rtf":
            text = re.sub(r"\\'[0-9a-fA-F]{2}|\\[a-zA-Z]+-?\d* ?|[{}]", " ", text)
        elif ext in {".html", ".htm"}:
            from bs4 import BeautifulSoup

            text = BeautifulSoup(text, "html.parser").get_text(" ", strip=True)
    else:
        raise ExtractionError(f"unsupported file type {ext or '(no extension)'}")
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if not text:
        raise ExtractionError("file contains no extractable text")
    return text[:MAX_EXTRACTED_TEXT_CHARS]


def _date_value(value: Any) -> str | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return parsed.date().isoformat()
    except ValueError:
        pass
    try:
        parsed = parsedate_to_datetime(raw)
        return parsed.date().isoformat()
    except (TypeError, ValueError, OverflowError):
        pass
    for pattern in ("%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(raw, pattern).date().isoformat()
        except ValueError:
            continue
    return None


def _manifest_text(data: bytes) -> list[dict[str, str]]:
    try:
        decoded = _decode_text(data)
        reader = csv.DictReader(io.StringIO(decoded))
        if not reader.fieldnames:
            raise ValueError("missing header row")
        field_names = {str(name).strip().casefold(): name for name in reader.fieldnames if name}
        if "filename" not in field_names:
            raise ValueError("missing filename column")
        rows: list[dict[str, str]] = []
        for raw in reader:
            normalized = {key: str(raw.get(source) or "").strip() for key, source in field_names.items()}
            if normalized.get("filename"):
                rows.append(normalized)
        return rows
    except Exception as exc:
        raise DriveError("manifest_by_project.csv could not be parsed") from exc


def _fold(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "").replace("\\", "/").strip().casefold())


def _basename(value: str) -> str:
    return PurePosixPath(str(value or "").replace("\\", "/")).name


def _manifest_matches(files: list[dict], manifest_rows: list[dict]) -> tuple[dict[str, dict], list[str], list[str]]:
    remaining = set(str(item.get("id") or "") for item in files)
    matches: dict[str, dict] = {}
    missing_manifest: list[str] = []
    used_rows: set[int] = set()
    indexed = {str(item.get("id") or ""): item for item in files}
    for index, row in enumerate(manifest_rows):
        wanted_name = _fold(_basename(row.get("filename", "")))
        wanted_folder = _fold(row.get("project_folder", ""))
        candidates = [
            indexed[file_id]
            for file_id in remaining
            if _fold(_basename(indexed[file_id].get("name", ""))) == wanted_name
            and (
                not wanted_folder
                or _fold(str(indexed[file_id].get("path", "")).rsplit("/", 1)[0]).endswith(wanted_folder)
                or _fold(str(indexed[file_id].get("path", "")).rsplit("/", 1)[-1]) == wanted_folder
            )
        ]
        if not candidates and not wanted_folder:
            by_name = [
                indexed[file_id]
                for file_id in remaining
                if _fold(_basename(indexed[file_id].get("name", ""))) == wanted_name
            ]
            if len(by_name) == 1:
                candidates = by_name
        if candidates:
            item = sorted(candidates, key=lambda candidate: str(candidate.get("path", "")))[0]
            file_id = str(item.get("id") or "")
            remaining.discard(file_id)
            matches[file_id] = row
            used_rows.add(index)
        else:
            missing_manifest.append(f"{row.get('project_folder', '')}/{row.get('filename', '')}".strip("/"))
    missing_from_manifest = [
        str(indexed[file_id].get("path") or indexed[file_id].get("name") or file_id)
        for file_id in sorted(remaining)
    ]
    return matches, missing_manifest, missing_from_manifest


_CLIENT_PATTERNS = (
    ("World Bank", r"\bworld bank\b|\bworldbank\b"),
    ("IGAD", r"\bigad\b|intergovernmental authority on development"),
    ("UNDP", r"\bundp\b|united nations development programme"),
    ("UNICEF", r"\bunicef\b"),
    ("UN", r"\bunited nations\b|\bun\b"),
    ("African Development Bank", r"\bafdb\b|african development bank"),
    ("FAO", r"\bfao\b|food and agriculture organization"),
    ("ILO", r"\bilo\b|international labour organization"),
    ("IOM", r"\biom\b|international organization for migration"),
    ("GIZ", r"\bgiz\b|deutsche gesellschaft"),
    ("USAID", r"\busaid\b|u\.s\. agency for international development"),
    ("EU", r"\beuropean union\b|\beu delegation\b"),
    ("Danish Refugee Council", r"\bdrc\b|danish refugee council"),
    ("Save the Children", r"save the children"),
    ("Oxfam", r"\boxfam\b"),
    ("WFP", r"\bwfp\b|world food programme"),
    ("WHO", r"world health organization|who country office|who field office"),
)


def infer_client(*values: str) -> str | None:
    text = " ".join(str(value or "") for value in values).casefold()
    for name, pattern in _CLIENT_PATTERNS:
        if re.search(pattern, text):
            return name
    return None


def infer_document_type(*values: str) -> str:
    metadata = " ".join(str(value or "") for value in values[:3]).casefold()
    body_head = str(values[3] or "").casefold()[:1500] if len(values) > 3 else ""
    text = f"{metadata} {body_head}"
    if re.search(r"certificate.{0,30}completion|completion.{0,30}certificate|certifies? (that )?.{0,30}completed", text):
        return "certificate_of_completion"
    if re.search(r"\b(financial|finance|budget)\b.{0,35}\b(proposal|offer|submission|bid)\b|\b(proposal|offer|submission|bid)\b.{0,35}\b(financial|finance|budget)\b", metadata):
        return "financial_proposal"
    if re.search(r"\b(technical proposal|technical offer|technical submission|methodology proposal)\b", metadata):
        return "technical_proposal"
    if re.search(r"\bproposal\b", metadata):
        return "technical_proposal"
    if re.search(r"\b(contract|agreement|memorandum of understanding)\b", metadata):
        return "contract"
    if re.search(r"\bfinancial proposal\b", body_head):
        return "financial_proposal"
    if re.search(r"\btechnical proposal\b", body_head):
        return "technical_proposal"
    return "other"


def infer_outcome(*values: str) -> str:
    """Conservative status extraction: only direct evidence receives a label."""
    metadata = " ".join(str(value or "") for value in values[:3]).casefold()
    body = str(values[3] or "").casefold() if len(values) > 3 else ""
    text = f"{metadata} {body}"
    if re.search(r"\b(certificate of completion|completion certificate)\b", metadata) or re.search(r"\b(certificate of completion|completion certificate)\b", body[:500]):
        return "completed"
    if re.search(r"\bcortech\b.{0,50}\b(won|wins)\b|\b(contract awarded to cortech|awarded to cortech|award(?:ed)? to cortech|cortech (consulting group )?was selected|cortech (consulting group )?is the successful bidder|successful bidder.{0,50}cortech)\b", text):
        if re.search(r"\bcortech\b.{0,50}\b(won|wins)\b", text):
            return "won"
        return "awarded"
    if re.search(r"\bcortech\b.{0,80}\b(not selected|unsuccessful|rejected|did not win|not awarded)\b|\b(cortech.{0,60})?unsuccessful bidder\b", text):
        return "lost"
    if re.search(r"\b(cortech.{0,60}(submitted|submission acknowledged|receipt of (the )?proposal)|submitted by cortech|proposal submitted by cortech)\b", text):
        return "submitted"
    return "unknown"


def _metadata_for(item: dict, manifest: dict, text: str) -> dict:
    filename = _safe_filename(manifest.get("filename") or item.get("name") or "document")
    drive_name = _safe_filename(item.get("name") or filename)
    path = str(item.get("path") or drive_name)
    project = (manifest.get("project_folder") or "").strip() or path.rsplit("/", 1)[0]
    subject = manifest.get("subject", "").strip()
    title = subject or PurePosixPath(filename).stem.replace("_", " ").strip()
    date_written = _date_value(manifest.get("date")) or _date_value(item.get("createdTime"))
    ext = _extension(filename, str(item.get("mimeType") or ""))
    client = infer_client(project, subject, filename, text)
    third_party = is_third_party(filename, path)
    restricted = is_restricted_path(path)
    metadata = {
        key: (manifest.get(key) or "")
        for key in ("category", "date", "sender", "subject", "message_id", "project_folder")
    }
    return {
        "drive_file_id": str(item.get("id") or ""),
        "title": title or drive_name,
        "filename": filename,
        "mime_type": str(item.get("mimeType") or EXTENSION_MIME.get(ext, "application/octet-stream")),
        "file_extension": ext.lstrip("."),
        "size_bytes": int(item.get("size") or 0),
        "drive_path": path,
        "client": client,
        "project": project or None,
        "document_type": infer_document_type(manifest.get("category", ""), title, filename, text[:1500]),
        "date_written": date_written,
        "outcome_status": infer_outcome(title, filename, subject, text),
        "third_party": third_party,
        "restricted": restricted,
        "extracted_text": None if restricted else text[:MAX_EXTRACTED_TEXT_CHARS],
        "extraction_status": "restricted" if restricted else "ready",
        "extraction_error": None,
        "manifest_metadata": metadata,
        "drive_created_at": item.get("createdTime"),
        "drive_modified_at": item.get("modifiedTime"),
    }


def _export_mime(item: dict, filename: str) -> str | None:
    mime = str(item.get("mimeType") or "")
    if not mime.startswith("application/vnd.google-apps."):
        return None
    ext = _extension(filename, mime)
    choices = NATIVE_EXPORTS.get((mime, ext))
    if not choices:
        raise DriveError(f"manifest filename does not specify a supported Office export format for {mime}")
    return choices[0]


@dataclass
class DriveDownload:
    response: httpx.Response
    close_callback: Any

    def iter_bytes(self, chunk_size: int = 64 * 1024) -> Iterable[bytes]:
        yield from self.response.iter_bytes(chunk_size=chunk_size)

    def close(self) -> None:
        try:
            self.response.close()
        finally:
            self.close_callback()


_TOKEN_LOCK = threading.Lock()
_TOKEN_CACHE: dict[str, tuple[str, float]] = {}


class GoogleDriveClient:
    """Small Drive v3 REST client using environment-provided credentials."""

    def __init__(self, *, http_client: httpx.Client | None = None):
        self.http = http_client or httpx.Client(timeout=90.0, follow_redirects=True)
        self._owns_client = http_client is None

    def close(self) -> None:
        if self._owns_client:
            self.http.close()

    def _service_account(self) -> dict | None:
        raw = os.getenv("GOOGLE_DRIVE_SERVICE_ACCOUNT_JSON") or ""
        if not raw:
            return None
        try:
            if raw.startswith("base64:"):
                raw = base64.b64decode(raw[7:], validate=True).decode("utf-8")
            parsed = json.loads(raw)
            if not parsed.get("client_email") or not parsed.get("private_key"):
                raise ValueError("missing client_email or private_key")
            return parsed
        except Exception as exc:
            raise DriveError("GOOGLE_DRIVE_SERVICE_ACCOUNT_JSON is not valid service-account JSON") from exc

    def _access_token(self) -> str:
        service_account = self._service_account()
        if service_account:
            token_key = "service-account:" + str(service_account.get("client_email"))
            issuer = service_account["client_email"]
            token_url = service_account.get("token_uri") or "https://oauth2.googleapis.com/token"
            key = service_account["private_key"]
            now = int(time.time())
            with _TOKEN_LOCK:
                cached = _TOKEN_CACHE.get(token_key)
                if cached and cached[1] > time.time() + 60:
                    return cached[0]
                claims = {
                    "iss": issuer,
                    "scope": DRIVE_READONLY_SCOPE,
                    "aud": token_url,
                    "iat": now,
                    "exp": now + 3600,
                }
                try:
                    assertion = jwt.encode(claims, key, algorithm="RS256", headers={"kid": service_account.get("private_key_id")} if service_account.get("private_key_id") else None)
                except Exception as exc:
                    raise DriveError("service-account key could not sign a Drive token request") from exc
                response = self.http.post(
                    token_url,
                    data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
                )
                if response.status_code >= 400:
                    raise DriveError(f"Google token endpoint rejected the service account (HTTP {response.status_code})")
                try:
                    payload = response.json()
                    token = str(payload["access_token"])
                    ttl = int(payload.get("expires_in") or 3600)
                except Exception as exc:
                    raise DriveError("Google token endpoint returned an invalid service-account response") from exc
                _TOKEN_CACHE[token_key] = (token, time.time() + ttl)
                return token

        client_id = os.getenv("GOOGLE_DRIVE_OAUTH_CLIENT_ID") or ""
        client_secret = os.getenv("GOOGLE_DRIVE_OAUTH_CLIENT_SECRET") or ""
        refresh_token = os.getenv("GOOGLE_DRIVE_REFRESH_TOKEN") or ""
        if not (client_id and client_secret and refresh_token):
            raise DriveError(
                "Drive credentials are missing; set GOOGLE_DRIVE_SERVICE_ACCOUNT_JSON or "
                "GOOGLE_DRIVE_OAUTH_CLIENT_ID, GOOGLE_DRIVE_OAUTH_CLIENT_SECRET, and "
                "GOOGLE_DRIVE_REFRESH_TOKEN"
            )
        token_key = "oauth:" + client_id
        with _TOKEN_LOCK:
            cached = _TOKEN_CACHE.get(token_key)
            if cached and cached[1] > time.time() + 60:
                return cached[0]
            response = self.http.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                },
            )
            if response.status_code >= 400:
                raise DriveError(f"Google token endpoint rejected the Drive refresh token (HTTP {response.status_code})")
            try:
                payload = response.json()
                token = str(payload["access_token"])
                ttl = int(payload.get("expires_in") or 3600)
            except Exception as exc:
                raise DriveError("Google token endpoint returned an invalid OAuth response") from exc
            _TOKEN_CACHE[token_key] = (token, time.time() + ttl)
            return token

    def _request(self, method: str, url: str, *, params: dict | None = None, stream: bool = False):
        token = self._access_token()
        try:
            request = self.http.build_request(
                method,
                url,
                params=params,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "*/*" if stream else "application/json",
                },
            )
            response = self.http.send(request, stream=stream)
        except httpx.HTTPError as exc:
            raise DriveError("Google Drive API request could not be completed") from exc
        if response.status_code >= 400:
            status = response.status_code
            response.close()
            raise DriveError(f"Google Drive API request failed (HTTP {status})")
        return response

    def _json(self, method: str, url: str, *, params: dict | None = None) -> dict:
        response = self._request(method, url, params=params)
        try:
            return response.json()
        except Exception as exc:
            raise DriveError("Google Drive API returned invalid JSON") from exc
        finally:
            response.close()

    def list_children(self, folder_id: str) -> list[dict]:
        escaped_id = str(folder_id).replace("\\", "\\\\").replace("'", "\\'")
        params = {
            "q": f"'{escaped_id}' in parents and trashed = false",
            "pageSize": 1000,
            "orderBy": "name",
            "fields": "nextPageToken,files(id,name,mimeType,size,createdTime,modifiedTime,parents,webViewLink,description,fullFileExtension)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        found: list[dict] = []
        while True:
            result = self._json("GET", f"{DRIVE_API}/files", params=params)
            found.extend(result.get("files") or [])
            token = result.get("nextPageToken")
            if not token:
                return found
            params["pageToken"] = token

    def get_file(self, file_id: str) -> dict:
        return self._json(
            "GET", f"{DRIVE_API}/files/{quote(str(file_id), safe='')}",
            params={
                "fields": "id,name,mimeType,size,createdTime,modifiedTime,parents,webViewLink,description,fullFileExtension",
                "supportsAllDrives": "true",
            },
        )

    def list_tree(self, root_id: str) -> list[dict]:
        root = self.get_file(root_id)
        if root.get("mimeType") != "application/vnd.google-apps.folder":
            raise DriveError("configured Drive root is not a folder")
        output: list[dict] = []
        seen_folders = {root_id}
        stack = [(root_id, str(root.get("name") or ""))]
        while stack:
            folder_id, parent_path = stack.pop()
            children = self.list_children(folder_id)
            for item in children:
                path = f"{parent_path}/{item.get('name') or ''}".strip("/")
                if item.get("mimeType") == "application/vnd.google-apps.folder":
                    child_id = str(item.get("id") or "")
                    if child_id and child_id not in seen_folders:
                        seen_folders.add(child_id)
                        stack.append((child_id, path))
                else:
                    output.append({**item, "path": path})
        return sorted(output, key=lambda item: str(item.get("path", "")).casefold())

    def open_download(self, file_id: str, *, export_mime_type: str | None = None) -> DriveDownload:
        if export_mime_type:
            url = f"{DRIVE_API}/files/{quote(str(file_id), safe='')}/export"
            params = {"mimeType": export_mime_type}
        else:
            url = f"{DRIVE_API}/files/{quote(str(file_id), safe='')}"
            params = {"alt": "media", "supportsAllDrives": "true"}
        response = self._request("GET", url, params=params, stream=True)
        return DriveDownload(response, lambda: None)

    def download_bytes(self, file_id: str, *, export_mime_type: str | None = None) -> bytes:
        stream = self.open_download(file_id, export_mime_type=export_mime_type)
        try:
            chunks: list[bytes] = []
            total = 0
            for chunk in stream.iter_bytes():
                total += len(chunk)
                if total > MAX_IMPORT_FILE_BYTES:
                    raise ExtractionError(f"file exceeds {MAX_IMPORT_FILE_BYTES}-byte in-memory import limit")
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            stream.close()


class SupabaseDataStore:
    def __init__(self, supabase_client):
        self.client = supabase_client

    def upsert(self, row: dict) -> None:
        library_store.table(self.client, "data_library_documents").upsert(row, on_conflict="drive_file_id").execute()

    def get(self, file_id: str) -> dict | None:
        result = (
            library_store.table(self.client, "data_library_documents")
            .select("drive_file_id,title,filename,mime_type,file_extension,restricted,third_party")
            .eq("drive_file_id", file_id)
            .limit(1)
            .execute()
        )
        rows = result.data or []
        return rows[0] if rows else None

    def existing_file_ids(self, file_ids: list[str]) -> set[str]:
        """Return persisted Drive IDs in bounded queries after an import run."""
        existing: set[str] = set()
        for start in range(0, len(file_ids), 100):
            batch = file_ids[start : start + 100]
            result = (
                library_store.table(self.client, "data_library_documents")
                .select("drive_file_id")
                .in_("drive_file_id", batch)
                .execute()
            )
            existing.update(
                str(row["drive_file_id"])
                for row in (result.data or [])
                if row.get("drive_file_id")
            )
        return existing

    def search(self, **params) -> list[dict]:
        result = library_store.rpc(self.client, "data_library_search", params).execute()
        return result.data or []

    def filters(self, include_restricted: bool) -> dict:
        result = library_store.rpc(self.client,
            "data_library_filter_options", {"p_include_restricted": include_restricted}
        ).execute()
        rows = result.data or []
        return rows[0] if rows else {}


def import_drive_folder(drive, store, folder_id: str, *, manifest_name: str = "manifest_by_project.csv") -> dict:
    """Walk, reconcile, and idempotently import every file row from one folder."""
    listing = drive.list_tree(folder_id)
    manifest_files = [
        item for item in listing
        if _fold(_basename(item.get("name", ""))) == _fold(manifest_name)
        and len(str(item.get("path") or "").split("/")) == 2
    ]
    document_files = [item for item in listing if item not in manifest_files]
    manifest_rows: list[dict] = []
    manifest_error = ""
    manifest_matches: dict[str, dict] = {}
    missing_manifest: list[str] = []
    missing_from_manifest: list[str] = []
    if len(manifest_files) != 1:
        manifest_error = f"expected one {manifest_name}; found {len(manifest_files)}"
    else:
        manifest_file = manifest_files[0]
        try:
            manifest_export = (
                "text/csv"
                if manifest_file.get("mimeType") == "application/vnd.google-apps.spreadsheet"
                else None
            )
            manifest_bytes = drive.download_bytes(
                str(manifest_file.get("id") or ""),
                export_mime_type=manifest_export,
            )
            manifest_rows = _manifest_text(manifest_bytes)
            manifest_matches, missing_manifest, missing_from_manifest = _manifest_matches(document_files, manifest_rows)
        except Exception as exc:
            manifest_error = str(exc) if isinstance(exc, DriveError) else "manifest could not be read"

    failed: list[dict[str, str]] = []
    imported = 0
    metadata_rows_written = 0
    restricted_count = 0
    for item in document_files:
        file_id = str(item.get("id") or "")
        path = str(item.get("path") or item.get("name") or file_id)
        manifest = manifest_matches.get(file_id, {})
        filename = _safe_filename(manifest.get("filename") or item.get("name") or "document")
        restricted = is_restricted_path(path)
        text = ""
        failure = ""
        if restricted:
            restricted_count += 1
        else:
            try:
                export_mime_type = _export_mime(item, filename)
                data = drive.download_bytes(file_id, export_mime_type=export_mime_type)
                text = extract_document_text(filename, data)
            except Exception as exc:
                failure = str(exc) if isinstance(exc, (DriveError, ExtractionError)) else f"{type(exc).__name__}: document processing failed"
        row = _metadata_for(item, manifest, text)
        if failure:
            row["extraction_status"] = "failed"
            row["extraction_error"] = failure[:240]
        try:
            store.upsert(row)
            metadata_rows_written += 1
            if failure:
                failed.append({"path": path, "reason": failure})
            else:
                imported += 1
        except Exception as exc:
            failed.append({"path": path, "reason": f"database upsert failed ({type(exc).__name__})"})

    expected_file_ids = sorted({str(item.get("id") or "") for item in document_files if item.get("id")})
    paths_by_id = {str(item.get("id") or ""): str(item.get("path") or item.get("name") or "") for item in document_files}
    missing_from_database: list[str] = []
    database_error = ""
    database_ids: set[str] = set()
    missing_id_files = [item for item in document_files if not item.get("id")]
    try:
        database_ids = store.existing_file_ids(expected_file_ids)
        missing_from_database = [
            paths_by_id[file_id]
            for file_id in expected_file_ids
            if file_id not in database_ids
        ]
        missing_from_database.extend(
            str(item.get("path") or item.get("name") or "file without Drive ID")
            for item in missing_id_files
        )
    except Exception as exc:
        database_error = f"database verification failed ({type(exc).__name__})"

    return {
        "found": len(document_files),
        "imported": imported,
        "failed": len(failed),
        "failed_files": failed,
        "metadata_rows_written": metadata_rows_written,
        "restricted": restricted_count,
        "manifest_rows": len(manifest_rows),
        "manifest_error": manifest_error,
        "missing_manifest_files": missing_manifest,
        "missing_from_manifest": missing_from_manifest,
        "database_verified": len(database_ids.intersection(expected_file_ids)),
        "database_expected": len(document_files),
        "missing_from_database": missing_from_database,
        "database_error": database_error,
        "listing_count": len(listing),
    }


def _query_value(value: Any) -> str:
    return str(value or "").strip()


def search_documents(store: SupabaseDataStore, *, query: str = "", year: str = "", client: str = "", document_type: str = "", outcome: str = "", third_party: str = "", page: int = 1, include_restricted: bool = False) -> dict:
    page = max(1, int(page or 1))
    try:
        selected_year = int(year) if str(year or "").isdigit() else None
    except ValueError:
        selected_year = None
    selected_third_party = True if third_party == "yes" else False if third_party == "no" else None
    params = {
        "p_query": _query_value(query),
        "p_year": selected_year,
        "p_client": _query_value(client) or None,
        "p_document_type": _query_value(document_type) or None,
        "p_outcome": _query_value(outcome) or None,
        "p_third_party": selected_third_party,
        "p_include_restricted": bool(include_restricted),
        "p_page": page,
        "p_page_size": PAGE_SIZE,
    }
    rows = store.search(**params)
    total = int(rows[0].get("total_count") or 0) if rows else 0
    if not rows and page > 1:
        count_rows = store.search(**{**params, "p_page": 1, "p_page_size": 1})
        total = int(count_rows[0].get("total_count") or 0) if count_rows else 0
    filters = store.filters(include_restricted)
    return {
        "rows": rows,
        "total": total,
        "page": page,
        "page_size": PAGE_SIZE,
        "page_count": (total + PAGE_SIZE - 1) // PAGE_SIZE,
        "filters": filters,
    }


def download_descriptor(store: SupabaseDataStore, file_id: str, email: str) -> dict | None:
    row = store.get(file_id)
    if not row:
        return None
    if row.get("restricted") and email.strip().lower() not in restricted_allowlist():
        return None
    filename = _safe_filename(row.get("filename") or "document")
    ext = _extension(filename, str(row.get("mime_type") or ""))
    mime = str(row.get("mime_type") or EXTENSION_MIME.get(ext, "application/octet-stream"))
    export_mime_type = _export_mime({"mimeType": mime}, filename)
    return {**row, "filename": filename, "file_extension": ext.lstrip("."), "download_mime_type": EXTENSION_MIME.get(ext, mime), "export_mime_type": export_mime_type}


def create_drive_client() -> GoogleDriveClient:
    # Credentials are parsed and refreshed only when the first API request runs.
    client = GoogleDriveClient()
    if not (os.getenv("GOOGLE_DRIVE_SERVICE_ACCOUNT_JSON") or (
        os.getenv("GOOGLE_DRIVE_OAUTH_CLIENT_ID") and os.getenv("GOOGLE_DRIVE_OAUTH_CLIENT_SECRET") and os.getenv("GOOGLE_DRIVE_REFRESH_TOKEN")
    )):
        client.close()
        raise DriveError("Drive credentials are not configured")
    return client
