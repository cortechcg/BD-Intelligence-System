"""
Extracts real prose from the submitted proposals in the canonical library so new
drafts sound like Cortech's own winning submissions rather than like a
generic consulting template.

extract_style_guide.py already captures the SKELETON of the corpus (which
headings appear, in what order). That told the writer what to call a
section but nothing about how Cortech actually writes one. This pulls the
prose itself: real paragraphs, grouped by section, written to
the style_artifacts table (kind 'voice_exemplars'), which proposal_writer.py
loads per section at draft time.

Purely mechanical — no Claude calls, so it is cheap to re-run whenever the
corpus changes:
  python extract_voice_exemplars.py
  python extract_voice_exemplars.py --docs 12   # widen the sampled corpus

Every excerpt is passed through utils.money_scrub first. Exemplars carrying
figures would teach the model to write figures back in, which is exactly
what the technical proposal must never contain.
"""
import argparse
import re
from pathlib import Path

from docx import Document
from loguru import logger

from utils.money_scrub import strip_monetary_amounts
from utils.proposal_corpus import (
    pdf_blocks,
    pdf_text_has_layer,
    rank_by_date,
    read_pdf_pages,
)

ARTIFACT_KIND = "voice_exemplars"
CORPUS_SUFFIXES = (".docx", ".pdf")

# Checked in order — first match wins, so specific patterns precede the
# generic ones. "understanding" is last because "Introduction" and
# "Background" are catch-alls that would otherwise swallow real
# methodology and profile headings.
SECTION_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    ("cover_letter", (
        "cover letter", "letter of interest", "letter of transmittal",
        "letter of expression", "expression of interest letter",
    )),
    ("executive_summary", ("executive summary", "abstract",)),
    ("org_profile", (
        "organisational profile", "organizational profile", "about cortech",
        "consultant's organisation", "consultants organisation",
        "consultant's organization", "presentation of cortech",
        "our expertise", "firm profile", "company profile", "who we are",
    )),
    ("experience", (
        "previous assignments", "relevant experience", "our experience",
        "relevant project experience", "similar assignments", "track record",
        "past performance", "relevant assignments",
    )),
    ("risk", ("risk",)),
    ("work_plan", (
        "work plan", "workplan", "timeline", "gantt", "schedule",
        "implementation plan", "phasing",
    )),
    ("team", (
        "core personnel", "core experts", "team composition", "proposed team",
        "key experts", "resources in staff", "personnel", "staffing",
        "team structure", "proposed experts",
    )),
    ("qa_ethics", (
        "quality assurance", "quality control", "ethical", "ethics",
        "safeguarding", "do no harm", "data protection", "confidentiality",
    )),
    ("analysis", (
        "sampling", "sample size", "data analysis", "analysis plan",
        "data management", "analytical approach",
    )),
    ("methodology", (
        "methodology", "technical approach", "approach and method",
        "proposed approach", "evaluation design", "study design",
        "survey design", "research design", "data collection",
        "inception", "field work", "fieldwork", "reporting phase",
        "conceptual framework", "theory of change",
    )),
    ("understanding", (
        "understanding of the terms of reference",
        "understanding the terms of reference",
        "understanding of the assignment", "interpretation",
        "scope of work", "introduction", "background", "context",
        "purpose", "objectives",
    )),
]

# Budget/financial headings are skipped outright — no exemplar should ever
# demonstrate how to write about price in a technical proposal.
EXCLUDED_HEADING_TERMS = (
    "budget", "financial", "cost", "price", "fee", "rate card", "annex",
    "table of contents", "abbreviation", "acronym", "declaration",
    "registration", "reference",
)

MIN_PARA_CHARS = 260
MIN_PARA_WORDS = 40
WORDS_PER_DOC = 230
WORDS_PER_SECTION = 430
DOCS_PER_SECTION = 2

_TOC_RE = re.compile(r"\.{4,}|\t")


def _section_for(heading: str) -> str | None:
    h = heading.lower().strip()
    if not h or len(h) > 140:
        return None
    if any(term in h for term in EXCLUDED_HEADING_TERMS):
        return None
    for key, patterns in SECTION_PATTERNS:
        if any(p in h for p in patterns):
            return key
    return None


def _is_prose(text: str) -> bool:
    """Body prose, not a heading, caption, table remnant, or TOC line."""
    t = text.strip()
    if len(t) < MIN_PARA_CHARS or len(t.split()) < MIN_PARA_WORDS:
        return False
    if _TOC_RE.search(t):
        return False
    if t.startswith(("Table ", "Figure ", "Annex ", "Source:", "Note:")):
        return False
    letters = [c for c in t if c.isalpha()]
    if letters and sum(c.isupper() for c in letters) / len(letters) > 0.4:
        return False
    # A paragraph that is mostly digits is a table row flattened into text.
    return sum(c.isdigit() for c in t) / len(t) <= 0.12


def _docx_blocks(docx_path: Path) -> list[tuple[str, str]]:
    """("heading"|"para", text) in document order from explicit Heading styles."""
    doc = Document(str(docx_path))
    blocks: list[tuple[str, str]] = []
    for para in doc.paragraphs:
        text = para.text.strip()
        if not text:
            continue
        kind = "heading" if para.style.name.startswith("Heading") else "para"
        blocks.append((kind, text))
    return blocks


