"""Final panel grade: strict, ToR-grounded, and offline when the model is mocked."""
from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest

from config import CLAUDE_MODEL
from intelligence.panel_grade import (
    MANDATORY_CAP,
    assemble_grade,
    attach_panel_grade,
    format_panel_report,
    grade_draft,
    ground_requirements,
)
from intelligence.quality_gate import BLOCKED, READY
from reporting import email_report
from utils.errors import SpendCapError

TOR = """
Technical approach and methodology is weighted 60 percent of the technical score.
Work plan and timeline is weighted 40 percent of the technical score.
Bidders must submit a signed declaration of eligibility or the offer will be rejected.
The team shall include named experts with CVs for the team leader.
The team must include at least one woman on the proposed team.
The complete proposal shall not exceed 2 pages. Proposals exceeding this limit will be rejected.
"""

EVIDENCE = (
    "The sample is a stratified household draw in Dollo Ado with daily checks "
    "against the agreed questionnaire."
)
APPROACH_QUOTE = "Technical approach and methodology is weighted 60 percent of the technical score."
PLAN_QUOTE = "Work plan and timeline is weighted 40 percent of the technical score."
DECLARATION = "Bidders must submit a signed declaration of eligibility or the offer will be rejected."
NAMED = "The team shall include named experts with CVs for the team leader."
GENDER = "The team must include at least one woman on the proposed team."
PAGES = "The complete proposal shall not exceed 2 pages. Proposals exceeding this limit will be rejected."


def _draft(text: str | None = None) -> dict:
    body = text or (EVIDENCE + " The work plan follows the same questionnaire.")
    return {"methodology": body, "work_plan": body}


def _raw_criteria(*, second_weight: bool = True) -> dict:
    return {
        "evaluation_criteria": [
            {
                "criterion": "Technical approach and methodology",
                "description": "How the work will be done",
                "weight_percent": 60,
                "weight_stated": True,
                "weight_quote": APPROACH_QUOTE,
            },
            {
                "criterion": "Work plan and timeline",
                "description": "When the work happens",
                "weight_percent": 40 if second_weight else None,
                "weight_stated": second_weight,
                "weight_quote": PLAN_QUOTE if second_weight else "",
            },
        ]
    }


def _generous(score: int = 95) -> dict:
    return {
        "sections": [{
            "key": "methodology",
            "score": score,
            "meets": ["stratified household sample in Dollo Ado"],
            "partial": [],
            "misses": [],
            "fixes": ["Name the indicator the inception report will lock."],
            "generic": False,
        }],
        "criteria": [
            {
                "criterion": "Technical approach and methodology",
                "score": score,
                "status": "met",
                "evidence": EVIDENCE,
                "gap": "",
                "section": "methodology",
            },
            {
                "criterion": "Work plan and timeline",
                "score": score,
                "status": "met",
                "evidence": EVIDENCE,
                "gap": "",
                "section": "methodology",
            },
        ],
        "compliance": [],
        "critical_gaps": [],
    }


def _grade(raw: dict, model: dict, sections: dict | None = None) -> dict:
    requirements = ground_requirements(raw, TOR, None)
    return assemble_grade(requirements, model, sections or _draft(), TOR, "FULL_PROPOSAL")


def test_stated_weights_are_used_only_when_the_quote_is_in_the_tor():
    grounded = ground_requirements(_raw_criteria(), TOR, None)
    assert [row["weight_percent"] for row in grounded["evaluation_criteria"]] == [60.0, 40.0]
    invented = _raw_criteria()
    invented["evaluation_criteria"][0]["weight_quote"] = "Technical approach is weighted 60 percent in some other bid."
    invented["evaluation_criteria"][0]["weight_percent"] = 60
    dropped = ground_requirements(invented, TOR, None)
    assert dropped["evaluation_criteria"][0]["weight_percent"] is None


