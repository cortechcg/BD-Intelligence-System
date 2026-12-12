"""The drafting agent learns from Cortech's past technical proposals and EOIs.

Retrieval by topic, sector, client type and geography (vector hits merged
with a library-wide metadata ranking that works without match_proposals),
pattern extraction (structure, scoring language, evidence framing, winning
approaches) and conditioning of both technical-proposal and EOI drafts.
"""
from __future__ import annotations

import pytest

from intelligence import proposal_exemplars as px
from intelligence import proposal_writer as pw

WASH_TEXT = """1. Introduction
2. Understanding of the Assignment
3. Methodology and Approach
4. Work Plan
5. Team Composition
6. Quality Assurance and Risk Management
Our approach is fully responsive to the evaluation criteria set out in the Terms of Reference for UNICEF in Somalia.
Cortech has successfully completed similar assignments for UNICEF in Baidoa in 2023 covering 12,000 households.
We will use a mixed-methods design with key informant interviews and focus group discussions triangulated across districts.
Risks to field access will be mitigated through remote data collection and community enumerators recruited locally.
The team leader brings 15 years of experience in WASH evaluations and has led three UNICEF evaluations.
"""
HEALTH_TEXT = """## Introduction
## Methodology and Approach
## Work Plan
## Quality Assurance and Risk Management
In line with the evaluation criteria, our methodology demonstrates a clear link between each objective and its indicators.
We previously delivered a maternal health assessment for the Ministry of Health in Kenya in 2021 worth USD 50,000.
Data quality assurance includes back-checks on ten percent of interviews and daily dashboards for the client.
"""
ENERGY_TEXT = """EXPRESSION OF INTEREST
Company Profile
Relevant Experience
Cortech has delivered off-grid solar evaluations for GIZ in Ethiopia since 2019 and was rated highly by the client.
Our approach applies a theory of change and contribution analysis to energy access outcomes across rural areas.
"""


def _row(title, text, won=False, **meta):
    return {"id": title, "project_title": title, "won": won, "content_chunk": text, "metadata": meta}


LIBRARY = [
    _row("Final evaluation of WASH programme, Somalia", WASH_TEXT, won=True,
         client="UNICEF", country="Somalia", sectors=["WASH"], type="Technical proposal", year=2023),
    _row("Maternal health assessment, Kenya", HEALTH_TEXT, won=False,
         client="Ministry of Health", country="Kenya", sectors=["Health"], type="Technical proposal", year=2021),
    _row("EOI solar energy access evaluation, Ethiopia", ENERGY_TEXT, won=True,
         client="GIZ", country="Ethiopia", sectors=["Energy"], type="EOI", year=2022),
    _row("Peacebuilding context analysis, Sudan", "Context analysis for an ongoing peace pilot.",
         client="Search for Common Ground", country="Sudan", sectors=["Governance"], type="Technical proposal"),
]


def _analysis(title, client="", location="", themes=None, donor=""):
    return {
        "opportunity": {"title": title, "client": client, "donor": donor, "project_location": location},
        "requirements": {"thematic_areas": themes or [], "geographic_experience": [location] if location else []},
    }


def _retrieve(analysis, submission_type="FULL_PROPOSAL", library=None, vector=None, limit=4):
    return px.retrieve_exemplars(
        analysis, submission_type, limit=limit,
        vector_search=vector or (lambda a: []),
        library_loader=lambda: list(library if library is not None else LIBRARY),
    )


# ── profiling helpers ─────────────────────────────────────────────────────

def test_client_type_is_classified_on_whole_words():
    assert px.classify_client_type("UNICEF Somalia") == "UN agency"
    assert px.classify_client_type("World Bank") == "multilateral bank"
    assert px.classify_client_type("IGAD") == "regional body"
    assert px.classify_client_type("GIZ") == "bilateral donor"
    assert px.classify_client_type("Ministry of Health, Kenya") == "government"
    assert px.classify_client_type("Save the Children") == "NGO"
    assert px.classify_client_type("ongoing peace pilot circle") == "other"


def test_sectors_and_geography_are_detected():
    assert {"wash", "health"} <= px.detect_sectors("Final evaluation of WASH and nutrition programme")
    assert px.detect_geography("Mogadishu and Juba, South Sudan") == {"somalia", "south sudan"}
    assert px.detect_geography("Khartoum, Sudan") == {"sudan"}
    assert "horn of africa" in px.regions_for({"kenya"})


