"""CBA-13: the eight RFP/ToR understanding and grounding gaps.

1. eligibility + evaluation_method in the analysis; the tender's technical
   pass mark raises the quality bar
2. hard constraints in the document lock card
3. pre-draft eligibility check against the company profile
4. the grader reads the same 240k chars of ToR as the writers
5. an EOI carries a work plan / Gantt only when the tender asks
6. one words-per-page standard
7. safeguarding / PSEA detection reads real tender text and fields
8. no 8/12-item lock caps; extraction failures are logged and surfaced
"""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from intelligence import eligibility_check as ec
from intelligence import panel_grade, proposal_writer, quality_gate as qg, tender_reader
from intelligence.analysis_schema import technical_pass_mark_percent, validate_analysis_object
from intelligence.analyzer import ANALYSIS_SCHEMA, build_analysis_prompt
from intelligence.page_budget import WORDS_PER_PAGE, pages_to_words
from intelligence.tor_compliance import build_tor_breakdown, check_tor_compliance
from utils.errors import SpendCapError

TOR = "Terms of Reference for the Somalia resilience baseline evaluation. " * 60


def _reply(text: str, stop: str = "end_turn"):
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=text)], usage=None, stop_reason=stop,
    )


# ── 1. eligibility + evaluation_method; pass mark raises the bar ──────────────

def test_analysis_schema_asks_for_eligibility_and_evaluation_method():
    for key in (
        '"eligibility"', '"disqualifiers"', '"joint_venture_allowed"',
        '"local_registration_required"', '"evaluation_method"',
        '"technical_weight_percent"', '"financial_weight_percent"',
        '"technical_pass_mark"', "QCBS", "LCS", "FBS", "CQS",
    ):
        assert key in ANALYSIS_SCHEMA
    assert "never assume a pass mark" in build_analysis_prompt("x")


def test_validated_analysis_keeps_structured_eligibility_and_method():
    analysis = validate_analysis_object({
        "eligibility": {
            "requirements": ["Firm registered in Kenya", {"requirement": "5 years in operation"}],
            "disqualifiers": ["Late submissions"],
            "joint_venture_allowed": "no",
            "local_registration_required": True,
            "registration_countries": "Kenya",
            "minimum_years_experience": "5 years",
        },
        "evaluation_method": {
            "method": "Quality and Cost Based Selection (QCBS)",
            "technical_weight_percent": "80%",
            "financial_weight_percent": 20,
            "technical_pass_mark": "75 points",
            "quote": "Minimum technical score 75.",
        },
    })
    eligibility = analysis["eligibility"]
    assert eligibility["requirements"] == ["Firm registered in Kenya", "5 years in operation"]
    assert eligibility["joint_venture_allowed"] is False
    assert eligibility["registration_countries"] == ["Kenya"]
    assert eligibility["minimum_years_experience"] == 5.0
    method = analysis["evaluation_method"]
    assert method["method"] == "QCBS"
    assert method["technical_weight_percent"] == 80.0
    assert method["technical_pass_mark"] == 75.0


def test_older_analyses_without_the_new_keys_still_validate():
    analysis = validate_analysis_object({"opportunity": {"title": "Old"}})
    assert analysis["eligibility"]["requirements"] == []
    assert analysis["evaluation_method"]["technical_pass_mark"] is None
    # Garbage in the new blocks never rejects an otherwise valid analysis.
    messy = validate_analysis_object({
        "eligibility": ["Registered firm", None, 3],
        "evaluation_method": {"technical_pass_mark": "not stated", "method": None},
    })
    assert messy["eligibility"]["requirements"] == ["Registered firm", "3"]
    assert messy["evaluation_method"]["technical_pass_mark"] is None


def test_pass_mark_is_read_as_a_percentage():
    assert technical_pass_mark_percent({"technical_pass_mark": 80}) == 80.0
    assert technical_pass_mark_percent({"technical_pass_mark": 700, "technical_max_score": 1000}) == 70.0
    assert technical_pass_mark_percent({"technical_pass_mark": 0.75}) == 75.0
    assert technical_pass_mark_percent({"technical_pass_mark": 700}) is None  # unknown scale: ignored
    assert technical_pass_mark_percent({}) is None
    assert technical_pass_mark_percent(None) is None


