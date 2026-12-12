"""Recommend real CVs from the consultant library for every required role.

Before this module the draft named roles only ("Data Analyst", "Health
Expert"): cv_matcher stored one semantic pick per role in
checkpoint.matched_team_result, the writer saw it as a one-line digest, the
.docx had no team table, and the dashboard panel read a "roles" shape the
matcher never produced, so reviewers saw role names only.

build_cv_recommendations() turns the matcher's candidates (plus the whole
consultant library when it is available) into a ranked shortlist per role:
role alignment, sector/skills, geography, years and seniority, languages and
tools, and availability, each with a rationale written only from fields on
the stored CV record. Nothing is inferred or invented; missing evidence is
listed as "not on the CV". Every function fails soft.
"""
from __future__ import annotations

import re
import time
from typing import Iterable

from loguru import logger

TOP_N = 3
MIN_FIT = 30  # below this a role is flagged as a gap: recruit or confirm
PLACEHOLDER_NAMES = {"external recruitment needed", "cv search unavailable", "unknown", ""}
WEIGHTS = {"role": 30, "skills": 20, "geography": 15, "experience": 15, "languages": 10, "availability": 10}

_STOP = {
    "and", "the", "for", "with", "of", "in", "on", "to", "a", "an", "or", "senior", "junior", "mid",
    "lead", "key", "expert", "specialist", "officer", "consultant", "staff", "level", "years", "year",
    "experience", "required", "minimum", "national", "international", "team", "member", "position",
}
_SENIORITY = {"junior": 1, "mid": 2, "intermediate": 2, "senior": 3, "lead": 4, "principal": 4, "director": 5}

_CACHE: dict = {"at": 0.0, "value": ([], [])}
_CACHE_SECONDS = 300


def _as_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [v.strip() for v in re.split(r"[;,\n]", value) if v.strip()]
    if isinstance(value, (list, tuple, set)):
        out = []
        for item in value:
            out.extend(_as_list(item))
        return out
    return [str(value)]


def _tokens(*values) -> set[str]:
    words: set[str] = set()
    for value in values:
        for item in _as_list(value):
            for word in re.findall(r"[a-z][a-z0-9+&/-]{1,}", item.casefold()):
                word = word.strip("-/")
                if len(word) > 2 and word not in _STOP:
                    words.add(word[:-1] if word.endswith("s") and len(word) > 4 else word)
    return words


def _norm_name(name) -> str:
    return re.sub(r"[^a-z]+", " ", str(name or "").casefold()).strip()