def test_submission_kind_detects_eois():
    assert px.submission_kind("EOI for TPM services") == "EOI"
    assert px.submission_kind("Expression of Interest") == "EOI"
    assert px.submission_kind("Technical proposal") == "FULL_PROPOSAL"


# ── retrieval ─────────────────────────────────────────────────────────────

def test_retrieval_ranks_by_topic():
    hits = _retrieve(_analysis("Solar energy access evaluation"))
    assert hits[0]["title"].startswith("EOI solar energy")
    assert "topic" in hits[0]["match"]


def test_retrieval_ranks_by_sector():
    hits = _retrieve(_analysis("Endline survey", themes=["Water, sanitation and hygiene (WASH)"]))
    assert hits[0]["title"].startswith("Final evaluation of WASH")
    assert "wash" in hits[0]["match"]["sector"]


def test_retrieval_ranks_by_client_type():
    hits = _retrieve(_analysis("Baseline survey", client="Ministry of Agriculture"))
    assert hits[0]["title"].startswith("Maternal health assessment")
    assert hits[0]["match"]["client_type"] == "government"


def test_retrieval_ranks_by_geography():
    hits = _retrieve(_analysis("Rapid review", location="Nairobi, Kenya"))
    assert hits[0]["title"].startswith("Maternal health assessment")
    assert hits[0]["match"]["geography"] == ["kenya"]


def test_retrieval_prefers_won_bids_and_the_same_document_kind():
    library = [
        _row("Health evaluation, Somalia A", HEALTH_TEXT, won=False, client="UNICEF", country="Somalia", type="Technical proposal"),
        _row("Health evaluation, Somalia B", HEALTH_TEXT, won=True, client="UNICEF", country="Somalia", type="Technical proposal"),
        _row("EOI health evaluation, Somalia C", HEALTH_TEXT, won=False, client="UNICEF", country="Somalia", type="EOI"),
    ]
    analysis = _analysis("Health evaluation", client="UNICEF", location="Somalia")
    assert _retrieve(analysis, library=library)[0]["title"].endswith("B")
    assert _retrieve(analysis, "EOI", library=library)[0]["title"].endswith("C")


def test_retrieval_falls_back_to_the_library_when_vector_search_fails():
    def broken(_analysis):
        raise RuntimeError("match_proposals RPC missing")
    hits = _retrieve(_analysis("WASH evaluation", location="Somalia"), vector=broken)
    assert hits and hits[0]["title"].startswith("Final evaluation of WASH")


def test_retrieval_works_from_vector_hits_alone_and_merges_chunks():
    vector_hit = {"project_title": "Final evaluation of WASH programme, Somalia", "similarity": 0.82,
                  "content_chunk": "Additional chunk about sanitation marketing.", "won": True,
                  "metadata": {"client": "UNICEF", "location": ["Somalia"]}}
    only_vector = _retrieve(_analysis("WASH evaluation"), library=[], vector=lambda a: [vector_hit])
    assert only_vector[0]["match"]["similarity"] == 0.82
    merged = _retrieve(_analysis("WASH evaluation"), vector=lambda a: [vector_hit])
    top = merged[0]
    assert top["sources"] == {"vector", "library"}
    assert "sanitation marketing" in top["text"] and "Introduction" in top["text"]
    assert len([h for h in merged if h["title"] == top["title"]]) == 1


def test_retrieval_skips_the_tender_being_drafted():
    hits = _retrieve(_analysis("Final evaluation of WASH programme, Somalia"))
    assert all(not h["title"].startswith("Final evaluation of WASH") for h in hits)


def test_retrieval_returns_nothing_for_an_empty_library():
    assert _retrieve(_analysis("Anything"), library=[]) == []


# ── pattern extraction ────────────────────────────────────────────────────

def test_structure_reads_numbered_markdown_and_caps_headings():
    assert px.extract_structure(WASH_TEXT)[:3] == ["Introduction", "Understanding of the Assignment", "Methodology and Approach"]
    assert px.extract_structure(HEALTH_TEXT)[0] == "Introduction"
    assert px.extract_structure(ENERGY_TEXT)[0] == "Expression Of Interest"


def test_patterns_cover_structure_scoring_evidence_and_approaches():
    hits = _retrieve(_analysis("Evaluation", location="Somalia"))
    patterns = px.extract_patterns(hits)
    assert "Methodology and Approach" in patterns["structure"]
    assert "Quality Assurance and Risk Management" in patterns["structure"]
    assert any("evaluation criteria" in s for s in patterns["scoring_language"])
    assert any("successfully completed" in s for s in patterns["evidence_framing"])
    assert any("mixed-methods" in s or "mitigated" in s for s in patterns["winning_approaches"])
    assert patterns["won_count"] >= 1