def test_effective_bar_respects_the_tenders_pass_mark():
    assert qg.effective_bar({}) == qg.QUALITY_BAR
    assert qg.effective_bar({"evaluation_method": {"technical_pass_mark": 80}}) == 80.0
    # A lower tender pass mark never lowers the house bar.
    assert qg.effective_bar({"evaluation_method": {"technical_pass_mark": 60}}) == qg.QUALITY_BAR
    assert qg.effective_bar(None) == qg.QUALITY_BAR


def _gate_with_score(monkeypatch, score_fraction_rows, analysis):
    import intelligence.requirement_alignment as ra

    rows = [
        {"kind": "evaluation_criterion", "label": f"C{i}", "status": status, "section": "methodology"}
        for i, status in enumerate(score_fraction_rows)
    ]
    monkeypatch.setattr(ra, "align_draft_to_requirements", lambda *a, **k: {"rows": rows})
    sections = {"methodology": "Clean prose about the assignment. " * 30}
    return qg.score_draft(sections, analysis)


def test_a_75_draft_is_blocked_when_the_tender_pass_mark_is_80(monkeypatch):
    # 3 addressed of 4 = 75/100
    statuses = ["addressed", "addressed", "addressed", "not_addressed"]
    house = _gate_with_score(monkeypatch, statuses, {"evaluation_criteria": []})
    assert house["score"] == 75.0
    assert house["status"] == qg.READY
    assert house["bar"] == 70
    strict = _gate_with_score(
        monkeypatch, statuses,
        {"evaluation_criteria": [], "evaluation_method": {"technical_pass_mark": 80}},
    )
    assert strict["status"] == qg.BLOCKED
    assert strict["bar"] == 80.0
    assert strict["tender_pass_mark"] == 80.0
    assert strict["bar_source"] == "tender_pass_mark"
    assert "bar 80" in strict["headline"]
    assert "pass mark" in strict["headline"]


def test_panel_grade_uses_the_gates_effective_bar():
    assert panel_grade._panel_bar({"quality_gate": {"bar": 80.0}}) == 80.0
    assert panel_grade._panel_bar({"quality_gate": {"bar": 50}}) == qg.QUALITY_BAR
    assert panel_grade._panel_bar({}) == qg.QUALITY_BAR


# ── 2. hard constraints in the document lock ─────────────────────────────────

def test_lock_card_carries_every_hard_constraint():
    text = tender_reader.format_document_lock({
        "assignment_title": "Baseline",
        "eligibility": ["Registered firm in Kenya", {"requirement": "5 years in operation"}],
        "page_limit": "Maximum 10 pages",
        "word_limit": "4,000 words",
        "deadline": "20 December 2026, 17:00 EAT",
        "submission_format": {"copies": "1 electronic", "file_type": "PDF",
                              "language": "English", "envelope": "separate technical and financial files"},
        "evaluation_method": {"method": "QCBS", "technical_weight_percent": 70,
                              "financial_weight_percent": 30, "technical_pass_mark": 75},
        "disqualifiers": ["Late bids are rejected"],
    })
    for needle in (
        "Registered firm in Kenya", "5 years in operation", "Maximum 10 pages",
        "4,000 words", "20 December 2026", "PDF", "English",
        "separate technical and financial files", "QCBS", "technical 70% / financial 30%",
        "pass mark 75", "Late bids are rejected", "HARD CONSTRAINTS",
    ):
        assert needle in text, needle


def test_lock_card_takes_missing_constraints_from_the_analysis():
    lock = tender_reader.merge_analysis_into_lock(
        {"buyer": "IOM", "page_limit": "8 pages"},
        {
            "opportunity": {"submission_deadline": "2026-12-20"},
            "submission_requirements": {"technical_proposal_page_limit": 12,
                                        "disqualifying_conditions": ["Unsigned forms"]},
            "eligibility": {"requirements": ["Registered in Somalia"], "joint_venture_allowed": False},
            "evaluation_method": {"method": "QCBS", "technical_pass_mark": 70},
        },
    )
    assert lock["page_limit"] == "8 pages"  # the lock wins
    assert lock["deadline"] == "2026-12-20"
    assert "Registered in Somalia" in lock["eligibility"]
    assert any("Joint ventures" in r for r in lock["eligibility"])
    assert lock["disqualifiers"] == ["Unsigned forms"]
    assert lock["evaluation_method"]["method"] == "QCBS"
    text = tender_reader.format_document_lock(lock)
    assert "2026-12-20" in text and "Registered in Somalia" in text


# ── 3. pre-draft eligibility check ──────────────────────────────────────────

