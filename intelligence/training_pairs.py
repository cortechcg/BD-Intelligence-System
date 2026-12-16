"""Turn Cortech documents into BD.Cortech training pairs.

Pipeline for one document (text already extracted and stored on
cortech_documents.extracted_text):

    split_sections -> label_section -> redact -> build_pairs -> assign_split

Pairs are instruction/response examples in chat format: the instruction
describes the assignment and the section to write, the response is the text
Cortech actually submitted. No LLM is called here, so pair generation is free,
deterministic and testable; it runs wherever the learning loop runs (laptop,
always-on box or an Oracle VM, since it needs no model).

Rules that keep the data safe:
- restricted documents (financial proposals, contracts, bank files) never
  produce pairs;
- money, emails, phone numbers and ID numbers are redacted from every text;
- lost bids are not SFT targets (weight 0); they are kept only for optional
  preference pairs;
- the split is decided per project, so no section of a held-out project
  leaks into training.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from utils.money_scrub import redact_monetary_amounts
from utils.proposal_corpus import is_pdf_heading

GENERATOR_VERSION = "v1"

SYSTEM_PROMPT = (
    "You are BD.Cortech, the proposal writer of Cortech Consulting Group, a development-sector "
    "consultancy working across Somalia, Kenya and East Africa. Write clear, specific, "
    "ToR-grounded proposal text in Cortech's house style: plain professional English, short "
    "paragraphs, numbered steps and tables where they help, no marketing filler. Use only the "
    "facts given. Never invent contracts, clients, figures, dates or staff. Never include prices "
    "or fees in a technical proposal."
)

# Section labels shared with document_chunks.section_label.
SECTION_PATTERNS: tuple[tuple[str, str], ...] = (
    ("cover_letter", r"cover(ing)? letter|letter of (submission|transmittal)|submission letter"),
    ("executive_summary", r"executive summary|summary of (the )?proposal"),
    ("understanding", r"understanding|background|context|introduction|problem statement|situation analysis|rationale"),
    ("comments_on_tor", r"comments? on (the )?(tor|terms of reference)|observations on (the )?tor"),
    ("objectives_scope", r"objectives?|scope of (work|services|the assignment)|purpose of the assignment"),
    ("methodology", r"methodolog|approach|technical approach|design|sampling|data collection|analysis plan|conceptual framework|evaluation (questions|matrix)"),
    ("work_plan", r"work ?plan|workplan|timeline|time ?frame|schedule|gantt|implementation plan|activities"),
    ("deliverables", r"deliverables?|outputs?|reporting"),
    ("team", r"team|personnel|staffing|key experts?|roles and responsibilities|management structure"),
    ("quality_assurance", r"quality (assurance|control)|\bqa\b"),
    ("risk", r"risks?|mitigation|assumptions"),
    ("ethics_safeguarding", r"ethic|safeguard|psea|do no harm|data protection|confidentiality|consent"),
    ("experience", r"experience|track record|previous (work|assignments)|past performance|references|similar assignments|corporate (profile|capacity)|company profile|about (us|cortech)"),
    ("annex", r"annex|appendix|attachment|curriculum vitae|\bcv\b"),
)
SECTION_LABELS = tuple(label for label, _ in SECTION_PATTERNS) + ("other",)

# Sections worth teaching. Annexes and "other" are noise for a writer model.
TRAINABLE_SECTIONS = {
    "executive_summary", "understanding", "comments_on_tor", "objectives_scope", "methodology",
    "work_plan", "deliverables", "team", "quality_assurance", "risk", "ethics_safeguarding",
    "experience", "cover_letter",
}

SECTION_TITLES = {
    "cover_letter": "Cover Letter",
    "executive_summary": "Executive Summary",
    "understanding": "Understanding of the Assignment",
    "comments_on_tor": "Comments on the Terms of Reference",
    "objectives_scope": "Objectives and Scope of Work",
    "methodology": "Methodology and Technical Approach",
    "work_plan": "Work Plan and Timeline",
    "deliverables": "Deliverables and Reporting",
    "team": "Team Composition and Key Experts",
    "quality_assurance": "Quality Assurance",
    "risk": "Risks and Mitigation",
    "ethics_safeguarding": "Ethics, Safeguarding and Data Protection",
    "experience": "Relevant Experience",
}

MIN_SECTION_CHARS = 400
MAX_RESPONSE_CHARS = 12_000      # about 3k tokens; fits an 8k training context
EVAL_PERCENT = 10
TEST_PERCENT = 5
OUTCOME_WEIGHTS = {"won": 1.0, "pending": 0.8, "unknown": 0.7, "lost": 0.0}

_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE = re.compile(r"(?<!\w)(?:\+|00)?\d[\d\s().-]{7,}\d(?!\w)")
_ID_NUMBER = re.compile(r"\b(?:passport|national id|id no\.?|id number|kra pin|pin no\.?)\s*[:#]?\s*[A-Z0-9-]{5,}\b", re.I)
_BANK = re.compile(r"\b(?:iban|swift|bic|account (?:no\.?|number)|a/c)\s*[:#]?\s*[A-Z0-9 -]{6,}\b", re.I)
_MD_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_NUMBERED = re.compile(r"^\s*(?:\d+(?:\.\d+){0,3}\.?|[A-Z]\.|[IVX]+\.)\s+\S")


@dataclass
class Section:
    heading: str
    label: str
    text: str
    index: int


@dataclass
class TrainingPair:
    task: str
    instruction: str
    response: str
    input: str = ""
    system_prompt: str = SYSTEM_PROMPT
    pair_kind: str = "sft"
    rejected_response: str | None = None
    source_document_id: str | None = None
    project_code: str | None = None
    section_label: str | None = None
    outcome: str = "unknown"
    weight: float = 1.0
    split: str = "train"
    synthetic: bool = False
    generator_version: str = GENERATOR_VERSION
    quality_flags: dict = field(default_factory=dict)

    @property
    def pair_hash(self) -> str:
        raw = "\x1f".join((self.task, self.instruction, self.input, self.response))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def as_row(self) -> dict:
        row = asdict(self)
        row["pair_hash"] = self.pair_hash
        return row

    def as_chat(self) -> dict:
        user = self.instruction if not self.input else f"{self.instruction}\n\n{self.input}"
        return {
            "messages": [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": user},
                {"role": "assistant", "content": self.response},
            ],
            "meta": {
                "pair_hash": self.pair_hash,
                "task": self.task,
                "section": self.section_label,
                "project": self.project_code,
                "outcome": self.outcome,
                "weight": self.weight,
                "split": self.split,
            },
        }


# ── Redaction ─────────────────────────────────────────────────────────────

def redact(text: str) -> tuple[str, dict]:
    """Remove money, contact details, bank and ID numbers. Returns (text, counts)."""
    counts = {"money": 0, "email": 0, "phone": 0, "id": 0, "bank": 0}
    cleaned, removed = redact_monetary_amounts(text or "")
    counts["money"] = len(removed)

    def _sub(pattern: re.Pattern, marker: str, key: str, value: str) -> str:
        found = pattern.findall(value)
        counts[key] += len(found)
        return pattern.sub(marker, value)

    cleaned = _sub(_BANK, "[BANK DETAILS REMOVED]", "bank", cleaned)
    cleaned = _sub(_ID_NUMBER, "[ID REMOVED]", "id", cleaned)
    cleaned = _sub(_EMAIL, "[EMAIL]", "email", cleaned)
    cleaned = _sub(_PHONE, "[PHONE]", "phone", cleaned)
    return cleaned, counts


# ── Sectioning ─────────────────────────────────────────────────────────────

def label_section(heading: str) -> str:
    h = re.sub(r"^\s*(?:\d+(?:\.\d+)*\.?|[A-Z]\.|[IVX]+\.)\s*", "", heading or "").casefold()
    for label, pattern in SECTION_PATTERNS:
        if re.search(pattern, h):
            return label
    return "other"


def _is_heading(line: str) -> str | None:
    md = _MD_HEADING.match(line)
    if md:
        return md.group(1).strip()
    stripped = line.strip()
    if is_pdf_heading(stripped):
        return stripped
    return None


def split_sections(text: str) -> list[Section]:
    """Split extracted text at headings. Subheadings stay inside their section
    when they map to the same label, so a methodology with ten sub-steps is
    one training example, not ten fragments."""
    lines = (text or "").replace("\r\n", "\n").split("\n")
    sections: list[Section] = []
    heading, label, buffer = "Preamble", "other", []

    def flush() -> None:
        body = "\n".join(buffer).strip()
        if body:
            sections.append(Section(heading=heading, label=label, text=body, index=len(sections)))

    for line in lines:
        found = _is_heading(line)
        if found:
            new_label = label_section(found)
            if new_label not in ("other", label):
                flush()
                heading, label, buffer = found, new_label, []
                continue
            buffer.append(found)
            continue
        buffer.append(line)
    flush()
    return _merge_same_label(sections)


def _merge_same_label(sections: list[Section]) -> list[Section]:
    merged: list[Section] = []
    for section in sections:
        if merged and merged[-1].label == section.label and section.label != "other":
            merged[-1].text = f"{merged[-1].text}\n\n{section.heading}\n{section.text}".strip()
        else:
            merged.append(Section(section.heading, section.label, section.text, len(merged)))
    return merged


def chunk_for_embedding(sections: Iterable[Section], max_chars: int = 1800, overlap: int = 200) -> list[dict]:
    """Chunks for document_chunks. Splits long sections on paragraph breaks."""
    chunks: list[dict] = []
    for section in sections:
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", section.text) if p.strip()]
        current = ""
        for paragraph in paragraphs:
            if current and len(current) + len(paragraph) + 2 > max_chars:
                chunks.append(_chunk(section, current, len(chunks)))
                current = current[-overlap:] + "\n\n" + paragraph if overlap else paragraph
            else:
                current = f"{current}\n\n{paragraph}" if current else paragraph
        if current:
            chunks.append(_chunk(section, current, len(chunks)))
    return chunks


def _chunk(section: Section, content: str, index: int) -> dict:
    content = content.strip()[:6000]
    return {
        "chunk_index": index,
        "section_label": section.label,
        "heading": section.heading[:300],
        "content": content,
        "token_estimate": max(1, len(content) // 4),
        "content_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
    }


# ── Splits and weights ─────────────────────────────────────────────────────

def assign_split(project_key: str | None, document_id: str | None = None) -> str:
    """Deterministic per project: the same project is always in the same split."""
    key = (project_key or document_id or "unknown").strip().lower()
    bucket = int(hashlib.sha256(key.encode("utf-8")).hexdigest(), 16) % 100
    if bucket < EVAL_PERCENT:
        return "eval"
    if bucket < EVAL_PERCENT + TEST_PERCENT:
        return "test"
    return "train"


def outcome_weight(outcome: str) -> float:
    return OUTCOME_WEIGHTS.get((outcome or "unknown").lower(), 0.7)


# ── Pair building ──────────────────────────────────────────────────────────

def _context_lines(doc: dict) -> str:
    parts = [f"Assignment: {doc.get('title') or 'Not stated'}"]
    for key, label in (("client", "Client"), ("donor", "Donor"), ("country", "Country"),
                       ("tender_reference", "Tender reference")):
        if doc.get(key):
            parts.append(f"{label}: {doc[key]}")
    sectors = doc.get("sectors") or []
    if sectors:
        parts.append("Sectors: " + ", ".join(str(s).replace("_", " ") for s in sectors))
    return "\n".join(parts)


def _words(text: str) -> int:
    return len(re.findall(r"\w+", text or ""))


def _round_words(n: int) -> int:
    return max(100, int(round(n / 50.0)) * 50)


def build_pairs(doc: dict, tor_text: str | None = None) -> list[TrainingPair]:
    """All training pairs for one cortech_documents row (dict with extracted_text).

    doc keys used: id, doc_type, title, client, donor, country, sectors,
    tender_reference, project_code, outcome, restricted, extracted_text.
    """
    if doc.get("restricted"):
        return []
    doc_type = doc.get("doc_type")
    text = doc.get("extracted_text") or ""
    if len(text) < MIN_SECTION_CHARS:
        return []
    outcome = (doc.get("outcome") or "unknown").lower()
    weight = outcome_weight(outcome)
    split = assign_split(doc.get("project_code"), str(doc.get("id") or ""))
    context = _context_lines(doc)
    tor_block = ""
    if tor_text:
        tor_clean, _ = redact(tor_text)
        tor_block = "Terms of Reference (excerpt):\n" + tor_clean.strip()[:4000]
    common = dict(
        source_document_id=str(doc.get("id") or "") or None,
        project_code=doc.get("project_code"),
        outcome=outcome,
        weight=weight,
        split=split,
    )
    pairs: list[TrainingPair] = []

    if doc_type == "technical_proposal":
        for section in split_sections(text):
            if section.label not in TRAINABLE_SECTIONS or len(section.text) < MIN_SECTION_CHARS:
                continue
            response, counts = redact(section.text)
            response = response[:MAX_RESPONSE_CHARS].strip()
            title = SECTION_TITLES.get(section.label, section.heading)
            task = "cover_letter" if section.label == "cover_letter" else (
                "executive_summary" if section.label == "executive_summary" else "section_draft")
            instruction = (
                f"Write the \"{title}\" section of Cortech Consulting Group's technical proposal "
                f"(about {_round_words(_words(response))} words).\n\n{context}"
            )
            pairs.append(TrainingPair(
                task=task, instruction=instruction, input=tor_block, response=response,
                section_label=section.label, quality_flags={"redactions": counts, "heading": section.heading[:120]},
                **common,
            ))
    elif doc_type == "eoi":
        response, counts = redact(text)
        response = response[:MAX_RESPONSE_CHARS].strip()
        instruction = (
            "Write Cortech Consulting Group's Expression of Interest for this assignment, covering "
            "firm profile, relevant experience and proposed approach "
            f"(about {_round_words(_words(response))} words).\n\n{context}"
        )
        pairs.append(TrainingPair(task="eoi_draft", instruction=instruction, input=tor_block,
                                  response=response, section_label="eoi",
                                  quality_flags={"redactions": counts}, **common))
    elif doc_type == "cv":
        pairs.extend(_cv_pairs(doc, text, common))
    elif doc_type == "deliverable":
        for section in split_sections(text):
            if section.label not in {"methodology", "understanding", "work_plan", "risk", "ethics_safeguarding"}:
                continue
            if len(section.text) < MIN_SECTION_CHARS:
                continue
            response, counts = redact(section.text)
            instruction = (
                f"Write the \"{SECTION_TITLES.get(section.label, section.heading)}\" section of an inception "
                f"report for this assignment, in Cortech's house style.\n\n{context}"
            )
            pairs.append(TrainingPair(task="section_draft",
                                      instruction=instruction, response=response[:MAX_RESPONSE_CHARS].strip(),
                                      section_label=section.label, quality_flags={"redactions": counts, "source": "deliverable"},
                                      **common))
    return [p for p in pairs if p.response and _words(p.response) >= 60]


_CV_PROFILE = re.compile(r"^(professional )?(profile|summary|personal statement|career summary|key qualifications)\b", re.I)


def _cv_pairs(doc: dict, text: str, common: dict) -> list[TrainingPair]:
    """CV -> role summary, using the CV's own profile paragraph as the answer."""
    sections = split_sections(text)
    profile = next((s for s in sections if _CV_PROFILE.match(s.heading.strip())), None)
    if not profile or len(profile.text) < 200:
        return []
    body = "\n\n".join(s.text for s in sections if s is not profile)
    body, _ = redact(body)
    response, counts = redact(profile.text)
    role = doc.get("role_title") or "the proposed role"
    instruction = (
        f"Summarise this consultant's CV as a short expert profile for {role} in a Cortech technical "
        "proposal: years of experience, core expertise, countries and most relevant assignments."
    )
    return [TrainingPair(task="cv_summary", instruction=instruction, input=body[:6000],
                         response=response[:3000].strip(), section_label="cv_profile",
                         quality_flags={"redactions": counts}, **{**common, "weight": 1.0})]


