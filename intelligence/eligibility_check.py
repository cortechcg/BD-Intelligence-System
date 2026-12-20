# intelligence/eligibility_check.py
"""Pre-draft eligibility check against Cortech's verified company profile.

Runs after the tender is read and before any section is drafted. Every
eligibility condition the analyzer or the document lock extracted is compared
with the facts Cortech can prove (year established, registrations, offices,
languages, policies). The result goes into the writers' assignment context
and onto the stored draft, so writers address each condition with real facts
and never claim one Cortech does not meet, and reviewers see possible gaps
before submission instead of only after a literal post-draft string match.

The check is informative by default. It never stops a draft. A clear gap
becomes a quality-gate blocker only when ELIGIBILITY_CHECK_MODE=block.

Statuses per condition:
  met         the profile proves it
  gap         the profile contradicts it (e.g. registration in a country
              where Cortech is not registered, more years than Cortech has)
  to_confirm  cannot be decided from the profile (a document to attach,
              a judgement call); listed for the bid lead
  note        informative rule for the writers (e.g. no joint ventures)
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
from functools import lru_cache
from pathlib import Path

from loguru import logger

_PROFILE_PATH = Path(__file__).resolve().parent / "company_profile_2026.json"

MET = "met"
GAP = "gap"
TO_CONFIRM = "to_confirm"
NOTE = "note"

STATUS_ELIGIBLE = "eligible"
STATUS_CONFIRM = "confirm"
STATUS_GAPS = "possible_gaps"
STATUS_NOT_STATED = "not_stated"

# Countries a tender in this market commonly names. Lower-case.
_COUNTRIES = (
    "kenya", "somalia", "somaliland", "puntland", "ethiopia", "uganda", "tanzania",
    "rwanda", "burundi", "south sudan", "sudan", "djibouti", "eritrea", "malawi",
    "zambia", "zimbabwe", "mozambique", "nigeria", "ghana", "egypt", "jordan",
    "lebanon", "yemen", "iraq", "afghanistan", "pakistan", "bangladesh",
    "united kingdom", "uk", "england", "united states", "usa", "germany",
    "france", "netherlands", "denmark", "norway", "sweden", "ireland",
    "switzerland", "belgium", "italy", "spain", "canada", "south africa",
    "democratic republic of congo", "drc", "cameroon", "senegal", "mali",
    "niger", "chad", "burkina faso", "madagascar", "botswana", "namibia",
)
_COUNTRY_ALIASES = {
    "uk": "united kingdom", "england": "united kingdom", "great britain": "united kingdom",
    "usa": "united states", "drc": "democratic republic of congo",
    "somaliland": "somalia", "puntland": "somalia",
}

_LANGUAGES = (
    "english", "somali", "swahili", "kiswahili", "arabic", "french", "amharic",
    "portuguese", "spanish", "oromo", "tigrinya", "luganda", "kinyarwanda",
)

_FIRM_YEARS_RE = re.compile(
    r"(?:at least|minimum(?: of)?|not less than|more than|over|a minimum of)?\s*"
    r"(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|fifteen|twenty)"
    r"\s*\+?\s*(?:\(\d+\)\s*)?years?",
    re.I,
)
_FIRM_CONTEXT_RE = re.compile(
    r"\b(firm|company|organi[sz]ation|consultancy|entity|bidder|applicant|business|"
    r"in operation|in existence|established|incorporated|registered|corporate|track record)\b",
    re.I,
)
_PERSON_CONTEXT_RE = re.compile(
    r"\b(team leader|expert|consultant must|key personnel|evaluator|specialist|"
    r"enumerator|researcher|analyst|individual|lead consultant|staff member|degree|masters?|phd)\b",
    re.I,
)
_WORD_NUMBERS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "fifteen": 15, "twenty": 20,
}
_REGISTRATION_RE = re.compile(r"\b(regist|incorporat|licen[cs]ed|licen[cs]e to operate|legally (?:established|constituted))", re.I)
_LOCAL_RE = re.compile(r"\b(local(?:ly)?|national|domestic|in[- ]country)\b", re.I)
_JV_RE = re.compile(r"\b(joint venture|consortium|consortia|\bjv\b|association of firms|sub-?contract)", re.I)
_JV_FORBID_RE = re.compile(
    r"\b(not (?:be )?(?:allowed|permitted|accepted|eligible)|prohibited|shall not|will not be (?:accepted|considered)|no joint venture|not acceptable)\b",
    re.I,
)
_JV_REQUIRED_RE = re.compile(r"\b(must|shall|required to)\b[^.]{0,40}\b(form|submit as|partner)\b", re.I)
_SAFEGUARDING_RE = re.compile(r"safeguard|psea|sexual exploitation|child protection|code of conduct", re.I)
_ISO_RE = re.compile(r"\biso\b", re.I)
_DOCUMENT_RE = re.compile(
    r"\b(tax (?:clearance|compliance)|certificate|audited (?:financial )?(?:accounts|statements)|"
    r"bank statement|cr12|kra pin|pin certificate|vat|agpo|power of attorney|declaration|affidavit|"
    r"bid security|tender security|insurance)\b",
    re.I,
)
_SIMILAR_RE = re.compile(
    r"(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)\s*(?:\(\d+\)\s*)?"
    r"(?:or more\s+)?(?:similar|comparable|relevant)\s+(?:assignments?|contracts?|projects?|evaluations?|studies)",
    re.I,
)
_SANCTION_RE = re.compile(r"\b(sanction|debarred|blacklist|suspended|ineligib)", re.I)


@lru_cache(maxsize=1)
def company_facts() -> dict:
    """The verifiable facts eligibility is judged against.

    The year established and offices come from intelligence/company_profile_2026.json
    (the verified record). Registrations, languages, and policies come from
    config.CORTECH_PROFILE, which every prompt already treats as true.
    """
    facts = {
        "established": 2015,
        "registered_countries": {"kenya", "somalia", "united kingdom"},
        "office_countries": {"kenya", "somalia", "united kingdom"},
        "languages": {"english", "somali", "swahili", "kiswahili", "arabic", "french"},
        "policies": {"child safeguarding", "psea"},
        "iso_certified": True,
    }
    try:
        data = json.loads(_PROFILE_PATH.read_text(encoding="utf-8"))
        company = data.get("company") if isinstance(data, dict) else {}
        if isinstance(company, dict):
            year = company.get("established")
            if isinstance(year, int) and 1900 < year < 2100:
                facts["established"] = year
            offices = company.get("offices") or []
            countries = {
                str(o.get("country") or "").strip().lower()
                for o in offices if isinstance(o, dict) and o.get("country")
            }
            if countries:
                facts["office_countries"] = countries
    except (OSError, ValueError) as e:
        logger.warning(f"  Company profile unreadable for the eligibility check ({type(e).__name__}); using defaults")
    try:
        from config import CORTECH_PROFILE

        text = CORTECH_PROFILE or ""
        reg = re.search(r"REGISTRATIONS:(.*?)(?:\n\s*\n|\Z)", text, re.S)
        if reg:
            found = {
                _COUNTRY_ALIASES.get(c, c)
                for c in _COUNTRIES
                if re.search(rf"\b{re.escape(c)}\b", reg.group(1), re.I)
            }
            if found:
                facts["registered_countries"] = found
        lang = re.search(r"LANGUAGES:\s*(.+)", text)
        if lang:
            found = {l.strip().lower() for l in re.split(r"[,;/]", lang.group(1)) if l.strip()}
            if "swahili" in found:
                found.add("kiswahili")
            if found:
                facts["languages"] = found
        facts["iso_certified"] = bool(re.search(r"ISO certified", text, re.I))
        founded = re.search(r"Founded:\s*(\d{4})", text)
        if founded and not facts.get("established"):
            facts["established"] = int(founded.group(1))
    except Exception as e:  # config import never blocks the check
        logger.warning(f"  CORTECH_PROFILE unavailable for the eligibility check ({type(e).__name__}); using defaults")
    return facts


def _years_in_operation(facts: dict, today: _dt.date | None = None) -> int:
    today = today or _dt.date.today()
    return max(0, today.year - int(facts.get("established") or today.year))


def _number(token: str) -> int | None:
    token = (token or "").strip().lower()
    if token.isdigit():
        return int(token)
    return _WORD_NUMBERS.get(token)


def _countries_in(text: str) -> set[str]:
    lower = (text or "").lower()
    found = set()
    for country in sorted(_COUNTRIES, key=len, reverse=True):
        if re.search(rf"\b{re.escape(country)}\b", lower):
            found.add(_COUNTRY_ALIASES.get(country, country))
    # "south sudan" also matches "sudan"; drop the shorter name if only the longer one is present.
    if "south sudan" in found and not re.search(r"(?<!south )\bsudan\b", lower):
        found.discard("sudan")
    return found


def _clean(value) -> str:
    return " ".join(str(value or "").split()).strip()


def _row(requirement: str, status: str, note: str, source: str) -> dict:
    return {"requirement": requirement[:300], "status": status, "note": note, "source": source}


def _project_countries(analysis: dict) -> set[str]:
    opportunity = analysis.get("opportunity") if isinstance(analysis.get("opportunity"), dict) else {}
    places = " ".join(_clean(p) for p in (opportunity.get("project_location") or []) if p)
    return _countries_in(places)


def _assess(text: str, analysis: dict, facts: dict, today: _dt.date | None) -> tuple[str, str]:
    """(status, note) for one eligibility condition."""
    lower = text.lower()
    registered = facts["registered_countries"]
    pretty = ", ".join(sorted(c.title() if c != "united kingdom" else "the UK" for c in registered))

    if _SANCTION_RE.search(text):
        return TO_CONFIRM, "Confirm the debarment / sanctions declaration is signed; the profile records no debarment."

    if _JV_RE.search(text):
        if _JV_FORBID_RE.search(text):
            return NOTE, "Bid as Cortech alone. Do not name a joint-venture or consortium partner."
        if _JV_REQUIRED_RE.search(text):
            return TO_CONFIRM, "The tender expects a JV/consortium; confirm the partner and the lead-firm role."
        return NOTE, "Joint ventures / consortia are allowed; Cortech can bid alone or with a named partner."

    similar = _SIMILAR_RE.search(text)
    if similar:
        needed = _number(similar.group(1))
        return TO_CONFIRM, (
            f"Show at least {needed} similar assignment(s) from the verified track record "
            "(company_profile_2026.json); confirm the reviewer accepts them as 'similar'."
        )

    years = _FIRM_YEARS_RE.search(text)
    if years and _FIRM_CONTEXT_RE.search(text) and not _PERSON_CONTEXT_RE.search(text):
        needed = _number(years.group(1))
        have = _years_in_operation(facts, today)
        if needed is not None:
            if have >= needed:
                return MET, f"Cortech was established in {facts['established']} ({have} years)."
            return GAP, (
                f"The tender asks for {needed} years; Cortech was established in "
                f"{facts['established']} ({have} years). Do not claim this is met."
            )

    if _REGISTRATION_RE.search(text):
        named = _countries_in(text)
        if not named and _LOCAL_RE.search(text):
            named = _project_countries(analysis)
        if named:
            if named & registered:
                hit = ", ".join(sorted(c.title() for c in named & registered))
                return MET, f"Cortech is registered in {hit} (registered in {pretty})."
            want = ", ".join(sorted(c.title() for c in named))
            return GAP, (
                f"The tender requires registration in {want}; Cortech is registered in {pretty}. "
                "Do not claim this is met — partner or confirm local registration first."
            )
        if re.search(r"\b(registered|legally registered|incorporated) (?:firm|company|entity|organi[sz]ation|consultancy)\b", lower) or "registration" in lower:
            return MET, f"Cortech is a registered company (registered in {pretty}); attach the certificate."

    if re.search(r"\b(office|presence|based in|physical address)\b", lower):
        named = _countries_in(text)
        if not named and _LOCAL_RE.search(text):
            named = _project_countries(analysis)
        if named:
            offices = facts["office_countries"]
            if named & offices:
                return MET, "Cortech has offices in " + ", ".join(sorted(c.title() for c in named & offices)) + "."
            return GAP, (
                "The tender requires presence in " + ", ".join(sorted(c.title() for c in named))
                + "; Cortech's offices are in Nairobi, Mogadishu and London."
            )

    languages = [l for l in _LANGUAGES if re.search(rf"\b{l}\b", lower)]
    if languages and re.search(r"\b(language|fluen|proficien|speak|written|working)\b", lower):
        missing = [l for l in languages if l not in facts["languages"]]
        if missing:
            return GAP, "Not in Cortech's working languages: " + ", ".join(m.title() for m in missing) + "."
        return MET, "Within Cortech's working languages."

    if _ISO_RE.search(text):
        if facts.get("iso_certified"):
            return MET, "Cortech is ISO certified; attach the certificate."
        return GAP, "No ISO certification on the profile."

    if _SAFEGUARDING_RE.search(text):
        return MET, "Cortech has child safeguarding and PSEA policies; attach or reference them."

    if _DOCUMENT_RE.search(text):
        return TO_CONFIRM, "Document to attach — confirm it is current."

    return TO_CONFIRM, "Cannot be decided from the company profile; the bid lead should confirm."


def _conditions(analysis: dict, lock: dict) -> list[tuple[str, str]]:
    """(text, source) for every eligibility condition, de-duplicated."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(value, source):
        if isinstance(value, dict):
            value = (
                value.get("requirement") or value.get("name") or value.get("condition")
                or value.get("text") or value.get("description") or ""
            )
        text = _clean(value)
        key = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
        if len(key) < 4 or key in seen:
            return
        seen.add(key)
        out.append((text, source))

    eligibility = analysis.get("eligibility")
    if isinstance(eligibility, list):
        eligibility = {"requirements": eligibility}
    eligibility = eligibility if isinstance(eligibility, dict) else {}
    for item in eligibility.get("requirements") or []:
        add(item, "analysis.eligibility.requirements")
    for item in eligibility.get("joint_venture_conditions") or []:
        add(item, "analysis.eligibility.joint_venture_conditions")
    for item in eligibility.get("nationality_restrictions") or []:
        add(item, "analysis.eligibility.nationality_restrictions")
    if eligibility.get("joint_venture_allowed") is False:
        add("Joint ventures / consortia are not allowed", "analysis.eligibility.joint_venture_allowed")
    countries = [c for c in (eligibility.get("registration_countries") or []) if _clean(c)]
    if eligibility.get("local_registration_required") and countries:
        add("Firm must be registered in " + ", ".join(_clean(c) for c in countries), "analysis.eligibility.registration_countries")
    years = eligibility.get("minimum_years_experience")
    if isinstance(years, (int, float)) and not isinstance(years, bool) and years > 0:
        add(f"Firm must have at least {years:g} years in operation", "analysis.eligibility.minimum_years_experience")
    similar = eligibility.get("minimum_similar_assignments")
    if isinstance(similar, (int, float)) and not isinstance(similar, bool) and similar > 0:
        add(f"At least {similar:g} similar assignments", "analysis.eligibility.minimum_similar_assignments")
    raw_lock = lock.get("eligibility") if isinstance(lock, dict) else None
    if isinstance(raw_lock, (str, dict)):
        raw_lock = [raw_lock]
    for item in raw_lock or []:
        add(item, "document_lock.eligibility")
    return out


