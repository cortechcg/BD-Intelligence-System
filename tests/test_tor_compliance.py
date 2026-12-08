from intelligence.tor_compliance import build_tor_breakdown, check_tor_compliance
from intelligence import proposal_writer


def test_breakdown_eoi_default_and_page_limit():
    assert build_tor_breakdown({}, {}, "EOI")["length_limit_words"] == 4000
    assert build_tor_breakdown({"page_limit": "6 pages"}, {}, "FULL_PROPOSAL")["length_limit_words"] == 3000
    assert build_tor_breakdown({"page_limit": "Maximum 10 pages"}, {}, "FULL_PROPOSAL")["length_limit_words"] == 5000


def test_compliance_met_and_missing():
    breakdown = {"deliverables": ["Final report"], "required_sections": ["Methodology"], "eligibility": ["Registered firm"]}
    result = check_tor_compliance({"methodology": "Methodology covers the final report. Registered firm has the relevant credentials."}, breakdown)
    statuses = {(row["kind"], row["item"]): row["status"] for row in result["items"]}
    assert statuses[("deliverable", "Final report")] == "MET"
    assert statuses[("required_section", "Methodology")] == "MET"
    assert statuses[("eligibility", "Registered firm")] == "MET"
    assert any(row["status"] == "MISSING" for row in check_tor_compliance({}, {"deliverables": ["Final report"]})["gaps"])


def test_over_length_detection():
    result = check_tor_compliance({"summary": "one two three four five"}, {"length_limit_words": 4})
    assert result["over_length"] is True
    assert result["word_count"] == 5


def test_work_plan_detection():
    result = check_tor_compliance({"work_plan": "Phase 1, Week 1: inception activity and deliverable. Phase 2, Week 2: validation."}, {})
    assert next(row for row in result["items"] if row["kind"] == "work_plan")["status"] == "MET"


def test_criterion_only_counted_in_owning_section():
    breakdown = {"evaluation_criteria": [{"name": "Sampling methodology"}], "criterion_owners": {"Sampling methodology": "methodology"}}
    wrong = check_tor_compliance({"executive_summary": "Sampling methodology is excellent."}, breakdown)
    right = check_tor_compliance({"methodology": "Sampling methodology is explained."}, breakdown)
    assert next(row for row in wrong["items"] if row["kind"] == "evaluation_criterion")["status"] == "MISSING"
    assert next(row for row in right["items"] if row["kind"] == "evaluation_criterion")["status"] == "MET"


def test_condense_rewrites_all_prose_with_proportional_90_percent_targets(monkeypatch):
    sections = {
        "large": "word " * 100,
        "medium": "word " * 60,
        "small": "word " * 20,
        "work_plan": "word " * 80,
        "mandatory_forms": "word " * 50,
        "tor_compliance": {"word_count": 310},
    }
    rewritten = []

    def truncate_to_target(key, current, todo, analysis, system_blocks):
        instruction = todo["blockers"][0]["text"]
        import re
        target = int(re.search(r"hard maximum (\d+) words", instruction).group(1))
        rewritten.append((key, target))
        return "word " * target

    monkeypatch.setattr(proposal_writer, "_rewrite_section_for_gate", truncate_to_target)
    result = proposal_writer._condense_to_length(
        sections,
        {"length_limit_words": 150},
        {},
        [],
    )

    assert [key for key, _target in rewritten] == ["large", "medium", "small", "work_plan"]
    assert sum(target for _key, target in rewritten) == 135
    assert result["mandatory_forms"] == "word " * 50


def test_breakdown_maps_criterion_names_to_actual_outline_keys():
    breakdown = build_tor_breakdown({
        "evaluation_criteria": [{"name": "Technical and managerial capability"}],
        "sections": [{"key": "key_experts", "heading": "Resources in Staff"}],
    }, {}, "EOI")
    assert breakdown["criterion_owners"] == {"Technical and managerial capability": "key_experts"}
