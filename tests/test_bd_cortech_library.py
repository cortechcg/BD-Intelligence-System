"""BD.Cortech library: pure-Python tests (classifier, pairs, migration plan, gate, loop, LLM switch)."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from intelligence import document_classifier as dc
from intelligence import training_pairs as tp

ROOT = Path(__file__).resolve().parents[1]


# ── Classifier (real Drive filenames, metadata only) ───────────────────────

@pytest.mark.parametrize("category,filename,folder,doc_type,restricted", [
    ("certificates_registration", "2024-09-06_cortechconsulting_Cortech Consulting Group-Company Registration Certificate.pdf",
     "00 Company Corporate Documents/01 Registration and Licences", "certificate", False),
    ("proposal", "2025-03-01_x_Technical Proposal - Somalia Remuneration Survey.docx", "040 GIZ - Somalia Remuneration Survey", "technical_proposal", False),
    ("proposal", "2025-03-01_x_Financial Proposal - Somalia Remuneration Survey.xlsx", "040 GIZ - Somalia Remuneration Survey", "financial_proposal", True),
    ("contract", "2025-04-02_x_Signed Contract GIZ.pdf", "040 GIZ - Somalia Remuneration Survey", "contract", True),
])
def test_classifier_routes_real_filename_shapes(category, filename, folder, doc_type, restricted):
    c = dc.classify(category, filename, folder)
    assert c.doc_type == doc_type
    assert c.restricted is restricted


def test_corporate_folder_is_not_a_project():
    assert dc.parse_project_folder("00 Company Corporate Documents/04 Audited Accounts and Banking")[0] is None
    assert dc.parse_project_folder("040 GIZ - Somalia Remuneration Survey")[0] == "040"


def test_project_outcome_needs_evidence():
    rows = []
    for name, folder in [("2025-01-01_x_Technical Proposal.docx", "041 IOM - Baseline"),
                         ("2025-02-01_x_Signed Contract.pdf", "041 IOM - Baseline"),
                         ("2025-02-03_x_Inception Report final.docx", "041 IOM - Baseline"),
                         ("2020-01-01_x_Technical Proposal.docx", "042 WFP - Old bid")]:
        rows.append({"category": "", "filename": name, "project_folder": folder, "subject": "",
                     "classification": dc.classify("", name, folder)})
    labels = dc.label_project_outcomes(rows, today=date(2026, 12, 16))
    assert labels["041"]["outcome"] == "won"
    assert labels["042"]["outcome"] == "unknown"


# ── Training pairs ─────────────────────────────────────────────────────────

PROPOSAL = (
    "1. INTRODUCTION\n" + "Cortech understands the health context in Somalia. " * 20 + "\n\n"
    "2. METHODOLOGY AND APPROACH\n" + "We use KIIs and FGDs; budget USD 45,000; mail a@b.com or +252 61 555 1234. " * 12 + "\n"
    "2.1 Sampling Strategy\n" + "Sampling is stratified by district. " * 20 + "\n\n"
    "3. WORK PLAN\n" + "Week one covers inception. " * 30 + "\nANNEX 1: CVs\nJohn Doe"
)


def _doc(**kw):
    base = {"id": "d1", "doc_type": "technical_proposal", "title": "CHW Mapping", "client": "UNICEF",
            "country": "Somalia", "sectors": ["health"], "project_code": "040", "outcome": "won",
            "extracted_text": PROPOSAL, "restricted": False}
    base.update(kw)
    return base


def test_sections_merge_subheadings_and_skip_annexes():
    labels = [s.label for s in tp.split_sections(PROPOSAL)]
    assert labels[:3] == ["understanding", "methodology", "work_plan"]
    pairs = tp.build_pairs(_doc())
    assert {p.section_label for p in pairs} == {"understanding", "methodology", "work_plan"}


def test_pairs_redact_money_and_contacts():
    method = next(p for p in tp.build_pairs(_doc()) if p.section_label == "methodology")
    assert "45,000" not in method.response and "a@b.com" not in method.response and "555 1234" not in method.response
    assert method.quality_flags["redactions"]["money"] > 0


def test_restricted_and_lost_documents():
    assert tp.build_pairs(_doc(restricted=True)) == []
    assert all(p.weight == 0 for p in tp.build_pairs(_doc(outcome="lost")))


def test_split_is_per_project_and_deterministic():
    assert tp.assign_split("040") == tp.assign_split("040")
    splits = {p.split for p in tp.build_pairs(_doc())}
    assert len(splits) == 1
    counts = {s: 0 for s in ("train", "eval", "test")}
    for i in range(2000):
        counts[tp.assign_split(f"P{i}")] += 1
    assert 120 < counts["eval"] < 280 and 50 < counts["test"] < 160


def test_export_jsonl_drops_zero_weight(tmp_path):
    pairs = tp.build_pairs(_doc()) + tp.build_pairs(_doc(id="d2", project_code="041", outcome="lost"))
    manifest = tp.export_jsonl(pairs, tmp_path, 1)
    assert manifest["counts"]["skipped_zero_weight"] == 3
    first = json.loads((tmp_path / "v0001" / f"{pairs[0].split}.jsonl").read_text().splitlines()[0])
    assert [m["role"] for m in first["messages"]] == ["system", "user", "assistant"]


@pytest.mark.parametrize("kw,expected", [
    ({"new_pairs": 400, "total_train_pairs": 300, "days_since_last_run": None}, False),
    ({"new_pairs": 600, "total_train_pairs": 600, "days_since_last_run": None}, True),
    ({"new_pairs": 160, "total_train_pairs": 900, "days_since_last_run": 10}, True),
    ({"new_pairs": 10, "total_train_pairs": 900, "days_since_last_run": 10, "new_won_proposals": 5}, True),
    ({"new_pairs": 25, "total_train_pairs": 900, "days_since_last_run": 95}, True),
    ({"new_pairs": 5, "total_train_pairs": 900, "days_since_last_run": 200}, False),
])
def test_training_trigger(kw, expected):
    assert tp.should_trigger_training(**kw).should_train is expected


# ── Migration plan (offline) ───────────────────────────────────────────────

def test_migration_plan_dedups_and_sets_lifecycle():
    from scripts import migrate_documents_to_library as m

    recs = [
        m.SourceRecord(source="manifest", filename="2025-03-01_x_Technical Proposal - Survey.docx", project_folder="040 GIZ - Survey"),
        m.SourceRecord(source="manifest", filename="2025-03-02_y_Technical Proposal - Survey (1).docx", project_folder="040 GIZ - Survey"),
        m.SourceRecord(source="manifest", filename="2025-03-01_x_Financial Proposal.xlsx", project_folder="040 GIZ - Survey"),
        m.SourceRecord(source="manifest", filename="2024-02-26_x_service-license.pdf", category="certificates_registration",
                       project_folder="00 Company Corporate Documents/01 Registration and Licences"),
    ]
    planned, _ = m.plan(recs, today=date(2026, 12, 16))
    assert planned[1].duplicate_of
    assert planned[0].lifecycle == "submitted" and planned[3].lifecycle == "reference"
    payload = planned[2].document_payload("00000000-0000-0000-0000-000000000001", "a" * 64, "secret numbers")
    assert payload["restricted"] is True and payload["extracted_text"] is None
    assert payload["origin"] == "drive_import"
    summary = m.summarise(planned, {})
    assert summary["cortech_documents"] == 3


def test_migration_refuses_writes_without_confirmation(monkeypatch):
    from scripts import migrate_documents_to_library as m

    monkeypatch.delenv("BD_CORTECH_MIGRATION_CONFIRM", raising=False)
    with pytest.raises(SystemExit):
        m.require_confirmation()
    with pytest.raises(SystemExit):
        m.main(["--manifest", "x.csv", "--apply"])


# ── Eval gate and learning-loop helpers ────────────────────────────────────

def _row(output, reference="Cortech will run a mixed-methods baseline across five districts with KIIs and FGDs " * 3):
    return {"prompt": [{"role": "user", "content": "Write the methodology for 5 districts"}],
            "reference": reference, "output": output}


def test_eval_gate_passes_good_and_blocks_money():
    from training import eval_gate

    good = [_row("Cortech will run a mixed-methods baseline across five districts with KIIs and FGDs " * 4)]
    weak = [_row("A generic survey approach will be applied with standard tools and analysis " * 4)]
    assert eval_gate.evaluate(good, weak).passed
    money = [_row("Cortech will run the baseline for USD 45,000 across five districts with KIIs and FGDs " * 4)]
    result = eval_gate.evaluate(money, weak)
    assert not result.passed and result.money_leaks == 1


def test_eval_gate_flags_invented_numbers_and_regression():
    from training import eval_gate

    invented = [_row("Cortech will interview 412 households in 37 villages using KIIs and FGDs " * 3)]
    assert not eval_gate.evaluate(invented, []).passed
    good = [_row("Cortech will run a mixed-methods baseline across five districts with KIIs and FGDs " * 4)]
    assert not eval_gate.evaluate(good, [], previous=good, panel_candidate=6.0, panel_baseline=8.0).passed


def test_learning_loop_pure_helpers():
    from scripts import bd_cortech_learning_loop as loop

    assert loop.next_version([]) == 1 and loop.next_version([1, 4]) == 5
    action, rows = loop.pairs_for_event({"event": "became_eligible"}, {**_doc(), "training_eligible": True})
    assert action == "insert" and rows and all("pair_hash" in r for r in rows)
    assert loop.pairs_for_event({"event": "outcome_changed"}, None)[0] == "sync"
    assert loop.pairs_for_event({"event": "became_eligible"}, _doc(restricted=True))[0] == "skip"
    versions = [{"version": "v1", "status": "retired", "deployed_at": "2026-01-01"},
                {"version": "v2", "status": "deployed", "deployed_at": "2026-03-01"},
                {"version": "v0", "status": "retired", "deployed_at": "2025-06-01"}]
    assert loop.choose_rollback_target(versions)["version"] == "v1"


# ── LLM provider switch ────────────────────────────────────────────────────

def test_llm_defaults_to_hosted(monkeypatch):
    import utils.llm as llm

    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    assert llm.routes_to_bd_cortech("proposal_section:methodology") is False


def test_llm_routes_and_falls_back(monkeypatch):
    import config
    import utils.llm as llm
    import utils.observability as obs

    monkeypatch.setattr(obs, "assert_under_spend_cap", lambda: None)
    monkeypatch.setattr(obs, "record_usage", lambda *a, **k: None)
    monkeypatch.setattr(llm, "routes_to_bd_cortech", lambda stage: stage.startswith("proposal_section"))
    local = SimpleNamespace(content=[SimpleNamespace(type="text", text="local")], usage=None, stop_reason="end_turn")
    monkeypatch.setattr(llm, "_complete_bd_cortech", lambda *a, **k: local)
    out = llm.complete(model="claude", messages=[{"role": "user", "content": "x"}], stage="proposal_section:methodology")
    assert llm.get_text(out) == "local"

    def boom(*a, **k):
        raise TimeoutError("ollama asleep")

    hosted = SimpleNamespace(content=[SimpleNamespace(type="text", text="hosted")], usage=None, stop_reason="end_turn")
    monkeypatch.setattr(llm, "_complete_bd_cortech", boom)
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **k: hosted))
    monkeypatch.setattr(llm, "get_anthropic_client", lambda *a, **k: client)
    out = llm.complete(model="claude", messages=[{"role": "user", "content": "x"}], stage="proposal_section:methodology")
    assert llm.get_text(out) == "hosted"


def test_to_openai_messages_flattens_blocks():
    import utils.llm as llm

    msgs = llm.to_openai_messages([{"role": "user", "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}],
                                  system=[{"type": "text", "text": "sys"}])
    assert msgs[0] == {"role": "system", "content": "sys"}
    assert "a" in msgs[1]["content"] and "b" in msgs[1]["content"]


# ── Repo stays code only ───────────────────────────────────────────────────

def test_repo_holds_no_document_folders_or_extracts():
    assert not (ROOT / "data").exists()
    assert not (ROOT / "sync_source_documents.py").exists()
    assert not list((ROOT / "intelligence").glob("style_guides/*.md"))


def test_no_code_reads_local_data_folders():
    offenders = []
    for path in ROOT.rglob("*.py"):
        if any(part in {"venv", ".venv", "tests", "node_modules"} for part in path.parts):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for needle in ('Path("data/proposals")', 'Path("data/cvs")', 'Path("./data")', '"git", "ls-files", "data/'):
            if needle in text:
                offenders.append(f"{path.relative_to(ROOT)}: {needle}")
    assert offenders == []


# ── SQL static checks ──────────────────────────────────────────────────────

def _sql(name):
    return (ROOT / "sql" / "bd_cortech" / name).read_text()


def test_core_sql_is_portable_and_enforces_one_copy():
    sql = _sql("001_bd_cortech_library.sql")
    code = "\n".join(l for l in sql.splitlines() if not l.strip().startswith("--"))
    for token in ("auth.", "storage.", "service_role", "anon", "authenticated", "DROP TABLE", "TRUNCATE"):
        assert token not in code, token
    assert "content_hash TEXT UNIQUE REFERENCES public.document_objects(content_hash)" in code
    assert "supersedes_id UUID UNIQUE REFERENCES public.cortech_documents(id)" in code
    assert "training_eligible BOOLEAN GENERATED ALWAYS AS" in code
    assert code.count("SECURITY DEFINER") >= 12
    assert "CREATE OR REPLACE VIEW public.bd_integrity_issues" in code
    assert "USING hnsw (embedding vector_cosine_ops)" in code


def test_supabase_compat_is_separate():
    sql = _sql("002_supabase_compat.sql")
    assert "GRANT bd_admin TO service_role" in sql
    assert "REVOKE INSERT, UPDATE, DELETE, TRUNCATE" in sql
    legacy = _sql("003_legacy_links.sql")
    assert "Drive import index only" in legacy and "DROP" not in legacy


def test_match_proposals_migration_is_idempotent():
    sql = (ROOT / "supabase_migration_match_proposals.sql").read_text()
    assert "CREATE TABLE IF NOT EXISTS" in sql.upper().replace("  ", " ") or "create table if not exists" in sql.lower()
    assert "create or replace function" in sql.lower()


# ── Email ingest decisions (no network) ────────────────────────────────────

@pytest.mark.parametrize("filename,subject,doc_type", [
    ("Cortech Technical Proposal - Baseline Survey.pdf", "Submission", "technical_proposal"),
    ("Financial Proposal_Cortech.xlsx", "", "financial_proposal"),
    ("EOI - Third Party Monitoring.docx", "", "eoi"),
    ("Signed Contract IOM 2026.pdf", "", "contract"),
    ("KRA Tax Compliance Certificate.pdf", "", "certificate"),
    ("ISO 9001 certificate.pdf", "", "certificate"),
    ("scan0001.pdf", "Notification of Award - Cortech", "contract"),
])
def test_email_ingest_accepts_only_library_types(filename, subject, doc_type):
    from scripts.bd_email_ingest import decide
    d = decide(filename, subject, "application/pdf", 1000)
    assert d.accept and d.doc_type == doc_type


@pytest.mark.parametrize("filename,subject", [
    ("Terms of Reference - Endline Evaluation.pdf", "ToR"),
    ("TOR_Baseline_Somalia.docx", ""),
    ("RFP-2026-014.pdf", "Request for Proposals"),
    ("ITB Construction Supervision.pdf", ""),
    ("image001.png", ""),
    ("invite.ics", ""),
    ("notes.pdf", "Lunch on Friday"),
])
def test_email_ingest_skips_tors_and_noise(filename, subject):
    from scripts.bd_email_ingest import decide
    assert not decide(filename, subject, "", 1000).accept


def test_email_ingest_dry_run_with_fake_gmail():
    from scripts import bd_email_ingest as ingest

    class FakeGmail:
        def message_ids(self, query, after, limit):
            assert "has:attachment" in query
            yield "m1"

        def message(self, mid):
            return {"id": mid, "threadId": "t1", "from": "Cortech <info@cortechcgl.com>", "to": ["procurement@client.org"],
                    "subject": "Docs", "date": "2026-12-10T09:00:00+00:00",
                    "parts": [{"filename": "Technical Proposal.pdf", "mimeType": "application/pdf", "attachmentId": "a1", "size": 10},
                              {"filename": "ToR Endline.pdf", "mimeType": "application/pdf", "attachmentId": "a2", "size": 10}]}

    out = ingest.run(apply=False, days=7, limit=10, gmail=FakeGmail())
    assert [w["type"] for w in out["would_stage"]] == ["technical_proposal"]
    assert any("ToR" in k for k in out["skipped"])


def test_ingestion_sql_is_portable_and_scoped():
    sql = _sql("004_ingestion_and_access.sql")
    code = "\n".join(l for l in sql.splitlines() if not l.strip().startswith("--"))
    for token in ("auth.", "storage.", "service_role", "anon"):
        assert token not in code
    assert "'pending_review'" in code and "expires_at <= created_at + INTERVAL '5 minutes'" in code
    assert "bd_audit_log is append-only" in code
    assert "'tor'" not in code.lower()


# ── Inbox findings (16 Dec): allow-list, noise, zips, drafts, re-sends, restricted ──

def test_email_ingest_allow_list_and_noise():
    from scripts.bd_email_ingest import message_is_noise, plan_message, sender_allowed
    assert sender_allowed("cortechconsulting <cortechconsultinggroup@gmail.com>")
    assert sender_allowed("Aden <aden.diis@cortechcgl.com>") and sender_allowed("ianluke4@gmail.com")
    assert not sender_allowed("Ajeeb <Ajeeb.Al-Mamari@medeor.de>")
    assert message_is_noise("bookings@sizemorechauffeurs.com", "Chauffeur Services for Visiting Project Teams")
    assert message_is_noise("Mishack <m@gmail.com>", "Expression of Interest - Enumerator and Research Assistant Opportunities")
    assert message_is_noise("cortech <info@cortechcgl.com>", "Final Invoice - End-of-Project Evaluation")
    assert message_is_noise("Google <no-reply@accounts.google.com>", "Security alert")
    assert not message_is_noise("cortech <info@cortechcgl.com>", "Re: Notification of Intention of award - Anticipatory Action Pilot")
    pdf = {"filename": "Technical Proposal.pdf", "mimeType": "application/pdf", "attachmentId": "a", "size": 10}
    keep, skipped = plan_message({"id": "m", "threadId": "t", "from": "x@outside.org", "subject": "Proposal",
                                  "labels": ["INBOX"], "parts": [pdf]}, {})
    assert keep == [] and skipped == {"sender not on the allow-list": 1}


def test_email_ingest_drafts_are_versions_and_sent_wins():
    from scripts.bd_email_ingest import plan_message
    tp = {"filename": "Technical Proposal v3.pdf", "mimeType": "application/pdf", "attachmentId": "a", "size": 10}
    fp = {"filename": "Financial Proposal.xlsx", "mimeType": "application/vnd.ms-excel", "attachmentId": "b", "size": 10}
    draft = {"id": "d", "threadId": "t1", "from": "info@cortechcgl.com", "subject": "Submission", "labels": ["DRAFT"], "parts": [tp, fp]}
    keep, skipped = plan_message(draft, {"t1": {"technical_proposal"}})
    assert keep == [] and skipped["draft: a sent version exists in the thread"] == 1
    assert skipped["draft of a type that is only kept once sent"] == 1
    keep, _ = plan_message(draft, {})
    assert [d.doc_type for _, d in keep] == ["technical_proposal"]


def test_email_ingest_zip_resend_and_restricted():
    import io
    import zipfile
    from scripts.bd_email_ingest import clean_filename, decide, expand_zip
    assert decide("Submission bundle.zip", "", "application/zip", 20 * 1024 * 1024).doc_type == "archive"
    assert not decide("Huge.zip", "", "application/zip", 30 * 1024 * 1024).accept
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Bundle/Technical Proposal.pdf", b"tp")
        zf.writestr("__MACOSX/._x", b"junk")
        zf.writestr("Bundle/", b"")
    assert [n for n, _ in expand_zip(buf.getvalue())] == ["Bundle/Technical Proposal.pdf"]
    assert clean_filename("Technical Proposal (1).pdf") == "Technical Proposal.pdf"
    assert clean_filename("EOI - Copy.docx") == "EOI.docx"
    assert decide("KRA Tax Compliance Certificate.pdf").restricted
    assert decide("Financial Proposal.xlsx").restricted and decide("Signed Contract.pdf").restricted
    assert not decide("ISO 9001 certificate.pdf").restricted and not decide("Technical Proposal.pdf").restricted


def test_restricted_classes_include_cvs_budgets_bank_tax():
    from intelligence.document_classifier import classify
    for name in ("John Doe CV.pdf", "Project budget 2026.xlsx", "Bank statement March.pdf", "Invoice 0042.pdf",
                 "KRA PIN certificate.pdf", "Tax Compliance Certificate 2026.pdf", "Financial Proposal.pdf", "Contract.pdf"):
        assert classify("", name).restricted, name
    for name in ("Technical Proposal.pdf", "ISO 9001 certificate.pdf", "Inception Report.docx"):
        assert not classify("", name).restricted, name