def build_preference_pairs(winner: TrainingPair, loser_text: str) -> TrainingPair | None:
    """Same task, winning text preferred over a losing or pre-upgrade draft (DPO/ORPO)."""
    rejected, _ = redact(loser_text or "")
    rejected = rejected[:MAX_RESPONSE_CHARS].strip()
    if not rejected or rejected == winner.response:
        return None
    return TrainingPair(
        task=winner.task, instruction=winner.instruction, input=winner.input,
        response=winner.response, rejected_response=rejected, pair_kind="preference",
        source_document_id=winner.source_document_id, project_code=winner.project_code,
        section_label=winner.section_label, outcome=winner.outcome, weight=winner.weight,
        split=winner.split,
    )


# ── Dataset versions and the training trigger ──────────────────────────────

def export_jsonl(pairs: Iterable[TrainingPair], out_dir: Path, version: int) -> dict:
    """Write train/eval/test JSONL for one dataset version. Returns counts and a hash."""
    out_dir = Path(out_dir) / f"v{version:04d}"
    out_dir.mkdir(parents=True, exist_ok=True)
    handles = {s: (out_dir / f"{s}.jsonl").open("w", encoding="utf-8") for s in ("train", "eval", "test")}
    digest = hashlib.sha256()
    counts = {"train": 0, "eval": 0, "test": 0, "skipped_zero_weight": 0}
    try:
        for pair in sorted(pairs, key=lambda p: p.pair_hash):
            if pair.pair_kind == "sft" and pair.weight <= 0:
                counts["skipped_zero_weight"] += 1
                continue
            line = json.dumps(pair.as_chat(), ensure_ascii=False)
            handles[pair.split].write(line + "\n")
            digest.update(line.encode("utf-8"))
            counts[pair.split] += 1
    finally:
        for handle in handles.values():
            handle.close()
    manifest = {
        "version": version,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "generator_version": GENERATOR_VERSION,
        "counts": counts,
        "sha256": digest.hexdigest(),
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


@dataclass
class TriggerDecision:
    should_train: bool
    reason: str


def should_trigger_training(
    *,
    new_pairs: int,
    total_train_pairs: int,
    days_since_last_run: float | None,
    new_won_proposals: int = 0,
    pair_threshold: int = 150,
    won_threshold: int = 5,
    max_days: int = 90,
    min_train_pairs: int = 500,
    min_new_for_schedule: int = 20,
) -> TriggerDecision:
    """Train when enough new material has arrived, or on a quarterly schedule.

    Never trains below min_train_pairs total (too little data to beat the base
    model) and never re-trains on a schedule with nothing new.
    """
    if total_train_pairs < min_train_pairs:
        return TriggerDecision(False, f"only {total_train_pairs} training pairs; need {min_train_pairs}")
    if days_since_last_run is None:
        return TriggerDecision(True, "first run: corpus is above the minimum size")
    if new_pairs >= pair_threshold:
        return TriggerDecision(True, f"{new_pairs} new pairs since the last run (threshold {pair_threshold})")
    if new_won_proposals >= won_threshold:
        return TriggerDecision(True, f"{new_won_proposals} newly won proposals (threshold {won_threshold})")
    if days_since_last_run >= max_days and new_pairs >= min_new_for_schedule:
        return TriggerDecision(True, f"{int(days_since_last_run)} days since the last run with {new_pairs} new pairs")
    return TriggerDecision(False, f"{new_pairs} new pairs, {new_won_proposals} new wins, "
                                  f"{int(days_since_last_run)} days since last run: below every threshold")