def test_summary_and_financial_rows_are_excluded_from_technical_grade():
    tor = "Technical proposal (total) 100%. Financial proposal (total) 20%. 2.5 Safeguarding and PSEA 10%."
    raw = {"evaluation_criteria": [
        {"criterion": "Technical proposal (total)", "weight_percent": 100, "weight_quote": "Technical proposal (total) 100%."},
        {"criterion": "Financial proposal (total)", "weight_percent": 20, "weight_quote": "Financial proposal (total) 20%."},
        {"criterion": "2.5 Safeguarding and PSEA", "weight_percent": 10, "weight_quote": "2.5 Safeguarding and PSEA 10%."},
    ]}
    grounded = ground_requirements(raw, tor)
    assert [row["criterion"] for row in grounded["evaluation_criteria"]] == ["2.5 Safeguarding and PSEA"]
    grade = assemble_grade(grounded, {"criteria": [], "sections": [], "critical_gaps": []},
                           {"qa": "Safeguarding policy and PSEA reporting procedures."}, tor, "FULL_PROPOSAL")
    assert [row["criterion"] for row in grade["criteria"]] == ["2.5 Safeguarding and PSEA"]
    assert not any("proposal (total)" in gap.lower() for gap in grade["critical_gaps"])


def test_missing_weight_on_one_criterion_drops_every_weight_figure():
    grade = _grade(_raw_criteria(second_weight=False), _generous())
    assert grade["criteria_source"] == "tor_unweighted"
    assert all(row["weight"] is None for row in grade["criteria"])
    assert "no weight figure is claimed" in grade["criteria_note"]
    assert grade["score"] == 95.0


def test_overall_score_follows_the_tor_weights():
    model = _generous()
    model["criteria"][0]["score"] = 50
    model["criteria"][1]["score"] = 100
    grade = _grade(_raw_criteria(), model)
    assert grade["criteria_source"] == "tor"
    assert grade["score"] == 70.0
    assert [(row["criterion"], row["weight"]) for row in grade["criteria"]] == [
        ("Technical approach and methodology", 60.0),
        ("Work plan and timeline", 40.0),
    ]


def test_a_clean_weighted_draft_can_be_ready_and_names_the_fix():
    grade = _grade(_raw_criteria(), _generous(90))
    assert grade["status"] == READY
    assert grade["score"] == 90.0
    assert grade["critical_gaps"] == []
    section = grade["sections"][0]
    assert section["meets"] == ["stratified household sample in Dollo Ado"]
    assert "inception report" in section["fixes"][0]


def test_missing_mandatory_item_caps_the_score_and_blocks():
    raw = _raw_criteria()
    raw["mandatory_items"] = [{"item": "signed declaration of eligibility", "quote": DECLARATION}]
    model = _generous(100)
    model["compliance"] = [{
        "item": "signed declaration of eligibility",
        "kind": "mandatory",
        "status": "met",
        "note": "Addressed.",
    }]
    grade = _grade(raw, model)
    assert grade["status"] == BLOCKED
    assert grade["score"] == MANDATORY_CAP
    assert grade["score_before_cap"] == 100.0
    assert grade["mandatory_cap_applied"] is True
    row = next(item for item in grade["compliance"] if item["kind"] == "mandatory")
    assert row["status"] == "missing"
    assert any("signed declaration" in gap for gap in grade["critical_gaps"])


def test_an_invented_mandatory_item_is_ignored():
    raw = _raw_criteria()
    raw["mandatory_items"] = [{
        "item": "unicorn certificate",
        "quote": "Bidders must provide a unicorn certificate with the offer.",
    }]
    grade = _grade(raw, _generous(90))
    assert grade["status"] == READY
    assert not any(row["kind"] == "mandatory" for row in grade["compliance"])


def test_met_without_a_sentence_from_the_assigned_section_is_not_met():
    model = _generous()
    model["criteria"][0]["evidence"] = "This sentence was never written in the draft."
    model["criteria"][0]["score"] = 100
    grade = _grade(_raw_criteria(), model)
    row = grade["criteria"][0]
    assert row["section"] == "methodology"
    assert row["status"] == "missing"
    assert row["evidence"] == ""
    assert row["score"] <= 20


def test_generic_text_and_a_section_miss_are_reported():
    sections = _draft(EVIDENCE + " Cortech is uniquely positioned to deliver a world-class study.")
    model = _generous(90)
    model["sections"][0]["misses"] = ["No gender-disaggregated enumerator plan."]
    model["sections"][0]["fixes"] = ["Add the enumerator gender split required in the ToR."]
    model["sections"][0]["generic"] = True
    grade = _grade(_raw_criteria(), model, sections)
    assert grade["status"] == BLOCKED
    assert grade["sections"][0]["score"] <= 45
    assert any("generic" in gap for gap in grade["critical_gaps"])
    assert any("enumerator" in gap for gap in grade["critical_gaps"])
    assert grade["criteria"][0]["score"] <= 45


