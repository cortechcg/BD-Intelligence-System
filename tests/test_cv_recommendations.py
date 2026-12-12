"""Per-role CV recommendations from the consultant library.

2026-12-12: drafts named roles only ("Data Analyst", "Health Expert"). The
matcher's pick lived in checkpoint.matched_team_result, the .docx had no team
table and the dashboard panel read a shape the matcher never produced. Now
every required role gets a ranked shortlist of real CVs, with reasons taken
only from the stored CV record, in the .docx (TP and EOI) and on the
review page. Everything fails soft when the library is empty or down.
"""
from __future__ import annotations

import io

import pytest
from docx import Document
from starlette.testclient import TestClient

import intelligence.cv_recommendations as cv
from intelligence.cv_recommendations import load_cv_library as real_load_cv_library
from dashboard import app as app_module
from dashboard import auth, queries, settings
from reporting.docx_builder import build_proposal_docx
from tests.test_dashboard_views import _detail, _render_detail, env  # noqa: F401  (fixture)


def _person(cid, name, title, years=None, sectors=(), countries=(), languages=(), skills="", seniority="", avail=None, based=""):
    return {
        "id": cid, "full_name": name, "role_title": title, "years_experience": years,
        "seniority_level": seniority, "based_in": based, "thematic_expertise": list(sectors),
        "geographic_experience": list(countries), "languages": list(languages), "tools": [],
        "key_skills": skills, "availability_status": avail, "availability_percentage": None,
        "education": "", "key_assignments": "", "cv_text": "",
    }


LIBRARY = [
    _person("c1", "Amina Yusuf", "Public Health Specialist", 12, ["health", "nutrition"], ["Somalia", "Kenya"],
            ["Somali", "English"], "community health, epidemiology", "Senior", "Available", "Mogadishu"),
    _person("c2", "Brian Otieno", "Data Analyst", 6, ["evaluation"], ["Kenya"], ["English", "Kiswahili"],
            "Python, Stata, survey data analysis, GIS", "Mid", "Available", "Nairobi"),
    _person("c3", "Carlos Mendes", "Health Economist", 4, ["health financing"], ["Mozambique"], ["Portuguese"],
            "costing", "Junior", "Busy", "Maputo"),
    _person("c4", "Dahir Ali", "Monitoring and Evaluation Team Leader", 15, ["evaluation", "health"], ["Somalia"],
            ["Somali", "English"], "mixed methods, team leadership", "Lead", "Partially", "Hargeisa"),
]
DOCS = [{"id": "doc-1", "consultant_id": "c1", "original_filename": "Amina_Yusuf_CV.pdf"}]

ROLES = [
    {"role": "Team Leader", "level": "Lead", "years_experience_minimum": 10,
     "required_skills": ["evaluation", "mixed methods"], "required_geographic_experience": ["Somalia"]},
    {"role": "Health Specialist", "level": "Senior", "years_experience_minimum": 8,
     "required_skills": ["community health"], "required_geographic_experience": ["Somalia"],
     "required_languages": ["Somali"]},
    {"role": "Data Analyst", "level": "Mid", "years_experience_minimum": 5,
     "required_skills": ["Stata", "survey data analysis"]},
]


def _recs(matched=None, roles=ROLES, library=LIBRARY, docs=DOCS):
    return cv.build_cv_recommendations(matched or {}, roles, library, docs)


def _by_role(recs):
    return {r["role"]: r for r in recs}


# ── matching ──────────────────────────────────────────────────────────────

def test_each_required_role_gets_a_ranked_shortlist():
    recs = _by_role(_recs())
    assert set(recs) == {"Team Leader", "Health Specialist", "Data Analyst"}
    assert recs["Team Leader"]["recommended"]["name"] == "Dahir Ali"
    assert recs["Health Specialist"]["recommended"]["name"] == "Amina Yusuf"
    assert recs["Data Analyst"]["recommended"]["name"] == "Brian Otieno"
    for rec in recs.values():
        fits = [c["fit"] for c in rec["candidates"]]
        assert fits[0] >= max(fits[1:] or [0]) or rec["candidates"][0] is rec["recommended"]
        assert len(rec["candidates"]) <= cv.TOP_N


def test_role_title_alignment_outranks_a_generic_profile():
    rec = _by_role(_recs())["Data Analyst"]
    assert rec["recommended"]["name"] == "Brian Otieno"
    assert any("matches the Data Analyst role" in w for w in rec["recommended"]["why"])