def _disqualifiers(analysis: dict, lock: dict) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    eligibility = analysis.get("eligibility") if isinstance(analysis.get("eligibility"), dict) else {}
    submission = analysis.get("submission_requirements") if isinstance(analysis.get("submission_requirements"), dict) else {}
    lock_items = lock.get("disqualifiers") if isinstance(lock, dict) else None
    for source in (eligibility.get("disqualifiers"), submission.get("disqualifying_conditions"), lock_items):
        if isinstance(source, str):
            source = [source]
        for item in source or []:
            text = _clean(item if not isinstance(item, dict) else item.get("condition") or item.get("text") or "")
            key = text.lower()
            if text and key not in seen:
                seen.add(key)
                out.append(text)
    return out


def check_mode() -> str:
    """'warn' (default, informative) or 'block' (clear gaps block the gate)."""
    mode = os.getenv("ELIGIBILITY_CHECK_MODE", "warn").strip().lower()
    return "block" if mode == "block" else "warn"


def check_eligibility(
    analysis: dict | None,
    lock: dict | None = None,
    submission_type: str = "FULL_PROPOSAL",
    today: _dt.date | None = None,
) -> dict:
    """Compare the tender's eligibility conditions with Cortech's profile.

    Never raises: any failure returns an 'error' result that is still shown
    to the reviewer, because a silent failure here looks like "no gaps".
    """
    analysis = analysis if isinstance(analysis, dict) else {}
    lock = lock if isinstance(lock, dict) else {}
    try:
        facts = company_facts()
        rows = []
        for text, source in _conditions(analysis, lock):
            status, note = _assess(text, analysis, facts, today)
            rows.append(_row(text, status, note, source))
        disqualifiers = _disqualifiers(analysis, lock)
    except Exception as e:
        logger.warning(f"  Eligibility check failed ({type(e).__name__}: {e}) — reviewer must check eligibility by hand")
        return {
            "status": "error", "rows": [], "gaps": [], "to_confirm": [], "met": [],
            "notes": [], "disqualifiers": [], "blocking": False, "mode": check_mode(),
            "error": f"{type(e).__name__}: {str(e)[:200]}",
            "submission_type": submission_type,
        }
    gaps = [r["requirement"] + " — " + r["note"] for r in rows if r["status"] == GAP]
    confirm = [r["requirement"] + " — " + r["note"] for r in rows if r["status"] == TO_CONFIRM]
    met = [r["requirement"] for r in rows if r["status"] == MET]
    notes = [r["requirement"] + " — " + r["note"] for r in rows if r["status"] == NOTE]
    if not rows and not disqualifiers:
        status = STATUS_NOT_STATED
    elif gaps:
        status = STATUS_GAPS
    elif confirm:
        status = STATUS_CONFIRM
    else:
        status = STATUS_ELIGIBLE
    mode = check_mode()
    result = {
        "status": status,
        "rows": rows,
        "gaps": gaps,
        "to_confirm": confirm,
        "met": met,
        "notes": notes,
        "disqualifiers": disqualifiers,
        "mode": mode,
        "blocking": mode == "block" and bool(gaps),
        "submission_type": submission_type,
    }
    if gaps:
        logger.warning(f"  Eligibility check: {len(gaps)} possible gap(s) against the company profile")
    elif rows:
        logger.info(f"  Eligibility check: {len(met)} met, {len(confirm)} to confirm")
    return result