def _pdf_blocks(pdf_path: Path) -> list[tuple[str, str]]:
    """
    Same block shape from a PDF via pdfplumber. Headings here are
    HEURISTIC (line shape, see utils.proposal_corpus.is_pdf_heading), not
    document styles. Returns [] for a scanned PDF with no text layer.
    """
    pages = read_pdf_pages(pdf_path)
    if not pdf_text_has_layer(pages):
        logger.warning(f"Skipping PDF with no text layer: {pdf_path.name}")
        return []
    return pdf_blocks(pages)


def harvest(path: Path) -> dict[str, list[str]]:
    """Section key → prose excerpts found under matching headings."""
    try:
        if path.suffix.lower() == ".pdf":
            blocks = _pdf_blocks(path)
        else:
            blocks = _docx_blocks(path)
    except Exception as e:
        logger.warning(f"Could not open {path.name}: {e}")
        return {}

    found: dict[str, list[str]] = {}
    current: str | None = None
    words_taken: dict[str, int] = {}

    for kind, text in blocks:
        if kind == "heading":
            current = _section_for(text)
            continue
        if current is None or words_taken.get(current, 0) >= WORDS_PER_DOC:
            continue
        if not _is_prose(text):
            continue
        cleaned, _ = strip_monetary_amounts(text)
        if not _is_prose(cleaned):
            continue
        found.setdefault(current, []).append(cleaned)
        words_taken[current] = words_taken.get(current, 0) + len(cleaned.split())

    return found


def corpus_files(proposals_dir: Path) -> list[Path]:
    return sorted(
        f for f in proposals_dir.glob("*")
        if f.is_file()
        and f.suffix.lower() in CORPUS_SUFFIXES
        and not f.name.startswith("~$")
    )


def most_recent(files: list[Path], limit: int) -> list[Path]:
    """
    The `limit` most recent corpus files by REAL date — the YYYYMMDD_
    filename prefix, else a cover-page date. Filesystem mtime is never
    used: after a clone or archive extraction it is checkout time. Files
    with no discoverable date are excluded and each exclusion is logged.
    """
    dated, undated = rank_by_date(files)
    for path in undated:
        logger.warning(
            f"Excluded from recency ranking (no filename or cover-page date): {path.name}"
        )
    for path, d, source in dated[:limit]:
        logger.info(f"  {d.isoformat()} [{source:8}] {path.name}")
    return [path for path, _, _ in dated[:limit]]


def build(corpus: list[Path]) -> dict[str, list[tuple[str, str]]]:
    """Section key → [(source filename, excerpt)], capped per section."""
    by_section: dict[str, list[tuple[str, str]]] = {}
    for path in corpus:
        harvested = harvest(path)
        if not harvested:
            continue
        logger.info(f"  {path.name}: {', '.join(sorted(harvested))}")
        for key, paragraphs in harvested.items():
            bucket = by_section.setdefault(key, [])
            if len({src for src, _ in bucket}) >= DOCS_PER_SECTION:
                continue
            used = sum(len(x.split()) for _, x in bucket)
            if used >= WORDS_PER_SECTION:
                continue
            excerpt = "\n\n".join(paragraphs).strip()
            words = excerpt.split()
            allowance = min(WORDS_PER_DOC, WORDS_PER_SECTION - used)
            if len(words) > allowance:
                excerpt = " ".join(words[:allowance]).rstrip(",;:") + " …"
            bucket.append((path.name, excerpt))
    return by_section


def render_markdown(by_section: dict[str, list[tuple[str, str]]], corpus_size: int) -> str:
    lines = [
        "# Cortech house voice — real excerpts from submitted proposals",
        "",
        f"*Extracted mechanically from {corpus_size} submitted documents in the BD.Cortech "
        "library by extract_voice_exemplars.py. Monetary figures have been stripped.*",
        "",
    ]
    for key in sorted(by_section):
        lines.append(f"<!-- section: {key} -->")
        for source, excerpt in by_section[key]:
            lines.append(f"### {key} — from {source}")
            lines.append("")
            lines.append(excerpt)
            lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Extract Cortech house-voice exemplars from the canonical library"
    )
    parser.add_argument("--docs", type=int, default=18,
                        help="How many of the most recent proposals to sample (default 18)")
    parser.add_argument("--publish", action="store_true",
                        help="Save as the active voice_exemplars artifact (default: dry run, print a summary)")
    args = parser.parse_args()

    from database import bd_db
    from utils.document_source import materialize_corpus

    with bd_db.connect() as conn, materialize_corpus(limit=args.docs * 3, conn=conn) as corpus:
        by_path = {c.path: c for c in corpus}
        files = [c.path for c in corpus if c.path.suffix.lower() in CORPUS_SUFFIXES]
        logger.info(f"Ranking {len(files)} library documents by real date")
        candidates = most_recent(files, args.docs)
        if not candidates:
            logger.error("No dated .docx/.pdf submitted proposals in the library")
            return
        by_section = build(candidates)
        if not by_section:
            logger.error("No usable excerpts found — check heading styles in the corpus")
            return
        content = render_markdown(by_section, len(candidates))
        sources = [by_path[p].document_id for p in candidates]
        words = sum(len(x.split()) for v in by_section.values() for _, x in v)
        logger.info(f"{len(by_section)} sections, ~{words:,} words from {len(sources)} documents")
        if args.publish:
            version = bd_db.publish_style_artifact(conn, ARTIFACT_KIND, content, sources, "extract_voice_exemplars.py")
            logger.success(f"Published voice_exemplars v{version}")
        else:
            logger.info("Dry run: pass --publish to make this the active artifact")


if __name__ == "__main__":
    main()