def test_sector_skills_geography_and_language_raise_fit():
    rec = _by_role(_recs())["Health Specialist"]
    best = rec["recommended"]
    why = " ".join(best["why"])
    assert "community health" in why and "Somalia" in why and "Somali" in why
    others = [c for c in rec["candidates"][1:]]
    assert all(best["fit"] >= c["fit"] for c in others)


def test_years_below_minimum_is_flagged_not_hidden():
    roles = [{"role": "Health Economist", "years_experience_minimum": 10, "required_skills": ["costing"]}]
    best = _recs(roles=roles)[0]["recommended"]
    assert best["name"] == "Carlos Mendes"
    assert any("below the 10 required" in m for m in best["missing"])
    assert any("marked busy" in m for m in best["missing"])


def test_rationale_never_claims_fields_missing_from_the_cv():
    sparse = [_person("s1", "Sam Noyears", "Data Analyst", None, skills="Stata")]
    best = _recs(roles=[ROLES[2]], library=sparse)[0]["recommended"]
    assert best["name"] == "Sam Noyears"
    assert not any("years' experience" in w for w in best["why"])
    assert "years of experience not recorded" in best["missing"]


def test_cv_matcher_semantic_hits_are_kept_and_enriched_from_the_library():
    matched = {"matched_team": {"Data Analyst": {
        "consultant_name": "Brian Otieno", "airtable_consultant_id": "c2", "similarity_score": 61,
        "requirement": ROLES[2],
        "all_matches": [{"consultant_name": "Brian Otieno", "airtable_consultant_id": "c2", "similarity": 0.61,
                         "role_title": "Data Analyst", "metadata": {}}],
    }}}
    rec = _by_role(_recs(matched=matched, roles=[]))["Data Analyst"]
    best = rec["recommended"]
    assert best["name"] == "Brian Otieno" and best["similarity"] == pytest.approx(0.61)
    assert best["years_experience"] == 6 and best["based_in"] == "Nairobi"
    assert any("semantic CV match 61%" in w for w in best["why"])


def test_one_person_is_not_recommended_for_two_roles_when_an_alternative_exists():
    roles = [{"role": "Health Specialist", "required_skills": ["health"]},
             {"role": "Public Health Specialist", "required_skills": ["health"]}]
    recs = _recs(roles=roles)
    names = [r["recommended"]["name"] for r in recs if r["recommended"]]
    assert len(names) == len(set(names)) == 2


def test_placeholder_slots_become_gaps_not_candidates():
    matched = {"matched_team": {"GIS Specialist": {
        "consultant_name": "EXTERNAL RECRUITMENT NEEDED", "requirement": {"role": "GIS Specialist", "required_skills": ["remote sensing"]},
    }}}
    rec = cv.build_cv_recommendations(matched, [], [], [])[0]
    assert rec["gap_flagged"] is True and rec["recommended"] is None
    assert rec["candidates"] == [] and "recruit" in rec["gap_reason"]


def test_an_empty_library_fails_soft_with_role_gaps():
    recs = _recs(library=[], docs=[])
    assert [r["role"] for r in recs] == ["Team Leader", "Health Specialist", "Data Analyst"]
    assert all(r["gap_flagged"] for r in recs)
    assert cv.build_cv_recommendations(None, None, None, None) == []


def test_malformed_input_never_raises():
    assert cv.build_cv_recommendations({"matched_team": "oops"}, ["x", None], [None, 3], [None]) == []


def test_cv_file_link_comes_from_the_library_documents():
    best = _by_role(_recs())["Health Specialist"]["recommended"]
    assert best["cv"] == {"label": "Amina_Yusuf_CV.pdf", "url": "/library/doc-1/file"}
    other = _by_role(_recs())["Data Analyst"]["recommended"]
    assert other["cv"]["url"] == ""


def test_checkpoint_recommendations_survive_a_library_outage():
    def boom():
        raise RuntimeError("supabase down")
    checkpoint = {"analysis": {"team_requirements": ROLES}}
    recs = cv.recommendations_for_checkpoint(checkpoint, {}, loader=boom)
    assert len(recs) == 3 and all(r["gap_flagged"] for r in recs)


def test_stored_recommendations_are_reused_without_a_library_read():
    stored = [{"role": "Team Leader", "recommended": None, "candidates": [], "gap_flagged": True}]
    def never():
        raise AssertionError("library should not be read")
    assert cv.recommendations_for_checkpoint({}, {"cv_recommendations": stored}, loader=never) == stored