def _num(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        match = re.search(r"[0-9]+(?:[.][0-9]+)?", str(value))
        return float(match.group(0)) if match else None


def _availability(person: dict) -> str:
    flag = person.get("availability_flag")
    if flag:
        return str(flag)
    pct = _num(person.get("availability_percentage"))
    if pct is not None:
        return "Available" if pct >= 50 else ("Partially" if pct >= 20 else "Busy")
    status = str(person.get("availability_status") or "").strip().lower()
    if status in ("available", "free"):
        return "Available"
    if status.startswith("partial"):
        return "Partially"
    if status in ("busy", "unavailable", "booked"):
        return "Busy"
    return "Unknown"


# ── library loading (cached, fail soft) ───────────────────────────────────

def load_cv_library(force: bool = False) -> tuple[list[dict], list[dict]]:
    """(consultants, cv_documents) from Supabase, cached for five minutes."""
    if not force and time.time() - _CACHE["at"] < _CACHE_SECONDS and _CACHE["value"][0]:
        return _CACHE["value"]
    consultants: list[dict] = []
    documents: list[dict] = []
    try:
        from database.airtable_client import get_all_consultants, get_cv_documents
        consultants = get_all_consultants() or []
        documents = get_cv_documents() or []
    except Exception as e:
        logger.warning(f"CV library unavailable for recommendations (non-fatal): {e}")
    _CACHE.update(at=time.time(), value=(consultants, documents))
    return consultants, documents


# ── profile + requirement normalisation ──────────────────────────────────

def _profile(person: dict, library: dict) -> dict:
    """One candidate view; library fields fill anything the match lacks."""
    meta = person.get("metadata") if isinstance(person.get("metadata"), dict) else {}
    name = str(person.get("consultant_name") or person.get("full_name") or person.get("name") or "").strip()
    cid = str(person.get("airtable_consultant_id") or person.get("airtable_id") or person.get("id") or "")
    lib = library.get(cid) or library.get(_norm_name(name)) or {}

    def pick(key):
        for source in (person, meta, lib):
            value = source.get(key)
            if value not in (None, "", []):
                return value
        return None

    similarity = _num(person.get("similarity"))
    if similarity is None and person.get("similarity_score") not in (None, ""):
        similarity = (_num(person.get("similarity_score")) or 0) / 100
    if similarity is not None and similarity > 1:
        similarity = similarity / 100
    return {
        "id": str(lib.get("id") or cid),
        "name": name or str(lib.get("full_name") or ""),
        "title": str(pick("role_title") or ""),
        "years_experience": _num(pick("years_experience")),
        "seniority": str(pick("seniority_level") or ""),
        "based_in": str(pick("based_in") or ""),
        "education": str(pick("education") or ""),
        "sectors": _as_list(pick("thematic_expertise")),
        "countries": _as_list(pick("geographic_experience")),
        "languages": _as_list(pick("languages")),
        "tools": _as_list(pick("tools")),
        "key_skills": str(pick("key_skills") or ""),
        "availability": _availability({**lib, **meta, **person}),
        "similarity": similarity,
    }


def _requirement(role: str, req: dict, context: dict) -> dict:
    req = req if isinstance(req, dict) else {}
    return {
        "role": str(req.get("role") or role or "Required role"),
        "level": str(req.get("level") or ""),
        "years_min": _num(req.get("years_experience_minimum") or req.get("min_experience_years")),
        "skills": _as_list(req.get("required_skills")) + _as_list(req.get("qualifications")),
        "themes": _as_list(req.get("required_thematic_areas") or req.get("thematic_areas") or context.get("thematic_areas")),
        "geography": _as_list(req.get("required_geographic_experience") or context.get("geographic_experience")),
        "languages": _as_list(req.get("required_languages") or req.get("language_requirements") or context.get("language_requirements")),
        "education": str(req.get("required_education") or ""),
    }


# ── scoring ──────────────────────────────────────────────────────────────

def _overlap(want: Iterable[str], have_tokens: set[str]) -> tuple[list[str], list[str]]:
    hit, miss = [], []
    for item in want:
        toks = _tokens(item)
        if not toks:
            continue
        (hit if toks & have_tokens else miss).append(item)
    return hit, miss


def score_candidate(req: dict, cand: dict) -> dict:
    """Fit 0-100 with the evidence behind it, from CV fields only."""
    why: list[str] = []
    missing: list[str] = []
    parts: dict[str, float] = {}

    role_toks = _tokens(req["role"])
    title_toks = _tokens(cand["title"])
    skill_toks = _tokens(cand["key_skills"], cand["sectors"], cand["tools"], cand["title"])
    if role_toks:
        shared = role_toks & (title_toks | skill_toks)
        title_share = len(role_toks & title_toks) / len(role_toks)
        any_share = len(shared) / len(role_toks)
        parts["role"] = WEIGHTS["role"] * max(title_share, 0.6 * any_share)
        if role_toks & title_toks:
            why.append(f"CV title '{cand['title']}' matches the {req['role']} role")
        elif shared:
            why.append(f"CV skills cover the role ({', '.join(sorted(shared)[:4])})")
        else:
            missing.append(f"no '{req['role']}' title or skill on the CV")
    want_skills = req["skills"] + req["themes"]
    if want_skills:
        hit, miss = _overlap(want_skills, skill_toks)
        parts["skills"] = WEIGHTS["skills"] * len(hit) / len(want_skills)
        if hit:
            why.append("skills/sectors on CV: " + ", ".join(hit[:4]))
        if miss:
            missing.append("not on CV: " + ", ".join(miss[:3]))
    elif cand["sectors"]:
        parts["skills"] = WEIGHTS["skills"] * 0.5
    geo_toks = _tokens(cand["countries"], cand["based_in"])
    if req["geography"]:
        hit, miss = _overlap(req["geography"], geo_toks)
        parts["geography"] = WEIGHTS["geography"] * len(hit) / len(req["geography"])
        if hit:
            why.append("experience in " + ", ".join(hit[:3]))
        else:
            missing.append("no listed experience in " + ", ".join(req["geography"][:3]))
    years = cand["years_experience"]
    if req["years_min"]:
        if years is None:
            missing.append("years of experience not recorded")
            parts["experience"] = 0.0
        else:
            parts["experience"] = WEIGHTS["experience"] * min(years / req["years_min"], 1.0)
            if years >= req["years_min"]:
                why.append(f"{years:g} years' experience (ToR asks {req['years_min']:g}+)")
            else:
                missing.append(f"{years:g} years' experience, below the {req['years_min']:g} required")
    elif years is not None:
        parts["experience"] = WEIGHTS["experience"] * min(years / 10, 1.0)
        why.append(f"{years:g} years' experience")
    want_level = _SENIORITY.get(req["level"].strip().lower())
    have_level = _SENIORITY.get(cand["seniority"].strip().lower())
    if want_level and have_level and have_level < want_level:
        parts["experience"] = parts.get("experience", 0) * 0.6
        missing.append(f"{cand['seniority']} level; ToR asks {req['level']}")
    if req["languages"]:
        hit, miss = _overlap(req["languages"], _tokens(cand["languages"]))
        parts["languages"] = WEIGHTS["languages"] * len(hit) / len(req["languages"])
        if hit:
            why.append("speaks " + ", ".join(hit[:3]))
        if miss:
            missing.append("language not on CV: " + ", ".join(miss[:3]))
    avail = cand["availability"]
    parts["availability"] = WEIGHTS["availability"] * {"Available": 1.0, "Partially": 0.5, "Unknown": 0.3}.get(avail, 0.0)
    if avail == "Busy":
        missing.append("marked busy")

    possible = sum(WEIGHTS[k] for k in parts) or 1
    fit = 100 * sum(parts.values()) / possible
    if cand["similarity"]:
        fit = 0.7 * fit + 30 * min(max(cand["similarity"], 0.0), 1.0)
        why.append(f"semantic CV match {round(cand['similarity'] * 100)}%")
    return {"fit": round(min(fit, 100)), "why": why, "missing": missing}


# ── building recommendations ─────────────────────────────────────────────

def _library_index(consultants: list[dict]) -> dict:
    index: dict = {}
    for person in consultants or []:
        if not isinstance(person, dict):
            continue
        if person.get("id"):
            index[str(person["id"])] = person
        key = _norm_name(person.get("full_name"))
        if key:
            index.setdefault(key, person)
    return index


def _doc_index(documents: list[dict], consultants: list[dict]) -> dict:
    by_id = {}
    for doc in documents or []:
        if isinstance(doc, dict) and doc.get("consultant_id") and doc.get("id"):
            by_id.setdefault(str(doc["consultant_id"]), doc)
    index = dict(by_id)
    for person in consultants or []:
        if isinstance(person, dict) and str(person.get("id")) in by_id:
            index.setdefault(_norm_name(person.get("full_name")), by_id[str(person["id"])])
    return index


def _cv_ref(cand: dict, docs: dict) -> dict:
    doc = docs.get(cand["id"]) or docs.get(_norm_name(cand["name"]))
    if not doc:
        return {"label": "CV on file (consultant library)", "url": ""}
    return {
        "label": str(doc.get("original_filename") or "CV file"),
        "url": f"/library/{doc['id']}/file",
    }


def build_cv_recommendations(
    matched_team_result: dict | None,
    team_requirements: list | None = None,
    consultants: list[dict] | None = None,
    cv_documents: list[dict] | None = None,
    opportunity_context: dict | None = None,
    top_n: int = TOP_N,
) -> list[dict]:
    """Per required role: the top CVs in the library, ranked, with reasons."""
    try:
        team = (matched_team_result or {}).get("matched_team") or {}
        team = team if isinstance(team, dict) else {}
        context = opportunity_context if isinstance(opportunity_context, dict) else {}
        library = _library_index(consultants or [])
        docs = _doc_index(cv_documents or [], consultants or [])

        roles: list[tuple[str, dict, dict]] = []
        seen_roles = set()
        for role, match in team.items():
            match = match if isinstance(match, dict) else {}
            roles.append((str(role), match.get("requirement") or {}, match))
            seen_roles.add(str(role).casefold())
        for req in team_requirements or []:
            if isinstance(req, dict) and req.get("role") and str(req["role"]).casefold() not in seen_roles:
                roles.append((str(req["role"]), req, {}))
                seen_roles.add(str(req["role"]).casefold())

        out: list[dict] = []
        recommended_names: set[str] = set()
        for role, req_raw, match in roles:
            req = _requirement(role, req_raw, context)
            pool: dict[str, dict] = {}
            raw = [m for m in (match.get("all_matches") or []) if isinstance(m, dict)]
            if match.get("consultant_name"):
                raw.insert(0, match)
            for person in raw:
                cand = _profile(person, library)
                key = _norm_name(cand["name"])
                if key in PLACEHOLDER_NAMES or key in pool:
                    continue
                cand["source"] = "lexical" if person.get("match_method") else "semantic"
                pool[key] = cand
            for person in consultants or []:
                key = _norm_name((person or {}).get("full_name"))
                if key and key not in PLACEHOLDER_NAMES and key not in pool:
                    cand = _profile(person, library)
                    cand["source"] = "library"
                    pool[key] = cand
            ranked = []
            for cand in pool.values():
                scored = score_candidate(req, cand)
                ranked.append({**cand, **scored, "cv": _cv_ref(cand, docs)})
            ranked.sort(key=lambda c: (c["fit"], c["similarity"] or 0), reverse=True)
            shortlist = [c for c in ranked if c["fit"] >= MIN_FIT and c["why"]][:top_n]
            recommended = next(
                (c for c in shortlist if _norm_name(c["name"]) not in recommended_names),
                shortlist[0] if shortlist else None,
            )
            if recommended:
                recommended_names.add(_norm_name(recommended["name"]))
                shortlist.remove(recommended)
                shortlist.insert(0, recommended)
            out.append({
                "role": req["role"],
                "requirement": {k: req[k] for k in ("level", "years_min", "skills", "geography", "languages")},
                "candidates": shortlist,
                "recommended": recommended,
                "gap_flagged": recommended is None,
                "gap_reason": "" if recommended else "No CV in the library clears the fit bar; recruit or confirm a named expert.",
            })
        return out
    except Exception as e:
        logger.warning(f"CV recommendations skipped (non-fatal): {e}")
        return []


def candidate_summary(cand: dict) -> str:
    bits = []
    if cand.get("title"):
        bits.append(cand["title"])
    if cand.get("years_experience") is not None:
        bits.append(f"{cand['years_experience']:g} yrs")
    if cand.get("based_in"):
        bits.append(f"based in {cand['based_in']}")
    if cand.get("sectors"):
        bits.append("sectors: " + ", ".join(cand["sectors"][:3]))
    if cand.get("countries"):
        bits.append("countries: " + ", ".join(cand["countries"][:3]))
    if cand.get("languages"):
        bits.append("languages: " + ", ".join(cand["languages"][:3]))
    return "; ".join(bits) or "profile fields not recorded"


def recommendation_rows(recommendations: list[dict]) -> list[dict]:
    """Flat rows for the .docx table: one per role."""
    rows = []
    for item in recommendations or []:
        if not isinstance(item, dict):
            continue
        best = item.get("recommended")
        if not best:
            rows.append({"role": item.get("role", ""), "consultant": "Gap: recruit", "profile": "",
                         "why": item.get("gap_reason", ""), "cv": "", "alternatives": "—"})
            continue
        why = "; ".join(best.get("why") or [])
        if best.get("missing"):
            why += " | Check: " + "; ".join(best["missing"][:2])
        alts = [f"{c['name']} (fit {c['fit']})" for c in (item.get("candidates") or [])[1:]]
        rows.append({
            "role": item.get("role", ""),
            "consultant": f"{best['name']} (fit {best['fit']}/100, {best.get('availability') or 'Unknown'})",
            "profile": candidate_summary(best),
            "why": why,
            "cv": (best.get("cv") or {}).get("label", ""),
            "alternatives": ", ".join(alts) or "—",
        })
    return rows


def recommendations_for_checkpoint(checkpoint: dict | None, sections: dict | None = None, loader=None) -> list[dict]:
    """Stored recommendations when the draft has them, else built now from
    the checkpoint's matched team + ToR roles (older drafts, on-the-fly .docx)."""
    sections = sections if isinstance(sections, dict) else {}
    stored = sections.get("cv_recommendations")
    if isinstance(stored, list) and stored:
        return stored
    checkpoint = checkpoint if isinstance(checkpoint, dict) else {}
    analysis = checkpoint.get("analysis") if isinstance(checkpoint.get("analysis"), dict) else {}
    matched = checkpoint.get("matched_team_result") if isinstance(checkpoint.get("matched_team_result"), dict) else {}
    roles = [r for r in (analysis.get("team_requirements") or []) if isinstance(r, dict) and r.get("role")]
    if not roles and not (matched.get("matched_team") or {}):
        return []
    try:
        consultants, documents = (loader or load_cv_library)()
    except Exception as e:
        logger.warning(f"CV library load failed (non-fatal): {e}")
        consultants, documents = [], []
    return build_cv_recommendations(
        matched, roles, consultants, documents, opportunity_context=_context_from(analysis),
    )


def _context_from(analysis: dict) -> dict:
    reqs = analysis.get("requirements") if isinstance(analysis.get("requirements"), dict) else {}
    opp = analysis.get("opportunity") if isinstance(analysis.get("opportunity"), dict) else {}
    return {
        "thematic_areas": reqs.get("thematic_areas") or [],
        "language_requirements": reqs.get("language_requirements") or [],
        "geographic_experience": reqs.get("geographic_experience") or opp.get("project_location") or [],
    }
