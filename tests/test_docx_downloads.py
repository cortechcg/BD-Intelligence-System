"""Drafts download as Word (.docx) only — technical proposals and EOIs.

2026-12-12: Sharahbil asked that every drafted document be downloadable in
Word, never Markdown. The .docx is rendered on the fly from the stored
checkpoint sections, so older drafts stored only as Markdown text still
download as Word, and the legacy /draft link now serves the same .docx.
"""
from __future__ import annotations

import io
from pathlib import Path

import pytest
from docx import Document
from starlette.testclient import TestClient

from dashboard import app as app_module
from dashboard import auth, queries, settings
from tests.test_dashboard_views import _detail, _render_detail, env  # noqa: F401  (fixture)

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
TEMPLATES = Path("dashboard/templates")

TP_SECTIONS = {
    "executive_summary": "Cortech will deliver the **final evaluation** on time.",
    "methodology": "## Approach\n\n- Mixed methods\n- Key informant interviews\n\n| Phase | Weeks |\n| --- | --- |\n| Inception | 2 |",
}
EOI_SECTIONS = {
    "submission_type": "EOI",
    "executive_summary": "Cortech expresses its interest in the third-party monitoring assignment.",
}


@pytest.fixture
def signed_in(monkeypatch):
    monkeypatch.setattr(settings, "SESSION_SECRET", "docx-test-secret")
    monkeypatch.setattr(settings, "AUTH_ALLOWED_DOMAIN", "cortechconsultinggroup.com")
    client = TestClient(app_module.app, follow_redirects=False)
    client.cookies.set(settings.SESSION_COOKIE_NAME, auth.issue_session("staff@cortechconsultinggroup.com"))
    return client


def _store(monkeypatch, sections, versions=None):
    checkpoint = {"analysis": {"opportunity": {"title": "Final evaluation", "client": "UNICEF"}}}
    if versions is not None:
        checkpoint["proposal_versions"] = versions
    monkeypatch.setattr(queries, "draft_sections", lambda url: dict(sections) if sections else {})
    monkeypatch.setattr(queries, "_checkpoint", lambda url: checkpoint)


def _word_text(response) -> str:
    doc = Document(io.BytesIO(response.content))
    parts = [p.text for p in doc.paragraphs]
    for table in doc.tables:
        parts += [cell.text for row in table.rows for cell in row.cells]
    return "\n".join(parts)


def _assert_is_word(response, name="cortech-draft.docx"):
    assert response.status_code == 200
    assert response.headers["content-type"] == DOCX
    assert response.headers["content-disposition"] == f'attachment; filename="{name}"'
    assert response.content[:2] == b"PK"
    assert "markdown" not in response.headers["content-type"]


def test_technical_proposal_downloads_as_word(signed_in, monkeypatch):
    _store(monkeypatch, TP_SECTIONS)
    r = signed_in.get("/draft/docx?url=https://example.org/tor")
    _assert_is_word(r)
    text = _word_text(r)
    assert "Technical Proposal" in text
    assert "final evaluation" in text


def test_eoi_downloads_as_word(signed_in, monkeypatch):
    _store(monkeypatch, EOI_SECTIONS)
    r = signed_in.get("/draft/docx?url=https://example.org/eoi")
    _assert_is_word(r)
    text = _word_text(r)
    assert "Expression of Interest" in text
    assert "third-party monitoring" in text


def test_legacy_draft_link_serves_word_not_markdown(signed_in, monkeypatch):
    _store(monkeypatch, TP_SECTIONS)
    r = signed_in.get("/draft?url=https://example.org/tor")
    _assert_is_word(r)
    assert not r.headers["content-disposition"].endswith('.md"')


def test_legacy_eoi_link_serves_word(signed_in, monkeypatch):
    _store(monkeypatch, EOI_SECTIONS)
    r = signed_in.get("/draft?url=https://example.org/eoi")
    _assert_is_word(r)
    assert "Expression of Interest" in _word_text(r)


def test_a_markdown_format_request_still_gets_word(signed_in, monkeypatch):
    _store(monkeypatch, TP_SECTIONS)
    r = signed_in.get("/draft?url=https://example.org/tor&format=md")
    _assert_is_word(r)


def test_markdown_only_draft_is_rendered_to_word_on_the_fly(signed_in, monkeypatch):
    _store(monkeypatch, TP_SECTIONS)
    r = signed_in.get("/draft/docx?url=https://example.org/tor")
    _assert_is_word(r)
    text = _word_text(r)
    assert "Mixed methods" in text and "Key informant interviews" in text
    assert "Inception" in text
    assert "## Approach" not in text and "**final evaluation**" not in text


def test_a_preserved_prior_version_downloads_as_word(signed_in, monkeypatch):
    _store(monkeypatch, TP_SECTIONS, versions=[{"number": 2, "sections": EOI_SECTIONS}])
    for path in ("/draft/docx", "/draft"):
        r = signed_in.get(f"{path}?url=https://example.org/tor&version=2")
        _assert_is_word(r, name="cortech-draft-v2.docx")
        assert "Expression of Interest" in _word_text(r)


def test_a_missing_draft_is_404_on_both_routes(signed_in, monkeypatch):
    _store(monkeypatch, {})
    for path in ("/draft", "/draft/docx"):
        r = signed_in.get(f"{path}?url=https://example.org/none")
        assert r.status_code == 404
        assert "markdown" not in r.headers.get("content-type", "")


def test_no_template_offers_a_markdown_download():
    for template in TEMPLATES.rglob("*.html"):
        source = template.read_text(encoding="utf-8")
        assert "Download draft (.md)" not in source, template
        assert "Download Markdown" not in source, template
        assert "{{ url_draft }}?" not in source, template
        assert 'href="/draft?' not in source, template


def test_draft_download_buttons_point_at_word():
    for name in ("detail.html", "job.html"):
        source = (TEMPLATES / name).read_text(encoding="utf-8")
        assert "/draft/docx?url=" in source, name
        assert "Download draft (Word .docx)" in source, name


def test_drafted_detail_page_offers_only_the_word_download(env):  # noqa: F811
    detail = _detail("completed", "", stage="drafted")
    detail["has_draft"] = True
    detail["section_keys"] = ["executive_summary", "methodology"]
    detail["proposal_versions"] = [{"number": 1, "reason": "regenerated", "created_at": "2026-12-01"}]
    html = _render_detail(env, detail)
    assert "/draft/docx?url=" in html
    assert "Download draft (Word .docx)" in html
    assert "Download Word (.docx)" in html
    assert ".md)" not in html and "Download Markdown" not in html
    assert 'href="/draft?' not in html


def test_the_dashboard_context_links_drafts_to_word():
    source = Path("dashboard/app.py").read_text(encoding="utf-8")
    assert '"url_draft": "/draft/docx"' in source
    assert "text/markdown" not in source