def test_checkpoint_without_roles_or_team_has_no_recommendations():
    assert cv.recommendations_for_checkpoint({"analysis": {}}, {}, loader=lambda: (LIBRARY, DOCS)) == []


def test_library_loader_fails_soft_when_supabase_errors(monkeypatch):
    import database.airtable_client as ac
    def boom(*a, **k):
        raise RuntimeError("no network")
    monkeypatch.setattr(ac, "get_all_consultants", boom)
    monkeypatch.setattr(cv, "_CACHE", {"at": 0.0, "value": ([], [])})
    assert real_load_cv_library(force=True) == ([], [])


def test_cv_documents_query_fails_soft(monkeypatch):
    import database.airtable_client as ac
    def boom():
        raise RuntimeError("no network")
    monkeypatch.setattr(ac, "_sb", boom)
    assert ac.get_cv_documents() == []


# ── .docx output ──────────────────────────────────────────────────────────

def _docx_tables(path):
    doc = Document(path)
    text = "\n".join(p.text for p in doc.paragraphs)
    cells = [[c.text for c in row.cells] for t in doc.tables for row in t.rows]
    return text, cells


def _assert_cv_table(path):
    text, rows = _docx_tables(path)
    assert "Recommended CVs by Role" in text
    header = next(r for r in rows if r[0] == "Role")
    assert header == list(build_cv_header())
    body = {r[0]: r for r in rows if r[0] in {"Team Leader", "Health Specialist", "Data Analyst"}}
    assert set(body) == {"Team Leader", "Health Specialist", "Data Analyst"}
    assert body["Health Specialist"][1].startswith("Amina Yusuf (fit ")
    assert "Somalia" in body["Health Specialist"][3]
    assert body["Health Specialist"][4] == "Amina_Yusuf_CV.pdf"
    return text, rows


def build_cv_header():
    from reporting.docx_builder import CV_TABLE_HEADERS
    return CV_TABLE_HEADERS


def test_technical_proposal_docx_has_recommended_cvs_by_role(tmp_path):
    sections = {"executive_summary": "Cortech will deliver the evaluation."}
    path = build_proposal_docx(sections, {"title": "Health evaluation"}, output_dir=str(tmp_path), cv_recommendations=_recs())
    text, _ = _assert_cv_table(path)
    assert "Technical Proposal" in text


def test_eoi_docx_has_recommended_cvs_by_role(tmp_path):
    sections = {"submission_type": "EOI", "executive_summary": "Cortech expresses interest."}
    path = build_proposal_docx(sections, {"title": "EOI health"}, output_dir=str(tmp_path), cv_recommendations=_recs())
    text, _ = _assert_cv_table(path)
    assert "Expression of Interest" in text


def test_docx_uses_recommendations_stored_with_the_draft(tmp_path):
    sections = {"executive_summary": "Text.", "cv_recommendations": _recs()}
    path = build_proposal_docx(sections, {"title": "Stored"}, output_dir=str(tmp_path))
    text, _ = _assert_cv_table(path)
    assert "Cv Recommendations" not in text


def test_docx_marks_a_gap_role(tmp_path):
    recs = _recs(library=[], docs=[])
    path = build_proposal_docx({"executive_summary": "Text."}, {"title": "Gap"}, output_dir=str(tmp_path), cv_recommendations=recs)
    _, rows = _docx_tables(path)
    assert any(r[0] == "Team Leader" and r[1] == "Gap: recruit" for r in rows)


def test_docx_without_recommendations_has_no_cv_table(tmp_path):
    path = build_proposal_docx({"executive_summary": "Text."}, {"title": "None"}, output_dir=str(tmp_path))
    text, _ = _docx_tables(path)
    assert "Recommended CVs by Role" not in text


@pytest.fixture
def signed_in(monkeypatch):
    monkeypatch.setattr(settings, "SESSION_SECRET", "cv-test-secret")
    monkeypatch.setattr(settings, "AUTH_ALLOWED_DOMAIN", "cortechconsultinggroup.com")
    client = TestClient(app_module.app, follow_redirects=False)
    client.cookies.set(settings.SESSION_COOKIE_NAME, auth.issue_session("staff@cortechconsultinggroup.com"))
    return client


