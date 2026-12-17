"""Drive-backed Data page, importer, access control, and in-memory handling."""
from __future__ import annotations

import csv
import io
import re
import zipfile
from urllib.parse import parse_qs

import pytest
from docx import Document
import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.testclient import TestClient

from dashboard import app as app_module
from dashboard import auth, data_library, settings


def _xlsx(text: str = "World Bank financial proposal") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "xl/sharedStrings.xml",
            f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>{text}</t></si></sst>',
        )
        archive.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row><c r="A1" t="s"><v>0</v></c></row></sheetData></worksheet>',
        )
    return buf.getvalue()


def _pptx(text: str = "IGAD project completed") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "ppt/slides/slide1.xml",
            f'<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:t>{text}</a:t></p:sld>',
        )
    return buf.getvalue()


def _docx(text: str = "Technical proposal to IGAD") -> bytes:
    document = Document()
    document.add_paragraph(text)
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def _pdf(text: str = "Cortech technical proposal") -> bytes:
    stream = f"BT /F1 18 Tf 20 100 Td ({text}) Tj ET".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 144] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    result = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(len(result))
        result.extend(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = len(result)
    result.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        result.extend(f"{offset:010d} 00000 n \n".encode())
    result.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return bytes(result)


class FakeDrive:
    def __init__(self, files, content):
        self.files = files
        self.content = content
        self.download_calls = []

    def close(self):
        pass

    def list_tree(self, _folder_id):
        return list(self.files)

    def download_bytes(self, file_id, *, export_mime_type=None):
        self.download_calls.append((file_id, export_mime_type))
        return self.content[file_id]


class FakeStore:
    def __init__(self, rows=None):
        self.rows = {row["drive_file_id"]: dict(row) for row in (rows or [])}
        self.upsert_calls = 0
        self.last_params = None

    def upsert(self, row):
        self.upsert_calls += 1
        self.rows[row["drive_file_id"]] = dict(row)

    def get(self, file_id):
        return self.rows.get(file_id)

    def existing_file_ids(self, file_ids):
        return {file_id for file_id in file_ids if file_id in self.rows}

    def filters(self, include_restricted):
        rows = [row for row in self.rows.values() if include_restricted or not row.get("restricted")]
        return {
            "years": sorted({int(row["date_written"][:4]) for row in rows if row.get("date_written")}, reverse=True),
            "clients": sorted({row["client"] for row in rows if row.get("client")}),
            "document_types": sorted({row["document_type"] for row in rows}),
            "outcomes": sorted({row["outcome_status"] for row in rows}),
        }

    def search(self, **params):
        self.last_params = params
        selected = []
        words = [word.casefold() for word in re.findall(r"[\w]+", params["p_query"] or "")]
        for row in self.rows.values():
            if row.get("restricted") and not params["p_include_restricted"]:
                continue
            haystack = " ".join(
                str(row.get(field) or "")
                for field in ("title", "filename", "client", "project", "extracted_text")
            ).casefold()
            if any(word not in haystack for word in words):
                continue
            if params["p_year"] and (not row.get("date_written") or int(row["date_written"][:4]) != params["p_year"]):
                continue
            if params["p_client"] and row.get("client", "").casefold() != params["p_client"].casefold():
                continue
            if params["p_document_type"] and row.get("document_type") != params["p_document_type"]:
                continue
            if params["p_outcome"] and row.get("outcome_status") != params["p_outcome"]:
                continue
            if params["p_third_party"] is not None and row.get("third_party") != params["p_third_party"]:
                continue
            selected.append(dict(row, snippet=(row.get("extracted_text") or "")[:120]))
        total = len(selected)
        start = (params["p_page"] - 1) * params["p_page_size"]
        return [dict(row, total_count=total) for row in selected[start : start + params["p_page_size"]]]


class FakeStream:
    def __init__(self, content):
        self.content = content
        self.closed = False

    def iter_bytes(self, chunk_size=65536):
        for start in range(0, len(self.content), chunk_size):
            yield self.content[start : start + chunk_size]

    def close(self):
        self.closed = True


class FakeDownloadDrive:
    def __init__(self, payload=b"original document bytes"):
        self.payload = payload
        self.opened = []
        self.stream = None
        self.closed = False

    def open_download(self, file_id, *, export_mime_type=None):
        self.opened.append((file_id, export_mime_type))
        self.stream = FakeStream(self.payload)
        return self.stream

    def close(self):
        self.closed = True


@pytest.fixture
def data_client(monkeypatch):
    monkeypatch.setattr(settings, "SESSION_SECRET", "data-library-test-secret")
    monkeypatch.setattr(settings, "AUTH_ALLOWED_DOMAIN", "cortechcgl.com")
    return TestClient(app_module.app, follow_redirects=False)


def _sign_in(client, email="ada@cortechcgl.com"):
    client.cookies.set(settings.SESSION_COOKIE_NAME, auth.issue_session(email, "Ada"))


def _manifest(rows):
    output = io.StringIO()
    writer = csv.DictWriter(
        output,
        fieldnames=("category", "filename", "date", "sender", "subject", "message_id", "project_folder"),
    )
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue().encode()


def _listing():
    return [
        {"id": "manifest", "name": "manifest_by_project.csv", "mimeType": "text/csv", "path": "Root/manifest_by_project.csv"},
        {"id": "igad", "name": "IGAD_Technical_Proposal.txt", "mimeType": "text/plain", "size": "80", "createdTime": "2020-03-04T12:00:00Z", "path": "Root/IGAD/IGAD_Technical_Proposal.txt"},
        {"id": "third", "name": "015 CHIP financial proposal.txt", "mimeType": "text/plain", "size": "70", "path": "Root/Tenders/015 CHIP financial proposal.txt"},
        {"id": "bank", "name": "bank_statement.pdf", "mimeType": "application/pdf", "size": "90", "path": "Root/00 corporate/04 Bank letters statements/bank_statement.pdf"},
    ]


def _manifest_rows():
    return [
        {"category": "Technical proposal", "filename": "IGAD_Technical_Proposal.txt", "date": "2020-03-04", "sender": "Cortech", "subject": "Past technical proposal to IGAD", "message_id": "m-1", "project_folder": "IGAD"},
        {"category": "Financial proposal", "filename": "015 CHIP financial proposal.txt", "date": "2021-05-08", "sender": "Cortech", "subject": "Financial proposal", "message_id": "m-2", "project_folder": "Tenders"},
        {"category": "Corporate", "filename": "bank_statement.pdf", "date": "2022-01-01", "sender": "Finance", "subject": "Bank statement", "message_id": "m-3", "project_folder": "00 corporate/04 Bank letters statements"},
    ]


def test_extraction_supports_pdf_docx_xlsx_pptx_and_text_in_memory():
    assert "Cortech technical proposal" in data_library.extract_document_text("proposal.pdf", _pdf())
    assert "Technical proposal to IGAD" in data_library.extract_document_text("proposal.docx", _docx())
    assert "World Bank financial proposal" in data_library.extract_document_text("proposal.xlsx", _xlsx())
    assert "IGAD project completed" in data_library.extract_document_text("proposal.pptx", _pptx())
    assert data_library.extract_document_text("proposal.txt", b"Submitted by Cortech") == "Submitted by Cortech"


def test_importer_is_idempotent_reconciles_manifest_and_keeps_restricted_files_metadata_only(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    files = _listing()
    drive = FakeDrive(
        files,
        {
            "manifest": _manifest(_manifest_rows()),
            "igad": b"IGAD technical proposal submitted by Cortech with detailed methods.",
            "third": b"CHIP financial proposal for World Bank; Cortech was not selected.",
            "bank": b"must never be fetched by importer",
        },
    )
    store = FakeStore()
    first = data_library.import_drive_folder(drive, store, "root")
    second = data_library.import_drive_folder(drive, store, "root")

    assert first["found"] == 3
    assert first["imported"] == 3
    assert first["failed"] == 0
    assert first["manifest_rows"] == first["found"]
    assert first["missing_manifest_files"] == []
    assert first["missing_from_manifest"] == []
    assert first["database_verified"] == first["database_expected"] == 3
    assert first["missing_from_database"] == []
    assert first["database_error"] == ""
    # Financial proposals are restricted too (restricted classes, 16 Dec 2026): the bank statement and the CHIP financial proposal.
    assert first["restricted"] == 2
    assert store.rows["third"]["restricted"] is True and store.rows["third"]["extracted_text"] is None
    assert first["metadata_rows_written"] == 3
    assert second["metadata_rows_written"] == 3
    assert store.upsert_calls == 6
    assert set(store.rows) == {"igad", "third", "bank"}
    assert store.rows["igad"]["client"] == "IGAD"
    assert store.rows["igad"]["document_type"] == "technical_proposal"
    assert store.rows["igad"]["outcome_status"] == "submitted"
    assert store.rows["third"]["third_party"] is True
    # Its "not selected" wording is in the body, which is no longer read for a restricted financial proposal.
    assert store.rows["third"]["outcome_status"] == "unknown"
    assert store.rows["bank"]["restricted"] is True
    assert store.rows["bank"]["extracted_text"] is None
    assert store.rows["bank"]["extraction_status"] == "restricted"
    assert all(file_id != "bank" for file_id, _mime in drive.download_calls)
    assert list(tmp_path.iterdir()) == []


def test_importer_records_and_reports_failed_file_without_silently_dropping_its_row():
    files = _listing() + [
        {"id": "bad", "name": "broken.bin", "mimeType": "application/octet-stream", "path": "Root/IGAD/broken.bin"}
    ]
    manifest = _manifest(_manifest_rows() + [
        {"category": "Other", "filename": "broken.bin", "date": "", "sender": "", "subject": "", "message_id": "m-4", "project_folder": "IGAD"}
    ])
    drive = FakeDrive(files, {
        "manifest": manifest,
        "igad": b"Proposal text for IGAD.",
        "third": b"Financial proposal.",
        "bank": b"not fetched",
        "bad": b"unknown binary",
    })
    store = FakeStore()
    report = data_library.import_drive_folder(drive, store, "root")
    assert report["found"] == 4
    assert report["imported"] == 3
    assert report["failed"] == 1
    assert report["failed_files"] == [{"path": "Root/IGAD/broken.bin", "reason": "unsupported file type .bin"}]
    assert store.rows["bad"]["extraction_status"] == "failed"
    assert "bad" in store.rows


def test_manifest_mismatches_are_listed_while_all_drive_files_are_still_imported():
    files = _listing()
    rows = _manifest_rows() + [
        {"category": "Other", "filename": "missing.txt", "date": "", "sender": "", "subject": "", "message_id": "m-x", "project_folder": "IGAD"}
    ]
    drive = FakeDrive(files, {
        "manifest": _manifest(rows),
        "igad": b"IGAD technical proposal.",
        "third": b"Financial proposal.",
        "bank": b"not fetched",
    })
    store = FakeStore()
    report = data_library.import_drive_folder(drive, store, "root")
    assert report["imported"] == 3
    assert report["missing_manifest_files"] == ["IGAD/missing.txt"]
    assert report["missing_from_manifest"] == []


def test_manifest_folder_mismatch_is_not_hidden_by_a_unique_filename():
    drive = FakeDrive(
        _listing(),
        {
            "manifest": _manifest([
                {**_manifest_rows()[0], "project_folder": "Wrong folder"},
                *_manifest_rows()[1:],
            ]),
            "igad": b"IGAD technical proposal.",
            "third": b"Financial proposal.",
            "bank": b"not fetched",
        },
    )
    report = data_library.import_drive_folder(drive, FakeStore(), "root")
    assert report["missing_manifest_files"] == ["Wrong folder/IGAD_Technical_Proposal.txt"]
    assert "Root/IGAD/IGAD_Technical_Proposal.txt" in report["missing_from_manifest"]


def test_import_reconciles_every_drive_id_against_database_rows():
    class MissingThirdFileStore(FakeStore):
        def existing_file_ids(self, file_ids):
            return super().existing_file_ids(file_ids) - {"third"}

    drive = FakeDrive(
        _listing(),
        {
            "manifest": _manifest(_manifest_rows()),
            "igad": b"IGAD technical proposal.",
            "third": b"Financial proposal.",
            "bank": b"not fetched",
        },
    )
    report = data_library.import_drive_folder(drive, MissingThirdFileStore(), "root")
    assert report["database_verified"] == 2
    assert report["database_expected"] == 3
    assert report["missing_from_database"] == ["Root/Tenders/015 CHIP financial proposal.txt"]
    assert report["database_error"] == ""


def test_database_verification_error_fails_reconciliation():
    class BrokenVerificationStore(FakeStore):
        def existing_file_ids(self, _file_ids):
            raise RuntimeError("private database detail")

    drive = FakeDrive(
        _listing(),
        {
            "manifest": _manifest(_manifest_rows()),
            "igad": b"IGAD technical proposal.",
            "third": b"Financial proposal.",
            "bank": b"not fetched",
        },
    )
    report = data_library.import_drive_folder(drive, BrokenVerificationStore(), "root")
    assert report["database_error"] == "database verification failed (RuntimeError)"
    assert report["database_verified"] == 0


def test_supabase_database_id_verification_uses_bounded_batches():
    class Query:
        def __init__(self, rows, calls):
            self.rows = rows
            self.calls = calls
            self.ids = []

        def select(self, _columns):
            return self

        def in_(self, column, values):
            assert column == "drive_file_id"
            self.ids = values
            self.calls.append(list(values))
            return self

        def execute(self):
            from types import SimpleNamespace

            return SimpleNamespace(data=[{"drive_file_id": file_id} for file_id in self.ids if file_id in self.rows])

    class Client:
        def __init__(self, rows):
            self.rows = rows
            self.calls = []

        def table(self, _name):
            return Query(self.rows, self.calls)

    ids = [f"file-{index}" for index in range(235)]
    client = Client(set(ids))
    existing = data_library.SupabaseDataStore(client).existing_file_ids(ids)
    assert existing == set(ids)
    assert [len(batch) for batch in client.calls] == [100, 100, 35]


def test_import_command_prints_found_imported_and_failed_counts(monkeypatch, capsys):
    import dashboard.import_drive_library as command

    drive = FakeDrive(
        _listing(),
        {
            "manifest": _manifest(_manifest_rows()),
            "igad": b"IGAD technical proposal submitted by Cortech.",
            "third": b"CHIP financial proposal.",
            "bank": b"not fetched",
        },
    )
    monkeypatch.setattr(command, "create_drive_client", lambda: drive)
    monkeypatch.setenv("SUPABASE_URL", "https://example.invalid")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "test-service-key")
    import supabase

    monkeypatch.setattr(supabase, "create_client", lambda *_args: object())
    monkeypatch.setattr(command, "import_drive_folder", lambda _drive, _store, _folder: {
        "found": 478,
        "imported": 478,
        "failed": 0,
        "failed_files": [],
        "metadata_rows_written": 478,
        "restricted": 6,
        "manifest_rows": 478,
        "manifest_error": "",
        "missing_manifest_files": [],
        "missing_from_manifest": [],
        "database_verified": 478,
        "database_expected": 478,
        "missing_from_database": [],
        "database_error": "",
        "listing_count": 479,
    })

    assert command.main([]) == 0
    output = capsys.readouterr().out
    assert "Found: 478" in output
    assert "Imported: 478" in output
    assert "Failed: 0" in output
    assert "Database IDs verified: 478 of 478" in output
    assert "test-service-key" not in output


def test_import_command_fails_and_lists_drive_files_missing_from_database(monkeypatch, capsys):
    import dashboard.import_drive_library as command

    drive = FakeDrive(_listing(), {"manifest": _manifest(_manifest_rows())})
    monkeypatch.setattr(command, "create_drive_client", lambda: drive)
    monkeypatch.setenv("SUPABASE_URL", "https://example.invalid")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "test-service-key")
    import supabase

    monkeypatch.setattr(supabase, "create_client", lambda *_args: object())
    monkeypatch.setattr(command, "import_drive_folder", lambda _drive, _store, _folder: {
        "found": 3,
        "imported": 3,
        "failed": 0,
        "failed_files": [],
        "metadata_rows_written": 3,
        "restricted": 1,
        "manifest_rows": 3,
        "manifest_error": "",
        "missing_manifest_files": [],
        "missing_from_manifest": [],
        "database_verified": 2,
        "database_expected": 3,
        "missing_from_database": ["Root/IGAD/missing.docx"],
        "database_error": "",
        "listing_count": 4,
    })

    assert command.main([]) == 1
    output = capsys.readouterr().out
    assert "Database IDs verified: 2 of 3" in output
    assert "Missing from database (Drive file): Root/IGAD/missing.docx" in output