TODAY = dt.date(2026, 12, 12)


def _check(requirements, **eligibility):
    analysis = {"eligibility": {"requirements": requirements, **eligibility},
                "opportunity": {"project_location": ["Ethiopia"]}}
    return ec.check_eligibility(analysis, {}, today=TODAY)


def _status(check, needle):
    return next(r["status"] for r in check["rows"] if needle in r["requirement"])


def test_eligibility_met_against_the_profile():
    check = _check([
        "The firm must be registered in Kenya",
        "The firm must have at least 5 years in operation",
        "ISO certification",
        "A child safeguarding / PSEA policy",
        "Working language English",
    ])
    assert check["status"] == ec.STATUS_ELIGIBLE
    assert check["gaps"] == []
    assert all(r["status"] == ec.MET for r in check["rows"])


def test_eligibility_gaps_are_flagged_not_hidden():
    check = _check([
        "Bidders must be registered in Ethiopia",
        "The company must have been established for at least 15 years",
        "Proposals in Amharic language",
    ])
    assert check["status"] == ec.STATUS_GAPS
    assert _status(check, "Ethiopia") == ec.GAP
    assert _status(check, "15 years") == ec.GAP
    assert _status(check, "Amharic") == ec.GAP
    assert len(check["gaps"]) == 3
    assert check["blocking"] is False  # informative by default


def test_local_registration_uses_the_project_country():
    check = _check(["Only locally registered firms are eligible"])
    assert _status(check, "locally") == ec.GAP  # project is in Ethiopia
    kenya = ec.check_eligibility(
        {"eligibility": {"requirements": ["Only locally registered firms are eligible"]},
         "opportunity": {"project_location": ["Nairobi, Kenya"]}},
        {}, today=TODAY,
    )
    assert kenya["rows"][0]["status"] == ec.MET


def test_jv_rules_and_documents_are_notes_or_confirmations():
    check = _check(
        ["Valid tax compliance certificate", "Team leader with 10 years of experience"],
        joint_venture_allowed=False,
    )
    assert _status(check, "tax compliance") == ec.TO_CONFIRM
    # An individual expert's years are not firm eligibility.
    assert _status(check, "Team leader") == ec.TO_CONFIRM
    assert _status(check, "Joint ventures") == ec.NOTE
    assert check["status"] == ec.STATUS_CONFIRM


def test_no_eligibility_rules_means_nothing_to_show():
    check = ec.check_eligibility({}, {}, today=TODAY)
    assert check["status"] == ec.STATUS_NOT_STATED
    assert ec.format_eligibility_check(check) == ""


def test_eligibility_block_tells_writers_not_to_claim_gaps():
    check = _check(["Bidders must be registered in Ethiopia", "Registered in Kenya"])
    text = ec.format_eligibility_check(check)
    assert "PRE-DRAFT ELIGIBILITY CHECK" in text
    assert "POSSIBLE GAP" in text and "MET" in text
    assert "never state or imply that a POSSIBLE GAP is met" in text


def test_lock_eligibility_and_disqualifiers_are_checked_too():
    check = ec.check_eligibility(
        {"submission_requirements": {"disqualifying_conditions": ["Late submission"]}},
        {"eligibility": ["Registered in Uganda"], "disqualifiers": ["Missing CVs"]},
        today=TODAY,
    )
    assert check["rows"][0]["source"] == "document_lock.eligibility"
    assert check["rows"][0]["status"] == ec.GAP
    assert check["disqualifiers"] == ["Late submission", "Missing CVs"]


def test_eligibility_gaps_only_block_the_gate_when_configured(monkeypatch):
    import intelligence.requirement_alignment as ra

    monkeypatch.setattr(ra, "align_draft_to_requirements", lambda *a, **k: {"rows": [
        {"kind": "evaluation_criterion", "label": "C", "status": "addressed", "section": "methodology"},
    ]})
    sections = {"methodology": "Clean prose about the assignment. " * 30}
    sections["eligibility_check"] = _check(["Bidders must be registered in Ethiopia"])
    warn = qg.score_draft(dict(sections), {})
    assert warn["status"] == qg.READY
    assert warn["eligibility"]["gaps"]
    assert "Eligibility: 1 possible gap" in warn["headline"]

    monkeypatch.setenv("ELIGIBILITY_CHECK_MODE", "block")
    sections["eligibility_check"] = _check(["Bidders must be registered in Ethiopia"])
    assert sections["eligibility_check"]["blocking"] is True
    blocked = qg.score_draft(dict(sections), {})
    assert blocked["status"] == qg.BLOCKED
    assert blocked["blocker_counts"]["eligibility_gap"] == 1