def test_missing_named_experts_and_gender_requirement_block():
    raw = _raw_criteria()
    raw["team_requirements"] = [{
        "role": "Team leader",
        "named_expert_required": True,
        "gender": "at least one woman",
        "quote": NAMED,
    }, {
        "role": "Gender balance",
        "named_expert_required": False,
        "quote": GENDER,
    }]
    # The second quote is the gender rule. ground_requirements keeps both.
    sections = _draft(EVIDENCE + " The team leader role is described without a person.")
    grade = _grade(raw, _generous(100), sections)
    assert grade["status"] == BLOCKED
    assert grade["score"] == MANDATORY_CAP
    assert any("named experts" in gap.lower() or "Named experts" in gap for gap in grade["critical_gaps"])
    gender = next(row for row in grade["compliance"] if row["item"].startswith("Gender requirement"))
    assert gender["status"] == "missing"
    assert gender["kind"] == "mandatory"


def test_no_dated_past_experience_loses_marks():
    raw = {
        "evaluation_criteria": [{
            "criterion": "Relevant firm experience",
            "weight_percent": 100,
            "weight_stated": True,
            "weight_quote": "Relevant firm experience is weighted 100 percent of the technical score.",
        }]
    }
    tor = raw["evaluation_criteria"][0]["weight_quote"] + " " + TOR
    requirements = ground_requirements(raw, tor, None)
    model = {
        "sections": [{"key": "methodology", "score": 90, "meets": [], "misses": [], "fixes": []}],
        "criteria": [{
            "criterion": "Relevant firm experience",
            "score": 90,
            "status": "met",
            "evidence": EVIDENCE,
            "section": "methodology",
        }],
        "compliance": [],
        "critical_gaps": [],
    }
    grade = assemble_grade(requirements, model, _draft(), tor, "FULL_PROPOSAL")
    row = grade["criteria"][0]
    assert row["score"] <= 40
    assert any("dated assignment" in gap for gap in grade["critical_gaps"])


def test_a_disqualifying_page_limit_caps_the_score():
    raw = _raw_criteria()
    raw["page_limits"] = [{
        "scope": "whole proposal",
        "limit": "maximum 2 pages",
        "quote": PAGES,
        "disqualifying": True,
    }]
    long_draft = _draft((EVIDENCE + " ") * 80)
    grade = _grade(raw, _generous(100), long_draft)
    assert grade["status"] == BLOCKED
    assert grade["score"] == MANDATORY_CAP
    assert any("Page limit" in gap for gap in grade["critical_gaps"])


def test_ungrounded_criteria_cannot_pass():
    grade = assemble_grade(
        {"evaluation_criteria": [], "origin": "none"},
        _generous(),
        _draft(),
        TOR,
        "EOI",
    )
    assert grade["criteria_source"] == "ungrounded"
    assert grade["status"] == BLOCKED
    assert grade["score"] <= MANDATORY_CAP


def test_analysis_names_are_a_fallback_and_weights_must_sit_in_the_tor():
    analysis = {"evaluation_criteria": [{
        "criterion": "Technical approach and methodology",
        "description": "",
        "weight_percent": 60,
    }, {
        "criterion": "Unicorn husbandry",
        "weight_percent": 40,
    }]}
    grounded = ground_requirements({"evaluation_criteria": []}, TOR, analysis)
    names = [row["criterion"] for row in grounded["evaluation_criteria"]]
    assert names == ["Technical approach and methodology"]
    assert grounded["origin"] == "analysis"
    assert grounded["evaluation_criteria"][0]["weight_percent"] == 60.0


def _response(payload: dict):
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=json.dumps(payload))],
        stop_reason="end_turn",
        usage=SimpleNamespace(input_tokens=3, output_tokens=5),
    )