def test_won_bids_lead_the_winning_approaches():
    hits = _retrieve(_analysis("Evaluation"))
    patterns = px.extract_patterns(hits)
    first = patterns["winning_approaches"][0]
    assert "mixed-methods" in first or "theory of change" in first or "mitigated" in first


def test_patterns_never_carry_another_bids_facts():
    hits = _retrieve(_analysis("Evaluation", location="Kenya"))
    patterns = px.extract_patterns(hits)
    text = " ".join(patterns["scoring_language"] + patterns["evidence_framing"] + patterns["winning_approaches"])
    for fact in ("UNICEF", "Somalia", "Baidoa", "2023", "12,000", "Kenya", "Ministry of Health", "USD", "50,000", "GIZ", "Ethiopia"):
        assert fact not in text, fact
    assert "[client]" in text or "[country]" in text


# ── conditioning the draft ────────────────────────────────────────────────

def test_guidance_block_carries_truthfulness_guardrails():
    block = px.exemplar_guidance_block(
        _analysis("WASH evaluation", client="UNICEF", location="Somalia"),
        vector_search=lambda a: [], library_loader=lambda: LIBRARY,
    )
    assert block.startswith("PAST-BID EXEMPLARS")
    assert "NEVER reuse a fact from another bid" in block
    assert "prescribed structure" in block
    for heading in ("STRUCTURE", "SCORING LANGUAGE", "EVIDENCE FRAMING", "WINNING APPROACHES"):
        assert heading in block
    assert "[WON" in block
    assert "USD" not in block and "50,000" not in block
    assert len(block) <= px.MAX_BLOCK_CHARS


def test_guidance_block_is_empty_without_relevant_exemplars():
    assert px.exemplar_guidance_block(_analysis("X"), vector_search=lambda a: [], library_loader=lambda: []) == ""


def test_guidance_block_never_raises():
    def boom():
        raise RuntimeError("supabase down")
    assert px.exemplar_guidance_block(_analysis("WASH"), vector_search=lambda a: 1 / 0, library_loader=boom) == ""


@pytest.fixture
def library(monkeypatch):
    import database.airtable_client as ac
    monkeypatch.setattr(ac, "get_proposal_library", lambda limit=1000: list(LIBRARY))
    monkeypatch.setattr(pw, "load_past_work_matches", lambda analysis=None: [])
    monkeypatch.setattr(pw, "_build_past_work_context", lambda analysis=None: "")


def test_technical_proposal_draft_context_is_conditioned_on_exemplars(library):
    analysis = _analysis("Final evaluation of a WASH programme", client="UNICEF", location="Somalia")
    payload = pw._build_untrusted_context_block(analysis, submission_type="FULL_PROPOSAL")
    assert "PAST-BID EXEMPLARS" in payload
    assert "shape this technical proposal" in payload
    assert "Final evaluation of WASH programme, Somalia [WON" in payload


def test_eoi_draft_context_is_conditioned_on_exemplars(library):
    analysis = _analysis("EOI for solar energy access evaluation", client="GIZ", location="Ethiopia")
    payload = pw._build_untrusted_context_block(analysis, submission_type="EOI")
    assert "PAST-BID EXEMPLARS" in payload
    assert "shape this expression of interest" in payload
    first = payload.split("Exemplars:", 1)[1].strip().splitlines()[0]
    assert first.startswith("1. EOI solar energy access evaluation")


def test_writer_exemplars_skip_an_empty_analysis(library):
    assert pw._past_bid_exemplars({}, "FULL_PROPOSAL") == ""


def test_proposal_library_loader_returns_rows_with_metadata(monkeypatch):
    import database.airtable_client as ac
    rows = [{"id": "1", "project_title": "A", "won": True, "content_chunk": "x", "metadata": '{"client": "IOM"}'}]
    monkeypatch.setattr(ac, "_all_rows", lambda table, columns: rows)
    out = ac.get_proposal_library()
    assert out[0]["metadata"]["client"] == "IOM" and out[0]["project_title"] == "A"


def test_proposal_library_loader_fails_soft(monkeypatch):
    import database.airtable_client as ac
    def boom(*a, **k):
        raise RuntimeError("no network")
    monkeypatch.setattr(ac, "_all_rows", boom)
    assert ac.get_proposal_library() == []
