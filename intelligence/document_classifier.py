"""Rule-based classification of Cortech source documents.

Used by the BD.Cortech document library migration and by the classification
manifest builder. It reads metadata only (category, filename, project folder,
email subject) and never opens a file, so it is safe to run on the Drive
manifest without downloading client documents.

Every rule returns a reason string so a reviewer can see why a file landed in
a table. Unknown stays unknown: no outcome is inferred without evidence.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict
from datetime import date
from pathlib import PurePosixPath

# Document types and the structured table each one is written to.
DOC_TYPE_TABLE = {
    "technical_proposal": "technical_proposals",
    "financial_proposal": "financial_proposals",
    "eoi": "eois",
    "cv": "cv_library",
    "certificate": "certificates",
    "contract": "contracts",
    "deliverable": "project_deliverables",
    "corporate": "corporate_documents",
    "financial_record": "corporate_documents",
    "bid_annex": None,  # forms, declarations, annexes: cortech_documents only
    "archive": None,    # zip files: expand first, then classify each member
    "other": None,
}
DOC_TYPES = tuple(DOC_TYPE_TABLE)
OUTCOMES = ("won", "lost", "pending", "unknown")

# Restricted: financials and budgets, invoices, bank documents, contracts, and
# CVs (personal data). Tax/KRA documents are restricted whatever their type
# (see RESTRICTED_NAME). Restricted rows are hidden from everyone except named
# admins, every access is audited, and they never enter training data.
RESTRICTED_TYPES = {"financial_proposal", "financial_record", "contract", "cv"}
RESTRICTED_NAME = re.compile(r"\btax\b|\bkra\b|\btcc\b|\bpin (certificate|cert)\b|\bvat\b|withholding|"
                             r"\bbank\b|\binvoice|\bbudget|payment (request|voucher)|\breceipt\b|audited (accounts|financial)|payslip|salary", re.I)

_DATE_PREFIX = re.compile(r"^(20\d{2})-(\d{2})-(\d{2})_")
_INNER_DATE = re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)")
_PROJECT_CODE = re.compile(r"^\s*(\d{2,3})\s+(.*)$")
_TENDER_REFS = (
    re.compile(r"\b[A-Z]{2}-[A-Z]{2,6}-\d{5,7}-[A-Z]{2}-[A-Z]{2,5}\b"),          # SO-MOF-542950-CS-CQS
    re.compile(r"\b[A-Z]{3}-\d{6,12}-\d{3,5}-[A-Z]{2}-[A-Z]{2,5}\b"),             # SOM-2000004325-0145-CS-QCBS
    re.compile(r"\b(?:RFP|RFQ|ITB|EOI|REOI|RFI|ToR)[\s:#.-]*(?:No\.?\s*)?([A-Z0-9][A-Z0-9/_-]{3,30})", re.I),
    re.compile(r"\b[A-Z]{2}\d{2}[A-Z]{2}\d{3}\b"),                                 # HQ24NF233
    re.compile(r"\((\d{8}(?:,\s*\d{8})*)\)"),                                      # (83452392, 83477084)
    re.compile(r"\b[A-Z]{3}-[A-Z]{3}\s?\d{2}\s?\d{4}\b"),                          # OPE-KGL 24 6844
)

_CLIENTS = (
    ("World Bank", r"world bank|\bwb\b|-cs-qcbs|-cs-cqs|\bpiu\b"),
    ("UNICEF", r"\bunicef\b"),
    ("UNDP", r"\bundp\b"),
    ("IOM", r"\biom\b"),
    ("WFP", r"\bwfp\b"),
    ("FAO", r"\bfao\b"),
    ("GIZ", r"\bgiz\b"),
    ("IGAD", r"\bigad\b"),
    ("Danish Refugee Council", r"\bdrc\b|danish refugee"),
    ("Norwegian Refugee Council", r"\bnrc\b"),
    ("World Vision", r"\bwvi\b|world vision"),
    ("Save the Children", r"save the children|\bsci\b"),
    ("Peace Winds Japan", r"peace winds|\bpwj\b"),
    ("LuxDev", r"luxdev"),
    ("IBF International", r"\bibf\b"),
    ("SOS Children's Villages", r"\bsos\b"),
    ("Welthungerhilfe", r"welthungerhilfe|\bwhh\b"),
    ("Federal Government of Somalia", r"\bmo[a-z]{1,4}\b somalia|ministry of|\bmolsa\b|\bmoai\b|\bmfbe\b|\bmof\b"),
)

_SECTORS = (
    ("health", r"health|\bchw\b|nutrition|medical|hospital"),
    ("agriculture", r"agricult|crop|livestock|apicultur|harvest|\bcsa\b|fisher|blue economy"),
    ("wash", r"\bwash\b|water|sanitation|hygiene"),
    ("education", r"educat|school|curricul|training"),
    ("social_protection", r"social protection|\busr\b|cash|safety net|remuneration|labour|livelihood"),
    ("governance", r"governance|policy|\bact\b|institutional|public financial|localization|localisation"),
    ("me_tpm", r"\btpm\b|third[- ]party monitoring|evaluation|baseline|endline|\bkap\b|survey|assessment|\bmel\b|\bmeal\b"),
    ("finance_trade", r"export|trade|single window|financial service|market"),
    ("humanitarian", r"emergency|humanitarian|refugee|displac|\bidp\b|\bbha\b"),
)

_COUNTRIES = (
    ("Somalia", r"somalia|somali|mogadishu|jowhar|baidoa|garowe|hirshabelle|hirbashabelle|jubaland|puntland|\bfgs\b|\bso-"),
    ("Kenya", r"kenya|nairobi|dadaab|kakuma|\bkra\b"),
    ("Sudan", r"sudan|khartoum"),
    ("Ethiopia", r"ethiopia|addis"),
    ("Uganda", r"uganda|kampala"),
)


@dataclass
class Classification:
    doc_type: str
    target_table: str | None
    restricted: bool
    reason: str
    project_code: str | None = None
    project_name: str | None = None
    client: str | None = None
    country: str | None = None
    sectors: list[str] = field(default_factory=list)
    tender_reference: str | None = None
    document_date: str | None = None
    has_financial_content: bool = False
    certificate_kind: str | None = None
    deliverable_kind: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def _fold(*values: str) -> str:
    return " ".join(str(v or "") for v in values).casefold()


def parse_project_folder(folder: str) -> tuple[str | None, str | None]:
    """'040 GIZ - Somalia Remuneration Survey (8345...)' -> ('040', 'GIZ - Somalia ...')."""
    top = str(folder or "").strip().strip('"').split("/")[0].strip()
    match = _PROJECT_CODE.match(top)
    if not match:
        return None, top or None
    if int(match.group(1)) == 0:
        # "00 Company Corporate Documents" is the corporate folder, not a bid.
        return None, match.group(2).strip() or None
    return match.group(1).zfill(3), match.group(2).strip() or None


def document_date(filename: str) -> str | None:
    """Prefer an inner YYYYMMDD document date, else the email-date prefix."""
    name = str(filename or "")
    rest = _DATE_PREFIX.sub("", name)
    for match in _INNER_DATE.finditer(rest):
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3))).isoformat()
        except ValueError:
            continue
    match = _DATE_PREFIX.match(name)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3))).isoformat()
        except ValueError:
            return None
    return None


def tender_reference(*values: str) -> str | None:
    text = " ".join(str(v or "") for v in values)
    for pattern in _TENDER_REFS:
        match = pattern.search(text)
        if match:
            ref = match.group(1) if match.groups() else match.group(0)
            ref = ref.strip(" .-_")
            if len(ref) >= 4 and not re.fullmatch(r"20\d{2}", ref):
                return ref
    return None


def _first(patterns, text: str) -> str | None:
    for name, pattern in patterns:
        if re.search(pattern, text):
            return name
    return None


def _all(patterns, text: str) -> list[str]:
    return [name for name, pattern in patterns if re.search(pattern, text)]


def _strip_prefix(filename: str) -> str:
    name = PurePosixPath(str(filename or "")).name
    return re.sub(r"^20\d{2}-\d{2}-\d{2}_[^_]*_", "", name)


def classify_type(category: str, filename: str, folder: str = "", subject: str = "") -> tuple[str, str, dict]:
    """Return (doc_type, reason, extras). Order matters: specific before general."""
    cat = str(category or "").strip().lower()
    name = _strip_prefix(filename)
    n = name.casefold()
    f = str(folder or "").casefold()
    ext = PurePosixPath(n).suffix
    extras: dict = {}

    if ext == ".zip":
        return "archive", "zip archive: expand and classify members", extras
    if re.search(r"(^|[^a-z])(cv|cvs|curriculum vitae|resume|résumé)([^a-z]|$)", n) and not re.search(r"\bsos[_ ]cv\b|_cv_somalia", n):
        return "cv", "filename names a CV", extras
    if "04 audited accounts" in f or re.search(r"audited (accounts|financial)|bank (statement|letter|reference|details)|\binvoice\b|payment (request|voucher)|\breceipt\b|\bbudget\b(?!.*(technical|methodology))", n) and not re.search(r"budget (proposal|breakdown)", n):
        return "financial_record", "audited accounts, budget, bank or invoice", extras
    if re.search(r"completion certificate|certificate of completion", n) or cat == "completion_certificates":
        extras["certificate_kind"] = "completion"
        return "certificate", "completion certificate", extras
    if cat == "tax_compliance" or "02 tax compliance" in f or re.search(r"tax compliance|\btcc\b|kra pin", n):
        extras["certificate_kind"] = "tax_compliance"
        return "certificate", "tax compliance folder or name", extras
    if "03 iso" in f or re.search(r"\biso\s?\d{4,5}\b|iso certif", n):
        extras["certificate_kind"] = "iso"
        return "certificate", "ISO certification", extras
    if cat == "certificates_registration" or "01 registration" in f or re.search(r"registration certificate|certificate of (registration|incorporation)|business (permit|licen[cs]e)|\blicen[cs]e\b|\bcr12\b", n):
        kind = "licence" if re.search(r"licen[cs]e|permit", n) else "registration"
        extras["certificate_kind"] = kind
        return "certificate", "registration or licence", extras
    if re.search(r"power of attorney|proposal forms?|bid form|bid security|declaration of (availability|exclusivity|undertaking)", n):
        if re.search(r"financial|price", n):
            extras["has_financial_content"] = True
        return "bid_annex", "bid form, power of attorney or declaration", extras
    tech = re.search(r"technical (proposal|offer|submission|bid)|methodology|tech(nical)?[_ ]prop", n)
    fin = re.search(r"financial (proposal|offer|submission|bid)|price (schedule|offer)|budget (proposal|breakdown)|fin(ancial)?[_ ]prop", n)
    if tech and fin or re.search(r"technical and financial|technical & financial|tech(nical)?[_ &]+fin", n):
        extras["has_financial_content"] = True
        return "technical_proposal", "combined technical and financial proposal (restricted until split)", extras
    if fin or (cat == "financial" and re.search(r"proposal|offer|annex 4", n)):
        return "financial_proposal", "financial proposal or offer", extras
    if re.search(r"\beoi\b|expression[s]? of interest|\breoi\b", n) or cat == "eoi":
        return "eoi", "expression of interest", extras
    if tech or (cat == "proposals" and re.search(r"proposal", n)):
        return "technical_proposal", "technical proposal", extras
    if cat in ("contracts",) or re.search(r"\bcontract\b|agreement|\bmou\b|memorandum of understanding|purchase order|\blpo\b|letter of award|notification of award|\bloa\b", n):
        if re.search(r"declaration|availability|exclusivity|form|annex", n) and not re.search(r"contract|agreement", n):
            return "bid_annex", "declaration or form filed with contracts", extras
        return "contract", "contract, agreement or award letter", extras
    if re.search(r"inception|final report|draft report|draft final|baseline report|endline|evaluation report|assessment report|study|survey report|\breport\b|presentation|questionnaire|tool[s]?\b|data collection", n):
        kind = "inception" if "inception" in n else ("final_report" if "final" in n else ("tool" if re.search(r"questionnaire|tool|data collection", n) else "report"))
        extras["deliverable_kind"] = kind
        return "deliverable", "project deliverable or report", extras
    if "05 company profiles" in f or "06 memberships" in f or "07 office" in f or re.search(r"company profile|capability statement|reference letter|recommendation|testimonial|\breferences\b|policy|membership", n):
        return "corporate", "company profile, references, policies or memberships", extras
    if re.search(r"declaration|form|annex|cover letter|bid security|power of attorney|checklist|submission letter", n):
        return "bid_annex", "bid form, annex or declaration", extras
    if cat == "proposals":
        return "technical_proposal", "filed under proposals with no clearer signal", extras
    if cat == "technical":
        extras["deliverable_kind"] = "other"
        return "deliverable", "filed under technical with no clearer signal", extras
    if cat == "financial":
        return "financial_record", "filed under financial", extras
    return "other", "no rule matched", extras


def _client_from_project(project_name: str | None) -> str | None:
    """'QRCS Somalia - Audit Services - 2026' -> 'QRCS Somalia'. Folder names lead with the client."""
    if not project_name or project_name.lower().startswith(("company corporate", "unsorted")):
        return None
    head = project_name.split(" - ")[0].strip()
    head = re.sub(r"\s+(Somalia|Kenya|Sudan|Ethiopia|Uganda)$", "", head).strip()
    return head[:60] or None


def classify(category: str, filename: str, project_folder: str = "", subject: str = "") -> Classification:
    doc_type, reason, extras = classify_type(category, filename, project_folder, subject)
    code, project_name = parse_project_folder(project_folder)
    haystack = _fold(project_folder, subject, filename)
    restricted = (doc_type in RESTRICTED_TYPES or bool(extras.get("has_financial_content"))
                  or extras.get("certificate_kind") == "tax_compliance" or bool(RESTRICTED_NAME.search(_strip_prefix(filename))))
    return Classification(
        doc_type=doc_type,
        target_table=DOC_TYPE_TABLE[doc_type],
        restricted=restricted,
        reason=reason,
        project_code=code,
        project_name=project_name,
        client=_first(_CLIENTS, haystack) or _client_from_project(project_name),
        country=_first(_COUNTRIES, haystack),
        sectors=_all(_SECTORS, haystack),
        tender_reference=tender_reference(project_folder, subject, filename),
        document_date=document_date(filename),
        has_financial_content=bool(extras.get("has_financial_content")) or doc_type in RESTRICTED_TYPES,
        certificate_kind=extras.get("certificate_kind"),
        deliverable_kind=extras.get("deliverable_kind"),
    )


_WON_SUBJECT = re.compile(r"congratulat|notification of (contract )?award|letter of award|award(ed)? (of )?(the )?contract|winning the tender|contract award|successful bidder|purchase order|\blpo\b", re.I)
_LOST_SUBJECT = re.compile(r"regret|unsuccessful|not (been )?(successful|selected|shortlisted)|not awarded", re.I)
_WON_DOC_TYPES = {"contract"}
_WON_DELIVERABLES = {"inception", "final_report", "report", "tool"}


def label_project_outcomes(rows: list[dict], today: date | None = None, pending_days: int = 120) -> dict[str, dict]:
    """Project-level win/loss labels from evidence in the same project folder.

    rows: dicts with category, filename, project_folder, subject and a
    'classification' (Classification). Evidence, strongest first:
      won  - a contract or award letter, an invoice, a completion certificate,
             or delivered reports (you only deliver what you won)
      lost - a regret or unsuccessful-bid email subject
      pending - latest proposal submitted within pending_days
      unknown - otherwise
    """
    today = today or date.today()
    projects: dict[str, dict] = {}
    for row in rows:
        c: Classification = row["classification"]
        key = c.project_code
        if not key:
            continue  # corporate folders and loose files are not bids
        p = projects.setdefault(key, {"won": [], "lost": [], "latest_submission": None, "project_name": c.project_name})
        subject = str(row.get("subject") or "")
        name = _strip_prefix(row.get("filename") or "")
        if _LOST_SUBJECT.search(subject) or _LOST_SUBJECT.search(name):
            p["lost"].append(f"subject: {subject[:80] or name[:80]}")
        if _WON_SUBJECT.search(subject):
            p["won"].append(f"subject: {subject[:80]}")
        if c.doc_type in _WON_DOC_TYPES and re.search(r"sign|contract|award|agreement|lpo|purchase order", name, re.I) and not re.search(r"draft|template|blank", name, re.I):
            p["won"].append(f"contract: {name[:80]}")
        if c.certificate_kind == "completion":
            p["won"].append(f"completion certificate: {name[:80]}")
        if c.doc_type == "financial_record" and re.search(r"invoice", name, re.I):
            p["won"].append(f"invoice: {name[:80]}")
        if c.doc_type == "deliverable" and c.deliverable_kind in _WON_DELIVERABLES and re.search(r"inception|final|report", name, re.I):
            p["won"].append(f"deliverable: {name[:80]}")
        if c.doc_type in ("technical_proposal", "financial_proposal", "eoi") and c.document_date:
            if not p["latest_submission"] or c.document_date > p["latest_submission"]:
                p["latest_submission"] = c.document_date
    labels: dict[str, dict] = {}
    for key, p in projects.items():
        if p["won"] and not p["lost"]:
            outcome, confidence = "won", ("high" if len(p["won"]) >= 2 else "medium")
        elif p["lost"] and not p["won"]:
            outcome, confidence = "lost", "high"
        elif p["won"] and p["lost"]:
            outcome, confidence = "unknown", "conflict"
        elif p["latest_submission"] and (today - date.fromisoformat(p["latest_submission"])).days <= pending_days:
            outcome, confidence = "pending", "low"
        else:
            outcome, confidence = "unknown", "none"
        labels[key] = {
            "outcome": outcome,
            "confidence": confidence,
            "evidence": (p["won"] + p["lost"])[:8],
            "project_name": p["project_name"],
        }
    return labels