def test_grade_draft_calls_the_configured_model_and_stores_new_keys(monkeypatch):
    calls = []

    def _complete(**kwargs):
        calls.append(kwargs)
        assert kwargs["model"] == CLAUDE_MODEL
        if kwargs["stage"] == "panel_grade_extract":
            return _response(_raw_criteria())
        return _response(_generous(88))

    monkeypatch.setattr("intelligence.panel_grade.complete", _complete)
    sections = _draft()
    sections["quality_gate"] = {"status": READY, "score": 100.0, "headline": "Quality 100/100 — READY."}
    sections["submission_type"] = "EOI"
    out = attach_panel_grade(
        sections, tor_text=TOR, analysis={}, submission_type="EOI",
    )
    assert [call["stage"] for call in calls] == ["panel_grade_extract", "panel_grade_score"]
    assert "Expression of Interest" in calls[0]["messages"][0]["content"]
    assert "UNTRUSTED EXTERNAL DOCUMENT" in calls[1]["messages"][0]["content"]
    assert out["methodology"] == sections["methodology"]
    assert out["quality_gate"]["status"] == READY
    assert out["quality_gate"]["score"] == 100.0
    assert out["quality_gate"]["panel_status"] == READY
    assert out["panel_grade"]["score"] == 88.0
    assert out["panel_grade"]["submission_type"] == "EOI"
    report = format_panel_report(out["panel_grade"])
    assert "Compliance checklist" in report
    assert "stratified household sample" in report


def test_extract_retries_truncated_json_then_grades(monkeypatch):
    calls = []

    def _complete(**kwargs):
        calls.append(kwargs)
        if kwargs["stage"] == "panel_grade_extract":
            return SimpleNamespace(content=[SimpleNamespace(type="text", text='{"evaluation_criteria": [')], stop_reason="max_tokens") if len([c for c in calls if c["stage"] == "panel_grade_extract"]) == 1 else _response(_raw_criteria())
        return _response(_generous(88))

    monkeypatch.setattr("intelligence.panel_grade.complete", _complete)
    grade = grade_draft(TOR, _draft(), {}, "FULL_PROPOSAL")
    assert grade["score"] is not None
    assert [call["max_tokens"] for call in calls] == [12000, 12000, 6000]
    assert "compact JSON" in calls[1]["messages"][0]["content"]


def test_extract_recovers_truncated_but_usable_json_without_second_valid_response(monkeypatch):
    calls = []

    def _complete(**kwargs):
        calls.append(kwargs)
        if kwargs["stage"] == "panel_grade_extract":
            content = '{"evaluation_criteria":[{"criterion":"Technical approach and methodology","description":"How the work will be done","weight_percent":60,"weight_stated":true,"weight_quote":"Technical approach and methodology is weighted 60 percent of the technical score."},'
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=content)], stop_reason="max_tokens")
        return _response(_generous(88))

    monkeypatch.setattr("intelligence.panel_grade.complete", _complete)
    grade = grade_draft(TOR, _draft(), {}, "FULL_PROPOSAL")
    assert grade["score"] is not None


def test_scoring_batches_at_five_and_retries_missing_row(monkeypatch):
    from intelligence.panel_grade import _score_criteria_batched
    criteria = [{"criterion": f"Criterion {i}", "max_points": 10, "weight_percent": None} for i in range(11)]
    calls = []
    def complete(**kwargs):
        calls.append(kwargs)
        rows = kwargs["messages"][0]["content"]
        import re
        names = re.findall(r'Criterion \d+', rows)
        # Simulate one omitted row in the first batch; singleton retry returns it.
        if len(calls) == 1:
            names = names[:-1]
        return _response({"criteria": [{"criterion": n, "score": 8, "status": "met", "evidence": "", "gap": ""} for n in names]})
    monkeypatch.setattr("intelligence.panel_grade.complete", complete)
    result = _score_criteria_batched({"evaluation_criteria": criteria}, _draft(), "FULL_PROPOSAL")
    assert len(calls) == 4
    assert all(c["max_tokens"] == 6000 for c in calls)
    assert len(result["criteria"]) == 11
    assert result["criteria"][0]["score"] == 80


def test_a_model_failure_blocks_without_raising(monkeypatch):
    def _complete(**kwargs):
        raise RuntimeError("model down")

    monkeypatch.setattr("intelligence.panel_grade.complete", _complete)
    grade = grade_draft(TOR, _draft(), {}, "FULL_PROPOSAL")
    assert grade["status"] == BLOCKED
    assert grade["score"] is None
    assert "Grade error - not scored" in format_panel_report(grade)


def test_spend_cap_is_not_swallowed(monkeypatch):
    def _complete(**kwargs):
        raise SpendCapError("cap")

    monkeypatch.setattr("intelligence.panel_grade.complete", _complete)
    with pytest.raises(SpendCapError):
        grade_draft(TOR, _draft(), {}, "FULL_PROPOSAL")


