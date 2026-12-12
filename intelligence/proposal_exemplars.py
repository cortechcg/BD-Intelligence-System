"""Learn from Cortech's own past technical proposals and EOIs.

The proposal library (Drive library uploads and the legacy corpus, all in
Supabase proposal_embeddings) holds every past technical proposal and
expression of interest. This module turns that library into drafting
guidance for a NEW tender:

1. retrieve_exemplars(): the past bids closest to this tender by topic,
   sector, client type and geography. Vector hits from the match_proposals
   RPC (or its client-side fallback) are merged with a deterministic
   metadata/keyword ranking over the whole library, so retrieval still works
   when the RPC is missing, embeddings are unavailable, or either source
   returns only partial results. Won bids and bids of the same kind (EOI vs
   full technical proposal) rank higher.
2. extract_patterns(): what those bids did well: section flow (structure),
   evaluation-aligned wording (scoring language), how past work, references
   and team credentials were framed (evidence framing), and methodology,
   risk/QA and differentiator moves (winning approaches; won bids first).
3. exemplar_guidance_block(): a compact block the writer receives with the
   untrusted evidence. It conditions both technical proposals and EOIs on
   the exemplars while forbidding any fact from another bid being reused.

Deterministic and offline: no model call, no new spend.
"""
from __future__ import annotations

import re
from typing import Callable, Iterable

from loguru import logger

from utils.money_scrub import strip_monetary_amounts

NL = "\n"
MAX_TEXT_CHARS = 12000
MAX_BLOCK_CHARS = 4500

_STOP = {
    "the", "and", "for", "with", "from", "this", "that", "into", "under", "over",
    "of", "to", "in", "on", "a", "an", "by", "or", "at", "as", "is", "are", "be",
    "services", "service", "consultancy", "consultant", "consulting", "firm",
    "provision", "request", "proposal", "proposals", "technical", "terms",
    "reference", "tor", "rfp", "eoi", "expression", "interest", "project",
    "programme", "program", "assignment", "support", "conduct", "final", "baseline",
    "study", "lot", "phase", "end", "mid", "term", "years", "year",
}

CLIENT_TYPES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("UN agency", ("unicef", "undp", "unhcr", "wfp", "fao", "who ", "world health",
                   "iom", "unfpa", "un women", "unops", "unep", "un-habitat", "unesco",
                   "ilo", "ocha", "united nations", "unido", "unodc", "unsom")),
    ("multilateral bank", ("world bank", "ifc", "afdb", "african development bank",
                           "ifad", "islamic development bank", "isdb", "imf", "ida ")),
    ("regional body", ("igad", "african union", "au commission", "auc", "eac", "east african community",
                       "comesa", "ecowas", "sadc", "amisom", "atmis", "nepad")),
    ("bilateral donor", ("giz", "usaid", "fcdo", "dfid", "european union", "eu delegation",
                         "sida", "danida", "norad", "jica", "kfw", "enabel", "afd ",
                         "embassy", "global affairs canada", "sdc")),
    ("NGO", ("ngo", "save the children", "oxfam", "care ", "care international", "irc",
             "international rescue", "nrc", "norwegian refugee", "danish refugee", "drc ",
             "mercy corps", "world vision", "foundation", "red cross", "concern worldwide",
             "acted", "plan international", "action against hunger", "trust")),
    ("government", ("ministry", "government", "county", "federal", "national", "authority",
                    "commission", "republic", "state of", "municipal", "agency for")),
)

SECTORS: dict[str, tuple[str, ...]] = {
    "health": ("health", "nutrition", "hiv", "malaria", "maternal", "immunization", "clinic", "medical", "disease"),
    "education": ("education", "school", "learning", "teacher", "literacy", "tvet", "curriculum"),
    "wash": ("wash", "water", "sanitation", "hygiene", "borehole"),
    "agriculture & food security": ("agricultur", "food security", "livestock", "pastoral", "crop", "farmer", "fisher", "value chain"),
    "climate & environment": ("climate", "drought", "flood", "environment", "resilience", "disaster", "natural resource", "adaptation"),
    "energy": ("energy", "solar", "electrific", "power", "off-grid", "renewable"),
    "governance & peacebuilding": ("governance", "peace", "conflict", "stabiliz", "stabilis", "justice", "rule of law", "public financial", "decentrali", "institutional"),
    "protection & gender": ("gender", "protection", "gbv", "women", "child protection", "psea", "safeguarding", "inclusion", "disabilit"),
    "livelihoods & economic development": ("livelihood", "economic", "employment", "youth", "enterprise", "market", "private sector", "cash transfer", "social protection", "financial inclusion"),
    "humanitarian & migration": ("humanitarian", "refugee", "displace", "idp", "migration", "returnee", "emergency"),
    "data & digital": ("data", "digital", "information system", "dashboard", "gis", "geospatial", "statistic", "survey"),
    "infrastructure": ("infrastructure", "road", "construction", "housing", "urban", "transport"),
    "monitoring & evaluation": ("evaluation", "monitoring", "meal", "baseline", "endline", "third party monitoring", "tpm", "assessment", "learning"),
}

