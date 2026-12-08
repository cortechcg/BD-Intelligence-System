"""Point-by-point audit of a drafted response against its ToR."""
import re


def _items(value):
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return value
    return []


def _words(text):
    return re.findall(r"\b[\w’'-]+\b", text or "")


def build_tor_breakdown(lock, analysis, submission_type):
    lock = lock if isinstance(lock, dict) else {}
    analysis = analysis if isinstance(analysis, dict) else {}
    criteria = lock.get("evaluation_criteria") or analysis.get("evaluation_criteria") or []
    requirements = analysis.get("submission_requirements") or {}
    word_limit = lock.get("word_limit") or requirements.get("word_limit")
    page_limit = lock.get("page_limit") or requirements.get("technical_proposal_page_limit")
    def numeric(value):
        match = re.search(r"\d[\d,]*", str(value or ""))
        return int(match.group(0).replace(",", "")) if match else None
    limit = numeric(word_limit)
    if limit is None:
        pages = numeric(page_limit)
        if pages:
            # A ten-page technical proposal is a 5,000-word envelope.
            limit = pages * 500
    if limit is None and str(submission_type or "").upper() == "EOI":
        limit = 4000
    sections = lock.get("submission_outline") or lock.get("sections") or analysis.get("submission_outline") or []
    if not sections:
        sections = analysis.get("prescribed_sections") or analysis.get("required_sections") or []
    if isinstance(sections, dict):
        sections = sections.get("sections") or []
    section_pairs = [(str(s.get("key") or ""), str(s.get("heading") or "")) for s in sections if isinstance(s, dict)]
    owners = dict(lock.get("criterion_owners") or {})
    patterns = (
        (r"experience|similar assignments?", "relevant_experience", None),
        (r"core business|firm|organisation|organization|registration", "firm_profile", None),
        (r"technical and managerial capability|capability|capacity|staff|experts?|personnel", "key_experts", "firm_profile"),
        (r"approach|methodology|work plan", "proposed_approach", None),
        (r"understanding", "understanding_of_the_assignment", None),
    )
    for criterion in criteria if isinstance(criteria, list) else []:
        name = str(criterion.get("name") or criterion.get("criterion") or criterion.get("label") or "") if isinstance(criterion, dict) else str(criterion)
        if not name or owners.get(name):
            continue
        for pattern, preferred, fallback in patterns:
            if not re.search(pattern, name, re.I):
                continue
            match = next((key for key, heading in section_pairs if key == preferred or preferred.replace("_", " ") in heading.lower()), "")
            if not match and fallback:
                match = next((key for key, heading in section_pairs if key == fallback or fallback.replace("_", " ") in heading.lower()), "")
            if not match:
                match = next((key for key, heading in section_pairs if re.search(pattern, f"{key} {heading}", re.I)), "")
            owners[name] = match
            break
    return {
        "evaluation_criteria": criteria if isinstance(criteria, list) else [],
        "eligibility": _items(lock.get("eligibility")),
        "submission_format": lock.get("submission_format") or {},
        "deadline": lock.get("deadline") or "",
        "page_limit": page_limit or "",
        "word_limit": word_limit or "",
        "length_limit_words": limit,
        "required_sections": _items(lock.get("required_sections") or lock.get("prescribed_sections")),
        "deliverables": _items(lock.get("deliverables") or analysis.get("deliverables")),
        "criterion_owners": owners,
    }


def check_tor_compliance(sections, breakdown):
    sections = sections if isinstance(sections, dict) else {}
    breakdown = breakdown if isinstance(breakdown, dict) else {}
    meta_keys = {
        "tor_breakdown", "tor_compliance", "document_lock", "tender_brief",
        "win_strategy", "submission_outline", "section_order", "quality_gate",
        "claim_grounding", "requirement_alignment", "format_compliance",
        "quality_score", "panel_grade", "committee_grade", "claim_sheet",
        "submission_type", "lightweight", "lightweight_reason",
    }
    draft_sections = {
        key: value for key, value in sections.items()
        if key not in meta_keys and isinstance(value, str) and value.strip()
    }
    texts = "\n".join(draft_sections.values())
    rows = []

    def add(item, kind, section, text):
        needle = str(item or "").strip()
        haystack = (text or "").lower()
        found = bool(needle) and needle.lower() in haystack
        partial = not found and bool(needle) and any(term.lower() in haystack for term in re.findall(r"[\w'-]{4,}", needle))
        rows.append({"item": needle, "kind": kind, "status": "MET" if found else "PARTIAL" if partial else "MISSING", "section": section or ""})

    for item in _items(breakdown.get("deliverables")):
        add(item, "deliverable", "", texts)
    ownership = breakdown.get("criterion_owners") or {}
    for criterion in _items(breakdown.get("evaluation_criteria")):
        if isinstance(criterion, dict):
            name = criterion.get("name") or criterion.get("criterion") or criterion.get("label") or ""
        else:
            name = str(criterion)
        owner = ownership.get(name, "")
        add(name, "evaluation_criterion", owner, draft_sections.get(owner, ""))
    for section in _items(breakdown.get("required_sections")):
        heading = section.get("heading") or section.get("title") or "" if isinstance(section, dict) else str(section)
        present = any(heading.lower() in key.lower().replace("_", " ") or heading.lower() in value[:200].lower()
                      for key, value in draft_sections.items())
        rows.append({"item": heading, "kind": "required_section", "status": "MET" if present else "MISSING", "section": ""})
    for item in _items(breakdown.get("eligibility")):
        label = item.get("name") or item.get("requirement") or str(item) if isinstance(item, dict) else str(item)
        add(label, "eligibility", "", texts)
    work_sections = [
        key for key, value in draft_sections.items()
        if re.search(r"work[ -]?plan|timeline|schedule", key.replace("_", " "), re.I)
        or re.search(r"work[ -]?plan|timeline|schedule", value[:300], re.I)
    ]
    work_text = "\n".join(draft_sections[key] for key in work_sections)
    dated = bool(re.search(r"\b(?:week|month|day)\s*\d+|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{4}|\b20\d{2}-\d{2}", work_text, re.I))
    activities = bool(re.search(r"\b(phase|activity|deliverable|milestone|fieldwork|inception|validation)\b", work_text, re.I))
    work_status = "MET" if work_sections and dated and activities else ("PARTIAL" if work_sections else "MISSING")
    rows.append({"item": "Work plan with timed activities and deliverables", "kind": "work_plan", "status": work_status, "section": work_sections[0] if work_sections else ""})
    count = len(_words(texts))
    limit = breakdown.get("length_limit_words")
    over = bool(limit and count > int(limit))
    if limit:
        rows.append({"item": f"Maximum {limit} words", "kind": "length", "status": "MISSING" if over else "MET", "section": ""})
    gaps = [row for row in rows if row["status"] != "MET"]
    return {"items": rows, "gaps": gaps, "word_count": count, "over_length": over}