def _stub_blocks(monkeypatch, lock=None, brief="", errors_from=None):
    monkeypatch.setattr(proposal_writer, "tender_documents_block", lambda *a, **k: "")

    def fake_brief(*a, errors=None, **k):
        if errors_from == "brief" and errors is not None:
            errors.append({"stage": "tender_brief", "error": "RuntimeError", "message": "boom", "detail": ""})
        return brief

    monkeypatch.setattr(proposal_writer, "build_tor_brief", fake_brief)
    monkeypatch.setattr(proposal_writer, "extract_document_lock", lambda *a, **k: dict(lock or {}))
    monkeypatch.setattr(proposal_writer, "build_win_strategy", lambda *a, **k: "")
    monkeypatch.setattr(proposal_writer, "_build_guidance_block", lambda *a, **k: "guidance")
    monkeypatch.setattr(proposal_writer, "_build_untrusted_context_block", lambda *a, **k: "")


def test_eligibility_check_runs_before_drafting_and_reaches_writers(monkeypatch):
    _stub_blocks(monkeypatch, lock={"eligibility": ["Bidders must be registered in Ethiopia"]})
    blocks = proposal_writer.build_system_blocks({"opportunity": {"title": "Baseline"}}, tor_text="")
    assignment = next(b["text"] for b in blocks if b.get("type") == "untrusted_assignment")
    assert "PRE-DRAFT ELIGIBILITY CHECK" in assignment
    assert "Ethiopia" in assignment
    meta = next(b for b in blocks if b.get("type") == "meta")
    assert meta["eligibility_check"]["status"] == ec.STATUS_GAPS
    sections = proposal_writer._attach_draft_meta({}, blocks)
    assert sections["eligibility_check"]["gaps"]
    assert "eligibility_check" in proposal_writer.DRAFT_META_KEYS


# ── 4. the grader reads 240k chars of ToR ─────────────────────────────────────

def test_grader_reads_the_same_tor_length_as_the_writers():
    assert panel_grade._TOR_CHARS == tender_reader.MAX_TENDER_CHARS == 240_000
    tor = "A" * 150_000 + " SCORING ANNEX: methodology 40 percent " + "B" * 50_000
    prompt = panel_grade._extract_prompt(tor, "FULL_PROPOSAL")
    assert "SCORING ANNEX" in prompt
    cut = panel_grade._extract_prompt("C" * 300_000 + "TAIL_MARKER", "FULL_PROPOSAL")
    assert "TAIL_MARKER" not in cut


# ── 5. EOI work plan / Gantt only when requested ─────────────────────────────

def test_eoi_without_a_request_has_no_work_plan_or_gantt():
    outline = tender_reader.plan_draft_outline(
        {"prescribed_sections": ["Technical proposal", "Firm profile"]},
        submission_type="EOI",
        tor_text="Interested firms should submit an EOI describing their experience.",
    )
    assert outline["work_plan_required"] is False
    assert not any(item["route"] == "work_plan" for item in outline["sections"])
    assert not any(item["require_gantt"] for item in outline["sections"])


def test_eoi_that_forbids_a_work_plan_never_gets_one():
    outline = tender_reader.plan_draft_outline(
        {"prescribed_sections": ["Firm profile", "Relevant experience"]},
        submission_type="EOI",
        tor_text=(
            "The EOI shall include a firm profile. Do not include a methodology "
            "or work plan at this stage; a work plan will be requested at RFP stage."
        ),
    )
    assert outline["work_plan_required"] is False
    assert not any("work" in item["heading"].lower() for item in outline["sections"])
    req = tender_reader.eoi_work_plan_request(
        {"must_not": ["Gantt chart or detailed work plan"]}, {}, tor_text="",
    )
    assert req["forbidden"] is True and req["requested"] is False


def test_eoi_that_requests_a_timeline_gets_a_work_plan_section():
    outline = tender_reader.plan_draft_outline(
        {"prescribed_sections": ["Firm profile"]},
        submission_type="EOI",
        tor_text="Applicants must provide an indicative timeline for the assignment.",
    )
    work = [item for item in outline["sections"] if item["route"] == "work_plan"]
    assert len(work) == 1
    assert work[0]["require_gantt"] is False  # a timeline, not a Gantt
    listed = tender_reader.eoi_work_plan_request(
        {"prescribed_sections": ["Firm profile", "Work plan and Gantt chart (1 page)"]}, {},
    )
    assert listed["requested"] is True and listed["gantt"] is True