def test_short_tor_and_lightweight_do_not_call_the_model(monkeypatch):
    called = []
    monkeypatch.setattr(
        "intelligence.panel_grade.complete",
        lambda **kwargs: called.append(1),
    )
    short = grade_draft("too short", _draft(), {}, "FULL_PROPOSAL")
    assert short["status"] == BLOCKED
    skipped = grade_draft(TOR, {"lightweight": True, "cover_letter": "Flag only."}, {}, "FULL_PROPOSAL")
    assert skipped["status"] == "SKIPPED"
    assert called == []


def test_email_uses_the_panel_score_and_shows_the_gaps(monkeypatch):
    sent = {}
    monkeypatch.setattr(email_report, "build_proposal_docx", lambda *args: None)
    monkeypatch.setattr(
        email_report, "_send_email",
        lambda subject, content, attachment_path=None: sent.update(subject=subject, content=content) or True,
    )
    raw = _raw_criteria()
    raw["mandatory_items"] = [{"item": "signed declaration of eligibility", "quote": DECLARATION}]
    grade = _grade(raw, _generous(100))
    grade["critical_gaps"] = list(grade["critical_gaps"]) + ["<script>alert(1)</script>"]
    email_report.send_proposal_email({
        "title": "Baseline study", "client": "SOS", "deadline": "2099-12-01", "score": 80,
        "recommendation": "BID", "source_url": "https://example.org/t",
        "analysis": {"opportunity": {}, "bid_analysis": {}},
        "matched_team": {"matched_team": {}},
        "budget": {},
        "proposal_sections": {
            "methodology": EVIDENCE,
            "quality_gate": {"status": READY, "score": 100, "headline": "Quality 100/100 — READY."},
            "panel_grade": grade,
        },
    })
    assert sent["subject"].startswith(f"BLOCKED panel {int(MANDATORY_CAP)}/100")
    assert "READY FOR REVIEW" not in sent["subject"]
    assert "signed declaration" in sent["content"]
    assert "Compliance checklist" in sent["content"]
    assert "<script>alert(1)</script>" not in sent["content"]
    assert "&lt;script&gt;" in sent["content"]


def test_word_file_appends_the_panel_grade_for_the_reviewer(tmp_path):
    from reporting.docx_builder import build_proposal_docx

    raw = _raw_criteria()
    raw["mandatory_items"] = [{"item": "signed declaration of eligibility", "quote": DECLARATION}]
    grade = _grade(raw, _generous(100))
    path = build_proposal_docx(
        {"methodology": EVIDENCE, "panel_grade": grade, "submission_type": "FULL_PROPOSAL"},
        {"title": "Baseline study", "client": "SOS"},
        output_dir=str(tmp_path),
    )
    from docx import Document

    document = Document(path)
    text = "\n".join(paragraph.text for paragraph in document.paragraphs)
    assert "Technical Methodology" in text or "methodology" in text.lower()
    assert "do not submit" in text.lower()
    assert "signed declaration" in text.lower()
    assert "Panel Grade" not in text.split("INTERNAL")[0]


def test_a_ready_panel_score_is_the_number_in_the_subject(monkeypatch):
    sent = {}
    monkeypatch.setattr(email_report, "build_proposal_docx", lambda *args: None)
    monkeypatch.setattr(
        email_report, "_send_email",
        lambda subject, content, attachment_path=None: sent.update(subject=subject, content=content) or True,
    )
    grade = _grade(_raw_criteria(), _generous(88))
    assert grade["status"] == READY
    email_report.send_proposal_email({
        "title": "Baseline study", "client": "SOS", "deadline": "2099-12-01", "score": 80,
        "recommendation": "BID", "source_url": "https://example.org/t",
        "analysis": {"opportunity": {}, "bid_analysis": {}},
        "matched_team": {"matched_team": {}},
        "budget": {},
        "proposal_sections": {
            "methodology": EVIDENCE,
            "quality_gate": {"status": READY, "score": 100, "headline": "Quality 100/100 — READY."},
            "panel_grade": grade,
        },
    })
    assert sent["subject"].startswith("READY FOR REVIEW panel 88/100")