def format_eligibility_check(check: dict | None) -> str:
    """The writers' block. Empty when the tender states no eligibility rules."""
    if not isinstance(check, dict) or check.get("status") in (None, STATUS_NOT_STATED):
        return ""
    if check.get("status") == "error":
        return (
            "PRE-DRAFT ELIGIBILITY CHECK could not run. Address every eligibility "
            "condition in the documents with verified facts only; never claim a "
            "condition is met without evidence."
        )
    lines = [
        "PRE-DRAFT ELIGIBILITY CHECK — the tender's eligibility conditions compared "
        "with Cortech's verified company profile. Address each condition explicitly "
        "(eligibility / firm profile content) using only verified facts.",
    ]
    for row in check.get("rows") or []:
        label = {MET: "MET", GAP: "POSSIBLE GAP", TO_CONFIRM: "TO CONFIRM", NOTE: "RULE"}.get(row.get("status"), "TO CONFIRM")
        lines.append(f"- {label}: {row.get('requirement')} — {row.get('note')}")
    if check.get("disqualifiers"):
        lines.append("- DISQUALIFIERS TO AVOID: " + "; ".join(check["disqualifiers"]))
    if check.get("gaps"):
        lines.append(
            "Writers: never state or imply that a POSSIBLE GAP is met. Present the "
            "facts Cortech does have; the bid lead decides how to close the gap."
        )
    return "\n".join(lines)