def test_full_proposals_still_require_a_work_plan():
    outline = tender_reader.plan_draft_outline(
        {"prescribed_sections": ["Technical proposal", "Firm profile"]}, submission_type="FULL_PROPOSAL",
    )
    assert outline["sections"][0]["require_gantt"] is True
    assert "work_plan_required" not in outline
    assert build_tor_breakdown({}, {}, "FULL_PROPOSAL")["work_plan_required"] is True


def test_eoi_compliance_audit_skips_the_work_plan_row_unless_required():
    eoi = build_tor_breakdown({}, {}, "EOI")
    assert eoi["work_plan_required"] is False
    rows = check_tor_compliance({"firm_profile": "Cortech profile."}, eoi)["items"]
    assert not any(r["kind"] == "work_plan" for r in rows)
    rows = check_tor_compliance({"firm_profile": "Cortech profile."}, {})["items"]
    assert any(r["kind"] == "work_plan" for r in rows)


def test_build_system_blocks_eoi_records_why_there_is_no_work_plan(monkeypatch):
    _stub_blocks(monkeypatch, lock={"prescribed_sections": ["Firm profile", "Relevant experience"]})
    blocks = proposal_writer.build_system_blocks(
        {"opportunity": {"title": "REOI"}}, tor_text="", submission_type="EOI",
    )
    meta = next(b for b in blocks if b.get("type") == "meta")
    outline = meta["submission_outline"]
    assert outline["work_plan_required"] is False
    assert not any(item.get("key") == "work_plan" for item in outline["sections"])
    assert meta["tor_breakdown"]["work_plan_required"] is False


def test_build_system_blocks_eoi_adds_requested_work_plan_with_the_right_route(monkeypatch):
    _stub_blocks(
        monkeypatch,
        lock={"prescribed_sections": ["Firm profile", "Relevant experience"]},
        brief="## What this EOI must contain\n- The EOI shall include a work plan with a Gantt chart.",
    )
    blocks = proposal_writer.build_system_blocks(
        {"opportunity": {"title": "REOI"}}, tor_text="", submission_type="EOI",
    )
    outline = next(b for b in blocks if b.get("type") == "meta")["submission_outline"]
    work = [item for item in outline["sections"] if item.get("key") == "work_plan"]
    assert len(work) == 1 and work[0]["route"] == "work_plan"


# ── 6. one words-per-page standard ───────────────────────────────────────────

def test_one_words_per_page_constant_everywhere():
    assert tender_reader.WORDS_PER_PAGE is WORDS_PER_PAGE
    ten = tender_reader.parse_page_budget("Maximum 10 pages")["max_words"]
    assert ten == pages_to_words(10) == build_tor_breakdown(
        {"page_limit": "Maximum 10 pages"}, {}, "FULL_PROPOSAL",
    )["length_limit_words"]
    assert tender_reader.estimated_pages("word " * WORDS_PER_PAGE) == 1.0
    assert pages_to_words(0) == 0 and pages_to_words("x") == 0


# ── 7. safeguarding / PSEA detection reads real text ─────────────────────────

def _qa(outline):
    return [item for item in outline["sections"] if item.get("safeguarding_prompt")]


def test_safeguarding_detected_from_the_tor_text_argument():
    outline = tender_reader.plan_draft_outline(
        {"prescribed_sections": ["Methodology"]},
        {},
        tor_text="All consultants must sign the PSEA code of conduct.",
    )
    assert _qa(outline)
    assert any(item["heading"] == "Safeguarding and PSEA" for item in outline["sections"])


def test_safeguarding_detected_from_the_brief_and_lock_fields():
    from_brief = tender_reader.plan_draft_outline(
        {"prescribed_sections": ["Quality assurance"]}, {},
        brief="## Compliance requirements\n- Child protection policy required",
    )
    assert _qa(from_brief)
    from_lock = tender_reader.plan_draft_outline(
        {"prescribed_sections": ["Quality assurance"],
         "eligibility": ["Signed safeguarding declaration"]}, {},
    )
    assert _qa(from_lock)
    from_analysis = tender_reader.plan_draft_outline(
        {"prescribed_sections": ["Quality assurance"]},
        {"requirements": {"certifications": ["PSEA policy"]}},
    )
    assert _qa(from_analysis)