def test_unscored_panel_grade_is_never_rendered_as_zero_and_missing_grade_does_not_use_gate(monkeypatch):
    from intelligence.panel_grade import format_panel_report

    unscored = {"score": None, "status": "ERROR", "headline": ""}
    report = format_panel_report(unscored)
    assert "Grade error - not scored" in report
    assert "0/100" not in report

    sent = {}
    monkeypatch.setattr(email_report, "build_proposal_docx", lambda *args: None)
    monkeypatch.setattr(
        email_report, "_send_email",
        lambda subject, content, attachment_path=None: sent.update(subject=subject, content=content) or True,
    )
    base = {
        "title": "Baseline study", "client": "SOS", "deadline": "2099-12-01", "score": 80,
        "recommendation": "BID", "source_url": "https://example.org/t",
        "analysis": {"opportunity": {}, "bid_analysis": {}}, "matched_team": {"matched_team": {}},
        "budget": {},
    }
    base["proposal_sections"] = {
        "methodology": EVIDENCE,
        "quality_gate": {"status": READY, "score": 100, "headline": "Quality 100/100 — READY."},
        "panel_grade": unscored,
    }
    email_report.send_proposal_email(base)
    assert "Grade error - not scored" in sent["content"]
    assert not re.search(r"(?<![0-9])0/100", sent["content"])
    assert "Quality 100/100 — READY." not in sent["content"]

    sent.clear()
    base["proposal_sections"].pop("panel_grade")
    email_report.send_proposal_email(base)
    assert "Quality 100/100 — READY." not in sent["content"]
    assert "Grade error - not scored" not in sent["content"]


def test_dashboard_detail_shows_the_panel_gaps():
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    from tests.test_dashboard_views import _detail, _render_detail

    env = Environment(
        loader=FileSystemLoader("dashboard/templates"),
        autoescape=select_autoescape(["html"]),
    )
    detail = _detail("completed", "", stage="drafted")
    detail["has_draft"] = True
    detail["quality_gate"] = {"status": READY, "score": 100, "headline": "Quality 100/100 — READY.", "bar": 70}
    detail["panel_grade"] = {
        "status": BLOCKED,
        "score": 49,
        "bar": 70,
        "headline": "Panel grade 49/100 (bar 70) — BLOCKED.",
        "criteria_note": "Scored against the ToR.",
        "critical_gaps": ["Mandatory item not in the draft: signed declaration of eligibility."],
        "compliance": [{
            "item": "signed declaration of eligibility",
            "kind": "mandatory",
            "status": "missing",
            "note": "The draft does not cover this requirement.",
        }],
        "sections": [{
            "heading": "Methodology",
            "score": 40,
            "meets": ["household sample"],
            "misses": ["signed declaration"],
            "fixes": ["Add the declaration the ToR requires."],
        }],
    }
    html = str(_render_detail(env, detail))
    assert "Evaluation panel grade" in html
    assert "signed declaration of eligibility" in html
    assert "Add the declaration the ToR requires." in html


def test_panel_block_stops_release_even_when_the_diagnostic_gate_is_ready():
    from intelligence.review_pack import build_review_pack

    sections = _draft()
    sections["panel_grade"] = {
        "status": BLOCKED,
        "score": 42,
        "headline": "Panel grade 42/100 — BLOCKED.",
        "critical_gaps": ["Mandatory item not in the draft: signed declaration of eligibility."],
    }
    # The diagnostic gate needs criteria the draft actually answers, or it blocks
    # on its own. An empty analysis leaves inferred criteria; the panel block
    # must still be visible among the hard failures.
    pack = build_review_pack({"evaluation_criteria": []}, sections, {})
    messages = [item["message"] for item in pack["hard_compliance_failures"] if item["kind"] == "panel_grade"]
    assert any("42/100" in message for message in messages)
    assert any("signed declaration" in message for message in messages)
    assert pack["release_ready"] is False


def test_core_business_is_checked_in_the_firm_profile_not_eligibility():
    tor = (
        "Core business of the firm is weighted 100 percent of the shortlisting score. "
        "Eligibility documents are listed separately."
    )
    raw = {"evaluation_criteria": [{
        "criterion": "Core business",
        "weight_percent": 100,
        "weight_stated": True,
        "weight_quote": "Core business of the firm is weighted 100 percent of the shortlisting score.",
    }]}
    sections = {
        "eligibility": "Our core business is consulting and we meet every eligibility rule for this donor.",
        "firm_profile": "Cortech Consulting Group is registered in Nairobi and works across East Africa.",
    }
    model = {
        "sections": [{"key": "eligibility", "score": 90, "meets": [], "misses": [], "fixes": [
            'Keep the line "Our core business is consulting" in eligibility.',
        ]}],
        "criteria": [{
            "criterion": "Core business",
            "score": 90,
            "status": "met",
            "evidence": "Our core business is consulting and we meet every eligibility rule for this donor.",
            "section": "eligibility",
            "gap": 'Eligibility already says "Our core business is consulting".',
        }],
        "compliance": [],
        "critical_gaps": [],
    }
    grade = assemble_grade(ground_requirements(raw, tor, None), model, sections, tor, "EOI")
    row = grade["criteria"][0]
    assert row["section"] == "firm_profile"
    assert row["status"] == "missing"
    assert "Our core business is consulting" not in row["gap"]
    assert "eligibility" in " ".join(grade["critical_gaps"]).lower()
    assert "section firm_profile" in format_panel_report(grade)