REGIONS: dict[str, tuple[str, ...]] = {
    "horn of africa": ("somalia", "somaliland", "puntland", "jubaland", "ethiopia", "djibouti", "eritrea", "sudan", "south sudan", "kenya"),
    "east africa": ("kenya", "uganda", "tanzania", "rwanda", "burundi", "south sudan", "ethiopia", "somalia"),
    "great lakes": ("uganda", "rwanda", "burundi", "drc", "congo", "tanzania"),
    "west africa": ("nigeria", "ghana", "senegal", "mali", "niger", "burkina faso", "sierra leone", "liberia", "cote d'ivoire"),
    "southern africa": ("zambia", "zimbabwe", "malawi", "mozambique", "south africa", "botswana", "namibia"),
    "middle east": ("yemen", "jordan", "lebanon", "syria", "iraq"),
}
_COUNTRY_ALIASES = {
    "mogadishu": "somalia", "hargeisa": "somaliland", "garowe": "puntland", "kismayo": "jubaland",
    "baidoa": "somalia", "nairobi": "kenya", "mombasa": "kenya", "turkana": "kenya", "garissa": "kenya",
    "wajir": "kenya", "mandera": "kenya", "addis ababa": "ethiopia", "kampala": "uganda", "juba": "south sudan",
    "khartoum": "sudan", "dar es salaam": "tanzania", "kigali": "rwanda", "democratic republic of congo": "drc",
}
_ALL_PLACES = sorted(
    {c for members in REGIONS.values() for c in members} | set(_COUNTRY_ALIASES),
    key=len, reverse=True,
)

_SCORING_TERMS = (
    "evaluation criteri", "criterion", "criteria", "terms of reference", "tor ", "as required",
    "in line with", "in accordance with", "fully meets", "fully responsive", "responsive to",
    "compliance", "compliant", "demonstrat", "value for money", "specific objective",
    "deliverable", "required by the", "the client", "we will", "our approach",
)
_EVIDENCE_TERMS = (
    "has delivered", "have delivered", "successfully", "completed", "track record",
    "previous", "previously", "similar assignment", "similar assignments", "references", "referee",
    "years of experience", "team leader", "key expert", "has conducted", "have conducted",
    "experience in", "past performance", "certificate", "led the", "worked with",
)
_APPROACH_TERMS = (
    "mixed-method", "mixed method", "participatory", "triangulat", "risk", "mitigat",
    "quality assurance", "quality control", "data quality", "do no harm", "conflict-sensitiv",
    "conflict sensitiv", "gender-sensitiv", "gender sensitiv", "remote", "third-party monitoring",
    "sampling", "key informant", "focus group", "kii", "fgd", "theory of change", "oecd",
    "dac criteria", "contribution analysis", "most significant change", "community",
    "digital", "kobo", "odk", "innovation", "lessons", "learning",
    "validation", "stakeholder", "ethic", "safeguarding", "psea",
)


# ── profiling ──────────────────────────────────────────────────────────────

def _text_of(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple, set)):
        return " ".join(_text_of(v) for v in value)
    if isinstance(value, dict):
        return " ".join(_text_of(v) for v in value.values())
    return str(value)


def _tokens(value) -> set[str]:
    words = re.findall(r"[a-z][a-z0-9'-]{2,}", _text_of(value).casefold())
    return {w for w in words if w not in _STOP}


def _has(text: str, needle: str, whole: bool) -> bool:
    """Needle at a word start (and, if whole, a word end): "eac" must not
    match "peace", "ngo" must not match "ongoing"."""
    pattern = r"(?<![a-z])" + re.escape(needle.strip()) + (r"(?![a-z])" if whole else "")
    return re.search(pattern, text) is not None


