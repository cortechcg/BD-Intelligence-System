"""Security hardening: response headers, POST-only logout, CSRF key separation,
bounded upload reads, and the non-root container.

Everything runs offline against the FastAPI app with the Supabase-touching
parts stubbed, the same way tests/test_library_ui.py does.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dashboard import app as app_module
from dashboard import auth, settings
from dashboard.uploads import CHUNK_BYTES, UploadTooLarge, read_limited

ROOT = Path(__file__).resolve().parents[1]
EMAIL = "ada@cortechcgl.com"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "SESSION_SECRET", "hardening-test-secret")
    monkeypatch.setattr(settings, "AUTH_ALLOWED_DOMAIN", "cortechcgl.com")
    monkeypatch.setattr(settings, "FORCE_HTTPS", False)
    monkeypatch.delenv("AUTH_ALLOWED_EMAILS", raising=False)
    c = TestClient(app_module.app, follow_redirects=False)
    c.cookies.set(settings.SESSION_COOKIE_NAME, auth.issue_session(EMAIL, "Ada"))
    return c


def _session(client) -> dict:
    return auth.read_session(client.cookies.get(settings.SESSION_COOKIE_NAME))


# ── security headers ────────────────────────────────────────────────────────

def test_headers_on_healthz_over_plain_http_have_no_hsts(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.text == "ok"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert "strict-transport-security" not in r.headers, "HSTS must not be sent over plain http"


def test_hsts_is_sent_when_the_proxy_says_https(client):
    r = client.get("/healthz", headers={"X-Forwarded-Proto": "https"})
    assert r.headers["strict-transport-security"] == "max-age=31536000"
    assert "includesubdomains" not in r.headers["strict-transport-security"].lower()
    assert "preload" not in r.headers["strict-transport-security"].lower()


def test_hsts_is_sent_when_the_request_itself_is_https(monkeypatch):
    monkeypatch.setattr(settings, "FORCE_HTTPS", False)
    c = TestClient(app_module.app, base_url="https://bd.example.com", follow_redirects=False)
    assert "strict-transport-security" in c.get("/healthz").headers


def test_headers_also_cover_the_login_redirect_and_api_401(monkeypatch):
    monkeypatch.setattr(settings, "FORCE_HTTPS", False)
    c = TestClient(app_module.app, follow_redirects=False)  # no session cookie
    redirect = c.get("/")
    assert redirect.status_code == 302
    assert redirect.headers["x-frame-options"] == "DENY"
    assert redirect.headers["x-content-type-options"] == "nosniff"
    denied = c.get("/api/anything")
    assert denied.status_code == 401
    assert denied.headers["referrer-policy"] == "strict-origin-when-cross-origin"


def test_csp_is_still_present(client):
    assert "frame-ancestors 'none'" in client.get("/healthz").headers["content-security-policy"]


def test_https_redirect_is_off_by_default(client):
    r = client.get("/auth/login", headers={"X-Forwarded-Proto": "http"})
    assert r.status_code != 308


def test_https_redirect_when_enabled_only_for_explicit_plain_http(client, monkeypatch):
    monkeypatch.setattr(settings, "FORCE_HTTPS", True)
    redirected = client.get("/auth/login", headers={"X-Forwarded-Proto": "http"})
    assert redirected.status_code == 308
    assert redirected.headers["location"].startswith("https://")
    assert redirected.headers["location"].endswith("/auth/login")
    # No proxy header (direct/internal call) and https are never redirected.
    assert client.get("/auth/login").status_code != 308
    assert client.get("/auth/login", headers={"X-Forwarded-Proto": "https"}).status_code != 308


def test_healthz_is_never_redirected_even_with_force_https(client, monkeypatch):
    monkeypatch.setattr(settings, "FORCE_HTTPS", True)
    r = client.get("/healthz", headers={"X-Forwarded-Proto": "http"})
    assert r.status_code == 200 and r.text == "ok"


# ── logout: POST + CSRF only ────────────────────────────────────────────────

def test_logout_get_is_not_allowed(client):
    r = client.get("/auth/logout")
    assert r.status_code == 405
    assert settings.SESSION_COOKIE_NAME not in r.headers.get("set-cookie", "")


def test_logout_post_without_csrf_is_refused_and_keeps_the_session(client):
    r = client.post("/auth/logout")
    assert r.status_code == 403
    r2 = client.post("/auth/logout", data={"csrf_token": "forged"})
    assert r2.status_code == 403
    assert settings.SESSION_COOKIE_NAME not in r2.headers.get("set-cookie", "")


def test_logout_post_with_csrf_clears_the_cookie(client):
    token = auth.csrf_token(_session(client))
    r = client.post("/auth/logout", data={"csrf_token": token})
    assert r.status_code == 303
    assert r.headers["location"] == "/auth/login"
    cookie = r.headers["set-cookie"]
    assert cookie.startswith(f'{settings.SESSION_COOKIE_NAME}="";') or cookie.startswith(f"{settings.SESSION_COOKIE_NAME}=;")
    assert "Max-Age=0" in cookie


def test_logout_post_without_a_session_goes_to_login(monkeypatch):
    monkeypatch.setattr(settings, "FORCE_HTTPS", False)
    r = TestClient(app_module.app, follow_redirects=False).post("/auth/logout", data={"csrf_token": "x"})
    assert r.status_code == 302 and r.headers["location"] == "/auth/login"


def test_base_template_renders_signout_as_a_post_form_with_the_token():
    from jinja2 import Environment, FileSystemLoader

    template = (ROOT / "dashboard/templates/base.html").read_text()
    assert 'href="{{ url_logout }}"' not in template
    snippet = re.search(r"\{% if url_logout %\}<form.*?\{% endif %\}", template, re.S)
    assert snippet, "base.html must render Sign out as a form"
    out = Environment().from_string(snippet.group(0)).render(url_logout="/auth/logout", csrf_token="tok123")
    assert 'method="post"' in out and 'action="/auth/logout"' in out
    assert 'name="csrf_token" value="tok123"' in out
    assert "<button" in out


def test_rendered_page_has_the_signout_form_with_a_valid_token(client, monkeypatch):
    from dashboard import library as library_mod

    monkeypatch.setattr(app_module, "_library_client", lambda: object())
    monkeypatch.setattr(library_mod, "list_documents", lambda *a, **k: [])
    monkeypatch.setattr(library_mod, "census_rows", lambda _s: [])
    monkeypatch.setattr(library_mod, "counts", lambda _r: {
        "proposals_ready": 0, "proposals_processing": 0, "cv_consultants": 0, "cvs_ready": 0,
    })
    page = client.get("/library")
    assert page.status_code == 200
    form = re.search(r'<form method="post" action="/auth/logout"[^>]*>(.*?)</form>', page.text, re.S)
    assert form, "Sign out must be a POST form on real pages"
    token = re.search(r'name="csrf_token" value="([0-9a-f]+)"', form.group(1)).group(1)
    assert token == auth.csrf_token(_session(client))
    assert client.post("/auth/logout", data={"csrf_token": token}).status_code == 303
    assert 'href="/auth/logout"' not in page.text


def test_no_template_or_script_links_to_logout_with_get():
    for path in list((ROOT / "dashboard/templates").glob("*.html")) + list((ROOT / "dashboard/static").glob("*.js")):
        text = path.read_text()
        assert not re.search(r'href=["\'][^"\']*auth/logout', text), path.name


# ── CSRF key separation ─────────────────────────────────────────────────────

def test_csrf_key_is_derived_from_the_session_secret_by_hmac_domain_separation(monkeypatch):
    monkeypatch.setattr(settings, "SESSION_SECRET", "unit-secret")
    session = {"email": EMAIL, "iat": 1700000000}
    derived = hmac.new(b"unit-secret", b"csrf-token-key", hashlib.sha256).digest()
    expected = hmac.new(derived, f"{EMAIL}|1700000000".encode(), hashlib.sha256).hexdigest()
    assert auth.csrf_token(session) == expected


def test_csrf_token_no_longer_uses_the_raw_session_secret(monkeypatch):
    monkeypatch.setattr(settings, "SESSION_SECRET", "unit-secret")
    session = {"email": EMAIL, "iat": 1700000000}
    legacy = hmac.new(b"unit-secret", f"{EMAIL}|1700000000".encode(), hashlib.sha256).hexdigest()
    assert auth.csrf_token(session) != legacy
    assert auth.csrf_ok(session, legacy) is False
    assert auth.csrf_ok(session, auth.csrf_token(session)) is True


def test_csrf_token_depends_on_the_secret_and_stays_empty_without_one(monkeypatch):
    session = {"email": EMAIL, "iat": 1}
    monkeypatch.setattr(settings, "SESSION_SECRET", "one")
    first = auth.csrf_token(session)
    monkeypatch.setattr(settings, "SESSION_SECRET", "two")
    assert auth.csrf_token(session) != first
    monkeypatch.setattr(settings, "SESSION_SECRET", "")
    assert auth.csrf_token(session) == ""
    assert auth.csrf_ok(session, "") is False


# ── bounded upload reads ────────────────────────────────────────────────────

class _FakeUpload:
    """Counts how many bytes the handler actually pulled out of the upload."""

    def __init__(self, size: int, filename: str = "big.pdf"):
        self.filename = filename
        self._left = size
        self.bytes_read = 0
        self.reads: list[int | None] = []

    async def read(self, n: int | None = None):
        self.reads.append(n)
        take = self._left if n is None or n < 0 else min(n, self._left)
        self._left -= take
        self.bytes_read += take
        return b"x" * take


def test_read_limited_returns_a_file_at_or_under_the_cap():
    upload = _FakeUpload(2 * CHUNK_BYTES + 5)
    data = asyncio.run(read_limited(upload, 2 * CHUNK_BYTES + 5))
    assert len(data) == 2 * CHUNK_BYTES + 5
    assert all(n == CHUNK_BYTES for n in upload.reads), "every read must be a bounded chunk"


def test_read_limited_stops_early_instead_of_reading_the_whole_file():
    cap = 25 * 1024 * 1024
    upload = _FakeUpload(cap * 4)  # 100 MiB upload against a 25 MiB cap
    with pytest.raises(UploadTooLarge) as caught:
        asyncio.run(read_limited(upload, cap))
    assert caught.value.filename == "big.pdf" and caught.value.max_bytes == cap
    assert upload.bytes_read <= cap + CHUNK_BYTES, "must stop one chunk past the cap"
    assert upload.bytes_read < cap * 4
    assert None not in upload.reads and -1 not in upload.reads, "never an unbounded read()"


def test_read_limited_handles_empty_upload():
    assert asyncio.run(read_limited(_FakeUpload(0), 10)) == b""


def test_final_grade_rejects_an_oversize_file_while_streaming(client, monkeypatch):
    monkeypatch.setattr(app_module, "MAX_DOCUMENT_BYTES", 1024)
    monkeypatch.setattr(app_module.queries, "opportunity_detail", lambda url: {"has_draft": True, "grading_criteria": [{"c": 1}]})
    queued = []
    import database.supabase_client as sc
    monkeypatch.setattr(sc, "queue_final_grade", lambda *a, **k: queued.append(1) or (True, ""))
    r = client.post(
        "/opportunity/final-grade",
        data={"csrf_token": auth.csrf_token(_session(client)), "source_url": "https://example.org/tor"},
        files={"final_file": ("final.txt", io.BytesIO(b"y" * 4096), "text/plain")},
    )
    assert r.status_code == 303
    assert "size+limit" in r.headers["location"] or "size%20limit" in r.headers["location"]
    assert queued == [], "an oversize file must never be queued for grading"


def test_trigger_url_rejects_an_oversize_tor_file(client, monkeypatch):
    monkeypatch.setattr(app_module, "MAX_DOCUMENT_BYTES", 1024)
    called = []
    monkeypatch.setattr(app_module, "extract_uploaded_files", lambda pairs: called.append(pairs) or {"ok": False})
    r = client.post(
        "/trigger/url",
        data={"csrf_token": auth.csrf_token(_session(client)), "url": ""},
        files={"tor_file": ("tor.txt", io.BytesIO(b"y" * 4096), "text/plain")},
    )
    assert r.status_code == 303
    assert called == [], "the oversize file must not reach text extraction"


def test_library_upload_reports_an_oversize_file_without_storing_it(client, monkeypatch):
    from dashboard import library as library_mod

    monkeypatch.setattr(app_module, "MAX_DOCUMENT_BYTES", 1024)
    monkeypatch.setattr(app_module, "_library_client", lambda: object())
    monkeypatch.setattr(app_module, "_consultant_for_upload", lambda *a, **k: ("c1", None))
    stored = []
    monkeypatch.setattr(library_mod, "store_upload", lambda *a, **k: stored.append(k) or {"ok": True})
    r = client.post(
        "/library/upload",
        data={"csrf_token": auth.csrf_token(_session(client)), "kind": "cv"},
        files={"files": ("cv.pdf", io.BytesIO(b"%PDF" + b"z" * 4096), "application/pdf")},
        headers={"Accept": "application/json"},
    )
    body = r.json()
    assert body["ok"] is False
    assert "larger than" in body["results"][0]["reason"]
    assert stored == []


def test_declared_oversize_body_is_refused_with_413_before_it_is_read(client, monkeypatch):
    limit = app_module._upload_body_limits()["/opportunity/final-grade"]
    r = client.post(
        "/opportunity/final-grade",
        content=b"",
        headers={"Content-Length": str(limit + 1), "Content-Type": "multipart/form-data; boundary=x"},
    )
    assert r.status_code == 413
    assert r.headers["x-content-type-options"] == "nosniff"


def test_a_body_at_the_limit_is_not_refused_by_the_length_check(client):
    # Declared length within the cap passes the early check (CSRF then rejects it).
    r = client.post("/opportunity/final-grade", data={"csrf_token": "bad"})
    assert r.status_code == 403


def test_no_handler_reads_an_upload_without_a_bound():
    source = (ROOT / "dashboard/app.py").read_text()
    assert not re.search(r"await\s+(?:item|upload|read_fn)\s*\.?\s*read\s*\(\s*\)", source)
    assert "await read_fn()" not in source
    assert source.count("read_limited(") >= 3


# ── non-root container ──────────────────────────────────────────────────────

def test_dockerfile_drops_root():
    lines = [l.strip() for l in (ROOT / "Dockerfile").read_text().splitlines() if l.strip() and not l.strip().startswith("#")]
    users = [l for l in lines if l.upper().startswith("USER ")]
    assert users, "the Dockerfile must set a USER"
    assert users[-1].split()[1] not in ("root", "0")
    assert lines.index(users[-1]) > max(i for i, l in enumerate(lines) if l.startswith("RUN "))
    assert lines[-1].startswith("CMD"), "CMD must remain the final instruction"
    text = "\n".join(lines)
    assert "--uid" in text and "10001" in text, "fixed UID so host volume ownership is predictable"
    assert "COPY --chown=bd:bd . ." in text
    for directory in ("data", "failed_saves", "logs", "output", "pending_proposals"):
        assert directory in text.split("mkdir -p", 1)[1].split("&&", 1)[0]