def test_panel_grade_prefers_tor_breakdown_criterion_ownership():
    tor = "The firm's technical and managerial capability is evaluated."
    sections = {
        "firm_profile": "Technical and managerial capability is established.",
        "key_experts": "Named experts have the required capability.",
        "section_order": [("firm_profile", "Firm Profile"), ("key_experts", "Resources in Staff")],
        "tor_breakdown": {"criterion_owners": {"Technical and managerial capability": "key_experts"}},
    }
    raw = {"evaluation_criteria": [{"criterion": "Technical and managerial capability", "weight_percent": 100,
                                    "weight_stated": True, "weight_quote": tor}]}
    grade = assemble_grade(ground_requirements(raw, tor, None), _generous(90), sections, tor, "EOI")
    assert grade["criteria"][0]["section"] == "key_experts"


def test_fractional_panel_score_format_matches_email_subject():
    from intelligence.panel_grade import format_panel_report

    grade = {"status": READY, "score": 26.7, "headline": "Panel grade 26.7/100 — READY."}
    assert format_panel_report(grade).startswith("READY FOR REVIEW panel 26.7/100")
    sent = {}
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(email_report, "build_proposal_docx", lambda *args: None)
    monkeypatch.setattr(email_report, "_send_email", lambda subject, content, attachment_path=None: sent.update(subject=subject, content=content) or True)
    email_report.send_proposal_email({
        "title": "Baseline study", "client": "SOS", "deadline": "2099-12-01", "score": 80,
        "recommendation": "BID", "source_url": "https://example.org/t", "analysis": {"opportunity": {}, "bid_analysis": {}},
        "matched_team": {"matched_team": {}}, "budget": {},
        "proposal_sections": {"panel_grade": grade, "methodology": EVIDENCE},
    })
    assert "panel 26.7/100" in sent["subject"]
    monkeypatch.undo()


def test_a_fix_that_quotes_missing_text_is_replaced():
    model = _generous(90)
    model["criteria"][0]["gap"] = 'The methodology still says "unicorn bid" and must be rewritten.'
    model["sections"][0]["fixes"] = [
        'Delete "the committee loved our previous unicorn bid" from this section now.',
    ]
    grade = _grade(_raw_criteria(), model)
    blob = grade["criteria"][0]["gap"] + " " + " ".join(grade["sections"][0]["fixes"])
    assert "unicorn" not in blob
    assert "saved text" in blob


def test_a_missing_panel_score_is_not_shown_as_zero(monkeypatch):
    sent = {}
    monkeypatch.setattr(email_report, "build_proposal_docx", lambda *args: None)
    monkeypatch.setattr(
        email_report, "_send_email",
        lambda subject, content, attachment_path=None: sent.update(subject=subject, content=content) or True,
    )
    email_report.send_proposal_email({
        "title": "Diakonia study", "client": "Diakonia", "deadline": "2099-12-01", "score": 76,
        "recommendation": "BID", "source_url": "https://example.org/t",
        "analysis": {"opportunity": {}, "bid_analysis": {}},
        "matched_team": {"matched_team": {}},
        "budget": {},
        "proposal_sections": {
            "methodology": EVIDENCE,
            "quality_score": {"overall_score": 45},
            "quality_gate": {"status": "BLOCKED", "score": 0, "headline": "Quality 0/100 — BLOCKED.", "rows": []},
            "panel_grade": {"status": "BLOCKED", "score": None, "headline": "Grade error - not scored"},
        },
    })
    assert sent["subject"].startswith("BLOCKED panel Grade error - not scored")
    assert "quality 0/100" not in sent["subject"]
    assert "45/100" not in sent["content"]
    assert "Superseded drafting self-score" in sent["content"]