def classify_client_type(*names) -> str:
    """UN agency, multilateral bank, regional body, bilateral donor, NGO,
    government or "other", from client/donor names."""
    text = " " + " ".join(_text_of(n) for n in names).casefold() + " "
    for label, needles in CLIENT_TYPES:
        if any(_has(text, needle, whole=True) for needle in needles):
            return label
    return "other"


def detect_sectors(*values) -> set[str]:
    text = " ".join(_text_of(v) for v in values).casefold()
    found = set()
    for sector, needles in SECTORS.items():
        if sector.casefold() in text or any(_has(text, needle, whole=False) for needle in needles):
            found.add(sector)
    return found


def detect_geography(*values) -> set[str]:
    text = " " + " ".join(_text_of(v) for v in values).casefold() + " "
    found = set()
    for place in _ALL_PLACES:
        if re.search(r"(^|[^a-z])" + re.escape(place) + r"([^a-z]|$)", text):
            found.add(_COUNTRY_ALIASES.get(place, place))
    if "south sudan" in found and not re.search(r"(^|[^a-z])sudan", text.replace("south sudan", " ")):
        found.discard("sudan")
    return found


def regions_for(places: Iterable[str]) -> set[str]:
    places = set(places)
    return {region for region, members in REGIONS.items() if places & set(members)}


def submission_kind(*values) -> str:
    """"EOI" or "FULL_PROPOSAL"."""
    text = " ".join(_text_of(v) for v in values).casefold()
    if "expression of interest" in text or re.search(r"(^|[^a-z])eois?([^a-z]|$)", text):
        return "EOI"
    return "FULL_PROPOSAL"


def tender_profile(analysis: dict | None, submission_type: str = "FULL_PROPOSAL") -> dict:
    analysis = analysis if isinstance(analysis, dict) else {}
    opp = analysis.get("opportunity") if isinstance(analysis.get("opportunity"), dict) else {}
    req = analysis.get("requirements") if isinstance(analysis.get("requirements"), dict) else {}
    topic_src = [opp.get("title"), req.get("thematic_areas"), opp.get("summary"), opp.get("description")]
    return {
        "topic": _tokens(topic_src),
        "sectors": detect_sectors(opp.get("title"), req.get("thematic_areas"), opp.get("sector"), opp.get("summary")),
        "client_type": classify_client_type(opp.get("client"), opp.get("donor")),
        "geography": detect_geography(opp.get("project_location"), opp.get("country"),
                                      req.get("geographic_experience"), opp.get("title")),
        "submission_type": "EOI" if str(submission_type).upper() == "EOI" else "FULL_PROPOSAL",
        "title": str(opp.get("title") or ""),
    }


# ── normalising library rows and vector hits ───────────────────────────────