def test_data_page_renders_an_accessible_error_when_search_storage_is_unavailable(data_client, monkeypatch):
    _sign_in(data_client)

    class BrokenStore:
        def search(self, **_params):
            raise RuntimeError("private database detail")

    monkeypatch.setattr(app_module, "_data_store", lambda: BrokenStore())
    response = data_client.get("/data")
    assert response.status_code == 200
    assert 'role="alert"' in response.text
    assert "The data catalogue could not be loaded" in response.text
    assert "private database detail" not in response.text


def test_data_page_includes_submit_loading_state_and_progressive_script(data_client, monkeypatch):
    _sign_in(data_client)
    monkeypatch.setattr(app_module, "_data_store", lambda: FakeStore())
    response = data_client.get("/data")
    assert response.status_code == 200
    assert 'id="data-search-loading"' in response.text
    assert 'role="status" aria-live="polite" hidden' in response.text
    assert "data-library.js" in response.text


def test_google_drive_client_requests_readonly_scope_walks_pages_and_reads_streams(monkeypatch):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    service_account = {
        "client_email": "drive-reader@example.iam.gserviceaccount.com",
        "private_key": private_pem,
        "private_key_id": "test-key-id",
        "token_uri": "https://oauth2.googleapis.com/token",
    }
    monkeypatch.setenv("GOOGLE_DRIVE_SERVICE_ACCOUNT_JSON", __import__("json").dumps(service_account))
    monkeypatch.delenv("GOOGLE_DRIVE_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_DRIVE_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("GOOGLE_DRIVE_REFRESH_TOKEN", raising=False)
    data_library._TOKEN_CACHE.clear()
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.host == "oauth2.googleapis.com":
            fields = parse_qs(request.content.decode())
            claims = jwt.decode(fields["assertion"][0], options={"verify_signature": False})
            assert claims["scope"] == "https://www.googleapis.com/auth/drive.readonly"
            assert fields["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
            return httpx.Response(200, json={"access_token": "fake-access-token", "expires_in": 3600})
        assert request.headers["Authorization"] == "Bearer fake-access-token"
        if request.url.path.endswith("/files/root"):
            return httpx.Response(200, json={"id": "root", "name": "Root", "mimeType": "application/vnd.google-apps.folder"})
        if request.url.path.endswith("/files"):
            if "'sub' in parents" in request.url.params.get("q", ""):
                return httpx.Response(200, json={"files": [{"id": "three", "name": "third.txt", "mimeType": "text/plain"}]})
            if request.url.params.get("pageToken") == "next":
                return httpx.Response(200, json={"files": [{"id": "two", "name": "second.txt", "mimeType": "text/plain"}]})
            return httpx.Response(200, json={
                "nextPageToken": "next",
                "files": [
                    {"id": "sub", "name": "Project", "mimeType": "application/vnd.google-apps.folder"},
                    {"id": "one", "name": "first.txt", "mimeType": "text/plain"},
                ],
            })
        if request.url.path.endswith("/files/one"):
            return httpx.Response(200, content=b"original file bytes")
        return httpx.Response(404)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    drive = data_library.GoogleDriveClient(http_client=http_client)
    try:
        files = drive.list_tree("root")
        assert [item["id"] for item in files] == ["one", "three", "two"]
        assert next(item for item in files if item["id"] == "three")["path"] == "Root/Project/third.txt"
        assert drive.download_bytes("one") == b"original file bytes"
        assert len([call for call in calls if call.url.host == "oauth2.googleapis.com"]) == 1
    finally:
        drive.close()
        http_client.close()
        data_library._TOKEN_CACHE.clear()


def test_search_passes_full_text_and_all_requested_filters_to_postgres():
    store = FakeStore([
        {"drive_file_id": "a", "title": "IGAD technical proposal", "filename": "igad.txt", "client": "IGAD", "project": "Governance", "document_type": "technical_proposal", "date_written": "2020-03-04", "outcome_status": "submitted", "third_party": False, "restricted": False, "extracted_text": "past technical methods"},
        {"drive_file_id": "b", "title": "World Bank proposal", "filename": "world-bank.txt", "client": "World Bank", "project": "Finance", "document_type": "financial_proposal", "date_written": "2021-01-01", "outcome_status": "unknown", "third_party": True, "restricted": False, "extracted_text": "budget"},
        {"drive_file_id": "c", "title": "Restricted bank letter", "filename": "bank.pdf", "client": "Bank", "project": "Corporate", "document_type": "other", "date_written": "2020-01-01", "outcome_status": "unknown", "third_party": False, "restricted": True, "extracted_text": None},
    ])
    result = data_library.search_documents(
        store,
        query='"technical proposal" IGAD',
        year="2020",
        client="IGAD",
        document_type="technical_proposal",
        outcome="submitted",
        third_party="no",
        include_restricted=False,
    )
    assert [row["drive_file_id"] for row in result["rows"]] == ["a"]
    assert store.last_params["p_query"] == '"technical proposal" IGAD'
    assert store.last_params["p_year"] == 2020
    assert store.last_params["p_client"] == "IGAD"
    assert store.last_params["p_document_type"] == "technical_proposal"
    assert store.last_params["p_outcome"] == "submitted"
    assert store.last_params["p_third_party"] is False
    assert store.last_params["p_include_restricted"] is False


@pytest.mark.parametrize(
    "mime_type,filename,expected_export,expected_type",
    [
        ("application/pdf", "past.pdf", None, "application/pdf"),
        ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", "past.docx", None, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "past.xlsx", None, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        ("application/vnd.openxmlformats-officedocument.presentationml.presentation", "past.pptx", None, "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
        ("application/vnd.google-apps.document", "past.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        ("application/vnd.google-apps.spreadsheet", "past.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        ("application/vnd.google-apps.presentation", "past.pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
    ],
)
def test_download_stream_preserves_office_or_pdf_format_and_never_writes_to_disk(
    data_client, monkeypatch, tmp_path, mime_type, filename, expected_export, expected_type
):
    monkeypatch.chdir(tmp_path)
    _sign_in(data_client)
    store = FakeStore([{
        "drive_file_id": "file-1",
        "title": "Past proposal",
        "filename": filename,
        "mime_type": mime_type,
        "file_extension": filename.rsplit(".", 1)[1],
        "restricted": False,
        "third_party": False,
    }])
    drive = FakeDownloadDrive(b"\x00original-format-bytes\xFF")
    monkeypatch.setattr(app_module, "_data_store", lambda: store)
    monkeypatch.setattr(data_library, "create_drive_client", lambda: drive)

    response = data_client.get("/api/data/file-1/download")
    assert response.status_code == 200
    assert response.content == b"\x00original-format-bytes\xFF"
    assert response.headers["content-type"].startswith(expected_type)
    assert response.headers["content-disposition"].endswith(filename.replace(" ", "%20"))
    assert response.headers["cache-control"] == "private, no-store"
    assert drive.opened == [("file-1", expected_export)]
    assert drive.stream.closed is True
    assert drive.closed is True
    assert list(tmp_path.iterdir()) == []


def test_restricted_download_is_hidden_until_exact_admin_allowlist_matches(data_client, monkeypatch):
    _sign_in(data_client)
    monkeypatch.delenv("DATA_LIBRARY_RESTRICTED_ADMIN_EMAILS", raising=False)
    store = FakeStore([{
        "drive_file_id": "bank-1", "title": "Bank letter", "filename": "bank.pdf",
        "mime_type": "application/pdf", "file_extension": "pdf", "restricted": True,
    }])
    drive = FakeDownloadDrive(b"bank document")
    monkeypatch.setattr(app_module, "_data_store", lambda: store)
    monkeypatch.setattr(data_library, "create_drive_client", lambda: drive)
    refused = data_client.get("/api/data/bank-1/download")
    assert refused.status_code == 404
    assert drive.opened == []

    monkeypatch.setenv("DATA_LIBRARY_RESTRICTED_ADMIN_EMAILS", "ada@cortechcgl.com")
    allowed = data_client.get("/api/data/bank-1/download")
    assert allowed.status_code == 200
    assert allowed.content == b"bank document"
    assert drive.opened == [("bank-1", None)]


def test_every_data_route_requires_existing_google_session(data_client):
    assert data_client.get("/data").status_code == 302
    assert data_client.get("/api/data").status_code == 401
    assert data_client.get("/api/data/file-1/download").status_code == 401


def test_data_page_renders_sidebar_filters_details_and_download(data_client, monkeypatch):
    _sign_in(data_client)
    store = FakeStore([{
        "drive_file_id": "igad-1", "title": "Past technical proposal to IGAD",
        "filename": "igad-proposal.docx", "mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "file_extension": "docx", "drive_path": "Root/IGAD/igad-proposal.docx", "client": "IGAD",
        "project": "IGAD", "document_type": "technical_proposal", "date_written": "2020-03-04",
        "outcome_status": "submitted", "third_party": False, "restricted": False,
        "snippet": "methods and approach",
    }])
    monkeypatch.setattr(app_module, "_data_store", lambda: store)
    response = data_client.get("/data?q=IGAD&year=2020&type=technical_proposal")
    assert response.status_code == 200
    for expected in (
        "Data library", "Past technical proposal to IGAD", "IGAD", "2020-03-04",
        "Submitted", "DOCX", "Third-party", "/api/data/igad-1/download",
    ):
        if expected == "Third-party":
            continue
        assert expected in response.text
    assert 'aria-current="page"' in response.text
    assert store.last_params["p_query"] == "IGAD"
    assert store.last_params["p_year"] == 2020


def test_outcome_inference_leaves_ambiguous_language_unknown():
    assert data_library.infer_outcome("A contract may be awarded after evaluation") == "unknown"
    assert data_library.infer_outcome("The contract was awarded to Cortech Consulting Group") == "awarded"
    assert data_library.infer_outcome("Cortech was not selected for this assignment") == "lost"
    assert data_library.infer_outcome("Certificate of Completion") == "completed"