@pytest.mark.parametrize("submission_type,label", [("FULL_PROPOSAL", "Technical Proposal"), ("EOI", "Expression of Interest")])
def test_dashboard_word_download_includes_cv_recommendations(signed_in, monkeypatch, submission_type, label):
    sections = {"submission_type": submission_type, "executive_summary": "Cortech will deliver."}
    checkpoint = {"analysis": {"opportunity": {"title": "Health evaluation"}, "team_requirements": ROLES}}
    monkeypatch.setattr(queries, "draft_sections", lambda url: dict(sections))
    monkeypatch.setattr(queries, "_checkpoint", lambda url: checkpoint)
    monkeypatch.setattr(cv, "load_cv_library", lambda force=False: (LIBRARY, DOCS))
    r = signed_in.get("/draft/docx?url=https://example.org/tor")
    assert r.status_code == 200
    text, rows = _assert_cv_table(io.BytesIO(r.content))
    assert label in text


# ── dashboard view ────────────────────────────────────────────────────────

def test_review_page_shows_recommended_cvs_per_role(env):  # noqa: F811
    detail = _detail("completed", "", stage="drafted")
    detail["cv_recommendations"] = _recs()
    html = _render_detail(env, detail)
    assert "Recommended CVs by role" in html
    for role, name in (("Team Leader", "Dahir Ali"), ("Health Specialist", "Amina Yusuf"), ("Data Analyst", "Brian Otieno")):
        assert role in html and f"Recommended: {name}" in html
    assert "Alternative:" in html
    assert 'href="/library/doc-1/file"' in html and "Amina_Yusuf_CV.pdf" in html
    assert "Why:" in html and "fit " in html


def test_review_page_flags_an_unfilled_role(env):  # noqa: F811
    detail = _detail("completed", "", stage="drafted")
    detail["cv_recommendations"] = _recs(library=[], docs=[])
    html = _render_detail(env, detail)
    assert "Gap · recruit" in html and "No CV in the library clears the bar" in html


def test_review_page_falls_back_to_role_names_without_recommendations(env):  # noqa: F811
    detail = _detail("completed", "", stage="drafted")
    detail["cv_recommendations"] = []
    detail["team_requirements"] = [{"role": "Team Leader"}]
    html = _render_detail(env, detail)
    assert "Recommended CVs by role" not in html and "Team Leader" in html


def test_dashboard_detail_builds_recommendations_from_the_checkpoint(monkeypatch):
    monkeypatch.setattr(cv, "load_cv_library", lambda force=False: (LIBRARY, DOCS))
    recs = queries._cv_recommendations({"analysis": {"team_requirements": ROLES}}, {})
    assert [r["recommended"]["name"] for r in recs] == ["Dahir Ali", "Amina Yusuf", "Brian Otieno"]


def test_dashboard_detail_fails_soft(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(cv, "recommendations_for_checkpoint", boom)
    assert queries._cv_recommendations({}, {}) == []


# ── pipeline stores them with the draft ───────────────────────────────────

def test_draft_stage_stores_cv_recommendations_with_the_draft():
    from intelligence.pipeline_stages import context_from_raw, run_draft_stage
    from tests.test_pipeline_stages import _analysis, _deps

    ctx = context_from_raw({"title": "Eval", "source_url": "https://example.test/eval"})
    ctx.full_text = "Terms of Reference " * 40
    analysis = _analysis()
    analysis["team_requirements"] = ROLES
    ctx.analysis = analysis
    ctx._refresh_from_analysis()
    ctx = run_draft_stage(ctx, _deps(load_cv_library=lambda: (LIBRARY, DOCS)))
    recs = ctx.proposal_sections["cv_recommendations"]
    assert [r["role"] for r in recs] == ["Team Leader", "Health Specialist", "Data Analyst"]
    assert recs[1]["recommended"]["name"] == "Amina Yusuf"


def test_draft_stage_without_a_library_loader_still_drafts():
    from intelligence.pipeline_stages import context_from_raw, run_draft_stage
    from tests.test_pipeline_stages import _analysis, _deps

    ctx = context_from_raw({"title": "Eval", "source_url": "https://example.test/eval"})
    ctx.full_text = "Terms of Reference " * 40
    ctx.analysis = _analysis()
    ctx._refresh_from_analysis()
    ctx = run_draft_stage(ctx, _deps())
    assert ctx.proposal_sections["cv_recommendations"] == []
    assert ctx.proposal_sections["cover_letter"]