def _norm_title(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()


def normalize_record(raw: dict, source: str = "library") -> dict | None:
    if not isinstance(raw, dict):
        return None
    meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    title = str(raw.get("project_title") or raw.get("title") or "").strip()
    text = str(raw.get("content_chunk") or raw.get("proposal_text") or raw.get("text") or "")
    if not title and not text:
        return None
    def pick(key):
        value = raw.get(key)
        return value if value not in (None, "", []) else meta.get(key)
    won = raw.get("won")
    if won is None:
        won = meta.get("won")
    sectors = pick("sectors") or pick("thematic_areas") or []
    location = pick("country") or pick("location") or ""
    kind_src = [pick("type"), pick("proposal_type"), pick("submission_type"), title, pick("source_file")]
    try:
        similarity = float(raw.get("similarity") or 0.0)
    except (TypeError, ValueError):
        similarity = 0.0
    return {
        "title": title or "Untitled",
        "client": str(pick("client") or ""),
        "donor": str(pick("donor") or ""),
        "year": pick("year") or (str(pick("date") or "")[:4] or None),
        "location": location,
        "sectors_raw": sectors,
        "kind": submission_kind(*kind_src) if any(kind_src) else "FULL_PROPOSAL",
        "won": won is True or str(won).lower() == "true",
        "text": text,
        "similarity": similarity,
        "sources": {source},
    }


def _merge(records: Iterable[dict]) -> list[dict]:
    merged: dict[str, dict] = {}
    for rec in records:
        if not rec:
            continue
        key = _norm_title(rec["title"]) or str(id(rec))
        if key not in merged:
            merged[key] = rec
            continue
        cur = merged[key]
        if rec["text"] and rec["text"] not in cur["text"] and len(cur["text"]) < MAX_TEXT_CHARS:
            cur["text"] = (cur["text"] + NL + rec["text"])[:MAX_TEXT_CHARS]
        cur["similarity"] = max(cur["similarity"], rec["similarity"])
        cur["won"] = cur["won"] or rec["won"]
        cur["sources"] |= rec["sources"]
        for k in ("client", "donor", "year", "location", "sectors_raw"):
            if not cur.get(k) and rec.get(k):
                cur[k] = rec[k]
    return list(merged.values())


# ── scoring ────────────────────────────────────────────────────────────────

def score_exemplar(profile: dict, rec: dict) -> tuple[float, dict]:
    """Relevance of one past bid to this tender, with the reasons."""
    head = rec["text"][:3000]
    rec_topic = _tokens([rec["title"], rec["sectors_raw"]])
    rec_sectors = detect_sectors(rec["sectors_raw"], rec["title"], head)
    rec_client_type = classify_client_type(rec["client"], rec["donor"], rec["title"])
    rec_geo = detect_geography(rec["location"], rec["title"], head)
    reasons: dict = {}
    score = 0.0
    topic = profile["topic"] & rec_topic
    if topic:
        score += min(1.5 * len(topic), 9)
        reasons["topic"] = sorted(topic)[:6]
    sectors = profile["sectors"] & rec_sectors
    if sectors:
        score += min(4 * len(sectors), 12)
        reasons["sector"] = sorted(sectors)
    if profile["client_type"] != "other" and profile["client_type"] == rec_client_type:
        score += 4
        reasons["client_type"] = rec_client_type
    geo = profile["geography"] & rec_geo
    if geo:
        score += min(5 * len(geo), 10)
        reasons["geography"] = sorted(geo)
    elif regions_for(profile["geography"]) & regions_for(rec_geo):
        score += 2
        reasons["geography"] = sorted(regions_for(profile["geography"]) & regions_for(rec_geo))
    # A shared region alone is too weak to make a bid an exemplar.
    relevant = bool(reasons.keys() & {"topic", "sector", "client_type"}) or bool(geo) or rec["similarity"] > 0
    if not relevant:
        return 0.0, {}
    # Same document kind (EOI vs full proposal) outranks outcome: an EOI's
    # shape differs more from a technical proposal than a lost bid's does
    # from a won one. Both stay below one exact geography or sector match.
    if relevant and rec["kind"] == profile["submission_type"]:
        score += 3
        reasons["kind"] = rec["kind"]
    if relevant and rec["won"]:
        score += 2
        reasons["won"] = True
    if rec["similarity"]:
        score += 10 * rec["similarity"]
        reasons["similarity"] = round(rec["similarity"], 2)
    return score, reasons


def _is_this_tender(rec: dict, profile: dict) -> bool:
    a, b = _norm_title(rec["title"]), _norm_title(profile.get("title"))
    if len(a) < 24 or len(b) < 24:
        return False
    return a == b or a.startswith(b) or b.startswith(a)


def _default_vector_search(analysis: dict) -> list[dict]:
    from intelligence.proposal_writer import load_past_work_matches
    return load_past_work_matches(analysis)


def _default_library_loader() -> list[dict]:
    from database.airtable_client import get_proposal_library
    return get_proposal_library()


def retrieve_exemplars(
    analysis: dict | None,
    submission_type: str = "FULL_PROPOSAL",
    limit: int = 4,
    vector_search: Callable[[dict], list] | None = None,
    library_loader: Callable[[], list] | None = None,
) -> list[dict]:
    """Past technical proposals / EOIs most relevant to this tender."""
    profile = tender_profile(analysis, submission_type)
    vector_search = vector_search or _default_vector_search
    library_loader = library_loader or _default_library_loader
    records: list[dict] = []
    try:
        records += [normalize_record(r, "vector") for r in (vector_search(analysis or {}) or [])]
    except Exception as e:
        logger.warning(f"Exemplar vector search unavailable, using library ranking only: {e}")
    try:
        records += [normalize_record(r, "library") for r in (library_loader() or [])]
    except Exception as e:
        logger.warning(f"Proposal library unavailable for exemplars: {e}")
    scored = []
    for rec in _merge(records):
        if _is_this_tender(rec, profile):
            continue
        score, reasons = score_exemplar(profile, rec)
        if score <= 0:
            continue
        rec = dict(rec, score=round(score, 2), match=reasons)
        scored.append(rec)
    scored.sort(key=lambda r: (r["score"], r["won"], r["similarity"]), reverse=True)
    return scored[:max(limit, 0)]


# ── pattern extraction ─────────────────────────────────────────────────────

_HEADING_NUM = re.compile(r"^(?:#{1,4} *|(?:section|chapter|part) +[0-9ivx]+[.:] *|[0-9]{1,2}(?:[.][0-9]{1,2})*[.)]? +)(.{3,80})$", re.I)


def _clean_heading(text: str) -> str:
    text = re.sub(r"[*_#|]+", "", text).strip(" .:-")
    return re.sub(r" {2,}", " ", text)


def extract_structure(text: str) -> list[str]:
    """Ordered section headings of one past bid."""
    out: list[str] = []
    seen = set()
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or len(line) > 90:
            continue
        m = _HEADING_NUM.match(line)
        heading = None
        if m:
            heading = m.group(1)
        elif line.isupper() and 2 <= len(line.split()) <= 9 and not line.endswith("."):
            heading = line.title()
        if not heading:
            continue
        heading = _clean_heading(heading)
        if len(heading) < 4 or heading.endswith((".", ",")) or len(heading.split()) > 10:
            continue
        key = heading.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(heading)
    return out[:20]


def _sentences(text: str) -> list[str]:
    out: list[str] = []
    for line in (text or "").splitlines():
        for part in re.split(r"(?<=[.!?;])[ ]+(?=[A-Z0-9])", line.strip()):
            if 8 <= len(part.split()) <= 60:
                out.append(part.strip())
    return out


def _placeholder(sentence: str, rec: dict) -> str:
    """Strip another bid's facts: names, places, years, figures."""
    out = sentence
    for name in {rec.get("client") or "", rec.get("donor") or ""}:
        if len(name.strip()) >= 3:
            out = re.sub(re.escape(name.strip()), "[client]", out, flags=re.I)
    for place in _ALL_PLACES:
        out = re.sub(r"(?i)(?<![a-z])" + re.escape(place) + r"(?![a-z])", "[country]", out)
    out = re.sub(r"(?<![0-9])(19|20)[0-9]{2}(?![0-9])", "[year]", out)
    out, _ = strip_monetary_amounts(out)
    out = re.sub(r"(?<![a-z\[])[0-9][0-9,.]*(?: ?%)?", "[n]", out)
    return out


def _harvest(records: list[dict], terms: tuple[str, ...], cap: int, seen: set | None = None) -> list[str]:
    picked: list[str] = []
    seen = set() if seen is None else seen
    for rec in records:
        per_rec = 0
        for sentence in _sentences(rec["text"]):
            low = sentence.casefold()
            if not any(t in low for t in terms):
                continue
            clean = _placeholder(sentence, rec).strip(" -;,")
            key = _norm_title(clean)[:80]
            if len(clean.split()) < 6 or key in seen:
                continue
            seen.add(key)
            picked.append(clean if len(clean) <= 320 else clean[:317].rsplit(" ", 1)[0] + "...")
            per_rec += 1
            if per_rec >= 2 or len(picked) >= cap:
                break
        if len(picked) >= cap:
            break
    return picked


def common_section_flow(structures: list[list[str]]) -> list[str]:
    """Headings shared by 2+ exemplars, in their average order; else the
    best exemplar's own flow."""
    positions: dict[str, list[float]] = {}
    label: dict[str, str] = {}
    for headings in structures:
        n = max(len(headings), 1)
        for i, h in enumerate(headings):
            key = _norm_title(h)
            positions.setdefault(key, []).append(i / n)
            label.setdefault(key, h)
    shared = [k for k, v in positions.items() if len(v) >= 2]
    if shared:
        shared.sort(key=lambda k: sum(positions[k]) / len(positions[k]))
        return [label[k] for k in shared][:12]
    for headings in structures:
        if headings:
            return headings[:12]
    return []


def extract_patterns(exemplars: list[dict]) -> dict:
    """Structure, scoring language, evidence framing and winning approaches."""
    exemplars = [e for e in exemplars or [] if isinstance(e, dict) and e.get("text") is not None]
    won_first = sorted(exemplars, key=lambda e: (not e.get("won"), -float(e.get("score") or 0)))
    structures = [extract_structure(e["text"]) for e in won_first]
    seen: set = set()  # one sentence teaches one thing: no repeats across headings
    evidence = _harvest(won_first, _EVIDENCE_TERMS, 4, seen)
    approaches = _harvest(won_first, _APPROACH_TERMS, 5, seen)
    scoring = _harvest(won_first, _SCORING_TERMS, 5, seen)
    return {
        "structure": common_section_flow(structures),
        "scoring_language": scoring,
        "evidence_framing": evidence,
        "winning_approaches": approaches,
        "won_count": sum(1 for e in exemplars if e.get("won")),
        "exemplar_count": len(exemplars),
    }


# ── the drafting block ─────────────────────────────────────────────────────

def _match_line(rec: dict) -> str:
    m = rec.get("match") or {}
    bits = []
    if m.get("topic"):
        bits.append("topic " + ", ".join(m["topic"][:4]))
    if m.get("sector"):
        bits.append("sector " + ", ".join(m["sector"]))
    if m.get("client_type"):
        bits.append("client type " + m["client_type"])
    if m.get("geography"):
        bits.append("geography " + ", ".join(m["geography"]))
    if m.get("similarity"):
        bits.append(f"similarity {m['similarity']:.2f}")
    return "; ".join(bits) or "closest available"


def format_exemplar_guidance(exemplars: list[dict], patterns: dict, submission_type: str = "FULL_PROPOSAL") -> str:
    if not exemplars:
        return ""
    doc = "expression of interest" if submission_type == "EOI" else "technical proposal"
    lines = [
        f"PAST-BID EXEMPLARS — LEARN THE PATTERNS, NOT THE FACTS ({len(exemplars)} of Cortech's own "
        f"past technical proposals / EOIs most similar to this tender by topic, sector, client type "
        f"and geography; won bids ranked first).",
        f"Use them to shape this {doc}: section flow, evaluation-aligned wording, how evidence is "
        "framed, and the approaches that won. Rules: (1) the tender's prescribed structure, "
        "evaluation criteria and page/word limits always win; (2) NEVER reuse a fact from another "
        "bid — client names, places, dates, figures, team members, results — unless the same fact "
        "appears in RELEVANT PAST ASSIGNMENTS, the team digest or the Cortech profile; "
        "(3) [client], [country], [year] and [n] are placeholders, not facts; (4) no amounts.",
        "",
        "Exemplars:",
    ]
    for i, rec in enumerate(exemplars, 1):
        outcome = "WON" if rec.get("won") else "submitted"
        kind = "EOI" if rec.get("kind") == "EOI" else "Technical proposal"
        lines.append(f"{i}. {rec['title'][:110]} [{outcome} · {kind}] — matched on {_match_line(rec)}")
    if patterns.get("structure"):
        lines += ["", "STRUCTURE (section flow the closest bids used; map it onto the tender's own headings):",
                  " → ".join(patterns["structure"])]
    for key, label in (
        ("scoring_language", "SCORING LANGUAGE (evaluation-aligned phrasing to emulate, mapped to THIS tender's criteria):"),
        ("evidence_framing", "EVIDENCE FRAMING (how past work, references and credentials were presented; fill only with verified facts):"),
        ("winning_approaches", "WINNING APPROACHES (methodology, risk/QA and differentiator moves; adapt, do not copy):"),
    ):
        if patterns.get(key):
            lines += ["", label] + [f"- {item}" for item in patterns[key]]
    block = NL.join(lines)
    block, _ = strip_monetary_amounts(block)
    if len(block) > MAX_BLOCK_CHARS:
        block = block[:MAX_BLOCK_CHARS].rsplit(NL, 1)[0]
    return block


def exemplar_guidance_block(
    analysis: dict | None,
    submission_type: str = "FULL_PROPOSAL",
    limit: int = 4,
    vector_search: Callable[[dict], list] | None = None,
    library_loader: Callable[[], list] | None = None,
) -> str:
    """Retrieve exemplars, extract patterns and format the writer block.

    Never raises: a drafting run without exemplars is still a valid run.
    """
    try:
        exemplars = retrieve_exemplars(
            analysis, submission_type, limit=limit,
            vector_search=vector_search, library_loader=library_loader,
        )
        if not exemplars:
            logger.info("  Past-bid exemplars: none relevant in the proposal library")
            return ""
        patterns = extract_patterns(exemplars)
        logger.info(
            f"  Past-bid exemplars: {len(exemplars)} conditioning the {submission_type} draft "
            f"({patterns['won_count']} won); top = {exemplars[0]['title'][:60]}"
        )
        return format_exemplar_guidance(exemplars, patterns, submission_type)
    except Exception as e:
        logger.warning(f"Past-bid exemplar guidance skipped (non-fatal): {e}")
        return ""