def test_no_safeguarding_section_when_the_tender_never_mentions_it():
    outline = tender_reader.plan_draft_outline(
        {"prescribed_sections": ["Methodology"]}, {},
        tor_text="Submit a methodology and CVs.", brief="## Compliance\n- Deadline 20 Dec",
    )
    assert not _qa(outline)


# ── 8. no lock caps; failures are logged and surfaced ────────────────────────

def test_lock_card_is_not_truncated_at_8_or_12_items():
    deliverables = [f"Deliverable {i}" for i in range(1, 31)]
    sections = [{"heading": f"Section {i}", "page_limit": ""} for i in range(1, 21)]
    text = tender_reader.format_document_lock({
        "deliverables": deliverables,
        "prescribed_sections": sections,
        "eligibility": [f"Condition {i}" for i in range(1, 16)],
    })
    assert "Deliverable 30" in text
    assert "Section 20" in text
    assert "Condition 15" in text


def test_lock_prompt_no_longer_caps_lists(monkeypatch):
    captured = {}

    def fake_complete(**kwargs):
        captured.update(kwargs)
        return _reply('{"assignment_title": "Baseline"}')

    monkeypatch.setattr(tender_reader, "complete", fake_complete)
    lock = tender_reader.extract_document_lock(TOR, {"opportunity": {"title": "B"}})
    prompt = captured["messages"][0]["content"]
    assert "at most 8" not in prompt and "at most 12" not in prompt
    assert "List EVERY item" in prompt
    assert '"evaluation_method"' in prompt and '"disqualifiers"' in prompt
    assert captured["max_tokens"] >= 8192
    assert lock["assignment_title"] == "Baseline"


def test_lock_failures_are_recorded_not_swallowed(monkeypatch):
    errors: list = []

    def boom(**kwargs):
        raise RuntimeError("upstream 529")

    monkeypatch.setattr(tender_reader, "complete", boom)
    assert tender_reader.extract_document_lock(TOR, {}, errors=errors) == {}
    assert errors[0]["stage"] == "document_lock"
    assert errors[0]["error"] == "RuntimeError"
    assert "upstream 529" in errors[0]["message"]

    errors.clear()
    monkeypatch.setattr(tender_reader, "complete", lambda **k: _reply("not json at all"))
    assert tender_reader.extract_document_lock(TOR, {}, errors=errors) == {}
    assert errors and errors[0]["stage"] == "document_lock"
    assert "not valid JSON" in errors[0]["detail"]


def test_brief_and_strategy_failures_are_recorded(monkeypatch):
    errors: list = []

    def boom(**kwargs):
        raise TimeoutError("read timed out")

    monkeypatch.setattr(tender_reader, "complete", boom)
    assert tender_reader.build_tor_brief(TOR, {}, errors=errors) == ""
    assert tender_reader.build_win_strategy(TOR, {}, errors=errors) == ""
    assert [e["stage"] for e in errors] == ["tender_brief", "win_strategy"]
    assert all(e["error"] == "TimeoutError" for e in errors)

    errors.clear()
    monkeypatch.setattr(tender_reader, "complete", lambda **k: _reply(""))
    assert tender_reader.build_tor_brief(TOR, {}, errors=errors) == ""
    assert errors and errors[0]["message"] == "empty reply"


def test_spend_cap_still_propagates(monkeypatch):
    def capped(**kwargs):
        raise SpendCapError("cap")

    monkeypatch.setattr(tender_reader, "complete", capped)
    with pytest.raises(SpendCapError):
        tender_reader.extract_document_lock(TOR, {}, errors=[])
    with pytest.raises(SpendCapError):
        tender_reader.build_tor_brief(TOR, {}, errors=[])


def test_extraction_warnings_reach_the_stored_draft(monkeypatch):
    _stub_blocks(monkeypatch, errors_from="brief")
    blocks = proposal_writer.build_system_blocks({"opportunity": {"title": "B"}}, tor_text="")
    meta = next(b for b in blocks if b.get("type") == "meta")
    assert meta["extraction_warnings"][0]["stage"] == "tender_brief"
    sections = proposal_writer._attach_draft_meta({}, blocks)
    assert sections["extraction_warnings"][0]["message"] == "boom"
    assert "extraction_warnings" in proposal_writer.DRAFT_META_KEYS
