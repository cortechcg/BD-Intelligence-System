"""Data-driven restriction rules for Cortech documents.

A document is restricted when it carries financials or budgets, invoices, bank
details, tax/KRA records, audited accounts, contract terms, or CVs (personal
data). Restricted documents are hidden from everyone except named admins, and
their text is not extracted into the searchable library.

The rules are a plain table (RESTRICTION_RULES) so they can be reviewed and
extended without touching code paths, plus the shared classifier in
intelligence.document_classifier, which decides the document type. Folder rules
apply to every file inside a folder; name rules apply to the file name.

Checked against the Drive metadata manifest (478 files): every file the
classifier marks restricted is restricted here, and the only extra files are
two "Annex A Financial Bid Form" files, which carry prices and are restricted
on purpose.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath

from intelligence.document_classifier import classify

RESTRICTION_RULES: dict[str, list] = {
    # (pattern on a folder name, reason)
    "restricted_folders": [
        (r"(^|\s)0?4\b.*\b(audited|accounts|bank|banking|financial)", "audited accounts or banking folder"),
        (r"\baudited accounts\b|\bbanking\b", "audited accounts or banking folder"),
        (r"(^|\s)0?2\b.*\btax\b|\btax compliance\b|\bkra\b", "tax compliance folder"),
        (r"\b(cvs?|curriculum vitae|resumes?|key experts?|personnel)\b", "CV folder"),
        (r"\b(financial (proposals?|offers?)|budgets?|invoices?|payroll)\b", "financial folder"),
        (r"(^|\s)0?7\b.*\b(agreements?|contracts?)\b", "agreements folder"),
    ],
    # (pattern on the file name with _ and - turned into spaces, reason)
    "restricted_names": [
        (r"financial statements?|trial balance|balance sheet|\bswift\b", "financial statements or bank transfer"),
        (r"\bcontracts?\b|sub ?contract|\bmou\b|memorandum of understanding|contract terms|subcontractor|"
         r"contractor declaration|award notification|\bagreements?\b", "contract or award"),
        (r"\b(cv|cvs|curriculum vitae|resume)\b", "CV (personal data)"),
        (r"financial bid form|price schedule|priced bill", "priced bid form"),
    ],
    # Archives are expanded and each member judged on its own.
    "skip_extensions": [".zip"],
    "name_exceptions": [r"declaration of (availability|exclusivity)", r"long term agreements?", r"\bsos cv\b|\bcv somalia\b"],
}

_FOLDERS = [(re.compile(p, re.I), why) for p, why in RESTRICTION_RULES["restricted_folders"]]
_NAMES = [(re.compile(p, re.I), why) for p, why in RESTRICTION_RULES["restricted_names"]]
# Every project folder in the Drive library (metadata only, folder names only).
KNOWN_FOLDERS = frozenset(('00 Company Corporate Documents/01 Registration and Licences', '00 Company Corporate Documents/02 Tax Compliance', '00 Company Corporate Documents/03 ISO Certification', '00 Company Corporate Documents/04 Audited Accounts and Banking', '00 Company Corporate Documents/05 Company Profiles and References', '00 Company Corporate Documents/06 Memberships', '00 Company Corporate Documents/07 Office and Administrative Agreements', '001 ACF - Digital Health Development - 2025', '002 Action medeor - Evaluation SOM 6000220 - 2026', '003 Action medeor - NURTURE Feasibility Study - 2026', '004 Action medeor - TPM Stronger Together (SOM_6000240) - 2025', '005 ADT - Consortium Contract - 2026', '006 ADT - Fodder Banks Somalia - 2025', '007 ADT - Kenya Meat Project (KE-SD0L-532305) - 2026', '008 ADT and UBK - SOMLITS Consortium - 2025', '009 AECF - FIG Somalia Final Evaluation - 2025', '010 AECF - IIW-SS SGBVH and Safeguarding Training - 2025', '011 AECF - Sida Energy Access Programme Evaluation - 2025', '012 Aotea - Partnership Proposal - 2026', '013 BK Plus - World Bank Somalia Assignment - 2024-2025', '014 CARE Somalia - TPM Girls Education Accelerator - 2026', '015 CHIP Consulting - Research Services Somalia RFP - 2024', '016 CHIP Consulting - UNICEF Kenya CTC Proposal - 2025', '017 Christian Aid - End-of-Project Evaluation - 2026', '018 Concern Worldwide - Cash Consortium Comparative Learning Study - 2026', '019 Datawise Africa - WB Kenya Household Businesses Data Collection - 2026', '020 Don Bosco Tech Africa - DBTAGP-II GEI - 2025', '021 DRC - BORESHA NABAD Project Proposal (with Deepwork) - 2025', '022 DRC Kenya - ABLI-G II Endline Evaluation - 2026', '023 DRC Kenya - Business Needs Assessment and BDS Mapping (RFP 317781) - 2025', '024 DRC Kenya - Development of SOPs for Localization (KEN-304588) - 2024', '025 DRC Kenya - Mapping of Financial Service Providers for Refugees - 2025', '026 DRC Kenya - Pathway to Prosperity (P2P) Research Learning and Endline - 2025-2026', '027 DRC Somalia - BD Strategy and Programme Support (RFP-SOM-CO-25-005) - 2025-2026', '028 DRC Somalia - Water for Resilience Baseline (RFP-SOM-HGA-2026-003) - 2026', '029 DT Global - IRIS RFP P1006-A-AGR-020 - 2025', '030 EAC - SRI Technical Proposal - 2024', '031 ECS - TPM Services PROC_ECS_2025_027 - 2026', '032 FIPS Africa - Proposal - 2026', '033 FSRP Kenya - Mid-Term Review EOI - 2026', '034 GAIN - CAN_I Data Collection Kenya - 2026', '035 GCERF - HIDIG Funding Proposal - 2025', '036 GIZ - CSFP Project Kismayo (83476117) - 2024', '037 GIZ - FGM Project Proposal (with DAB) - 2024', '038 GIZ - M and E Support Services (83482584) - 2025', '039 GIZ - Mid-Term Review (10033642) - 2026', '040 GIZ - Somalia Remuneration Survey (83452392, 83477084) - 2024-2025', '041 GIZ - Tender 83470820 - 2024', '042 GIZ - Tender 83484249 - 2025', '043 GIZ - Third Party Monitoring (81314821) - 2025', '044 GIZ - WSCF Hirshabelle (83483903) - 2025', '045 GREDO - Green Skills Best Practices Documentation - 2025', '046 GVRC - Gender Index Consultancy - 2026', '047 Heifer - KLMP Annual Outcome Monitoring Survey - 2026', '048 Heifer HPI - AyuTE AgriTech Landscape Survey - 2025-2026', '049 IBF International - Proposal Annexes (75037654, 74989609) - 2024', '050 IBF International - SME and MSME Livelihood Development (78355448) - 2024', '051 IBF International - WFP Impact Evaluation Services (HQ24NF233) - 2024', '052 ICPAC - Anticipatory Action Pilot Mandera-Moyale - 2026', '053 IGAD - CEWARN Climate Security Strategy - 2026', '054 IGAD - Land Governance End-of-Project Evaluation - 2025-2026', '055 IGAD - TPM Ethiopia Displacement Response EOI - 2026', '056 IOM - FMP Protocol Monitoring Framework and Scorecard - 2024-2025', '057 IOM Somalia - LTA for MEAL Services (with IDCG) - 2025', '058 IOM Somalia - TPM EOI (with IDCG) - 2024', '059 KeNHA - HIV-AIDS Awareness Gari-Rhamu Sub-Contract - 2026', '060 Kenya Red Cross - End-Term Evaluations (PRF29115, PRF30673) - 2025-2026', '061 KEWASIP - Baseline Assessment EOI - 2026', '062 KUSH - TPM Sudan - 2024', '063 KUSP2 Kenya - Harmonised Licensing Guidelines EOI - 2025', '064 Lochan and Co - Partnership MOU - 2026', '065 LuxDev - Institutional Assessments EOI (OPE-KGL 24 6844) - 2024', '066 MFBE Somalia - Fisheries Project (SSFDP) EOIs - 2025-2026', '067 MoAI Somalia FSRP - EOIs - 2025-2026', '068 MoAI Somalia RLRP - Community Early Warning and DRR Training - 2026', '069 MoAI Somalia RLRP - Other Tenders and EOIs - 2025-2026', '070 MoECHE Somalia - Rajo Kaaba Training EOI - 2026', '071 MoEWR Somalia - HARECT RBF Design EOI - 2026', '072 MoF Somalia PIU - EOIs (SCALED-UP, DRIVE) - 2025-2026', '073 MoICT Somalia - ESIA and RAP Fibre Optic EOI - 2026', '074 MoLSA Somalia - USR Data Collection EOI - 2024', '075 MPWRH Somalia - Utilities Accommodation Policy EOI - 2025', '076 Muslim Aid - TPM Project 2025-16 - 2025', '077 NACONEK - Skills Development and Employment - 2026', '078 NAVCDP Kenya - Business Accelerator EOIs - 2026', '079 NLA Somalia - Digital Systems Consultancy - 2026', '080 Norwegian Embassy - Contract - 2025', '081 NRC - Labour Market Assessment Jowhar - 2024', '082 Otium Services - Somalia Partnership MOU - 2024', '083 PASGR - AfW Phase II Endline Evaluation - 2026', '084 Peace Winds Japan - KAP Survey Dadaab - 2024', '085 PGI - Communication Strategy Development - 2024-2025', '086 PGI - Market Systems Analysis Garissa and Tana River - 2024-2025', '087 QRCS Somalia - Audit Services - 2026', '088 QRCS Somalia - Proposal - 2025', '089 QRCS Somalia - Small Business Management Training - 2026', '090 RACIDA - USAID BHA GR00169 Evaluations - 2025', '091 Save the Children - Danida SPA Endline Baidoa - 2025', '092 Save the Children - Danida SPA Mid-Term Evaluation - 2024', '093 Save the Children - National Agricultural Extension Policy EOI - 2025', '094 Save the Children - School Safety and Learning Continuity (GPE) - 2026', '095 Save the Children - TPM FARID Project - 2026', '096 SFERE - AfDB Feasibility Studies Consortium - 2025', '097 SODMA Somalia - ADRIFI Impact-Based Forecasting EOI - 2026', '098 Somaliland FSRP - Baseline Survey EOI (with DAB-DRT) - 2025', '099 SOS Children Villages Somalia - National Strategy 2027-2030 - 2026', '100 Swiss Solidarity - Final Evaluation - 2024', '101 Terre des Hommes - End of Project Evaluation - 2024', '102 TradeMark Africa - MEL Partner - 2025', '103 UNCDF - FDS Final Evaluation - 2025', '104 UNICEF Somalia (with BK Plus) - Education and Health Sector Decentralization - 2026', '105 WHH - KEN 1202 Endline Evaluation - 2025', '106 WHH - Technical Strengthening Support Assessment - 2025', '107 WHH Somalia - Nutrition Cluster Strategy - 2025', '108 WVI - BHA Multisector Emergency Response End of Project Evaluation - 2023', '109 ZIZI Afrique - M and E Consultancy - 2025', '999 Unsorted'))

_EXCEPTIONS = [re.compile(p, re.I) for p in RESTRICTION_RULES["name_exceptions"]]


def _parts(path: str) -> list[str]:
    return [p.strip() for p in str(path or "").replace("\\", "/").split("/") if p.strip()]


def folder_restriction(folder: str) -> str | None:
    name = str(folder or "").strip().lower()
    for rx, why in _FOLDERS:
        if rx.search(name):
            return why
    return None


def restriction_reason(path: str, *, is_folder: bool = False) -> str | None:
    """Why this path is restricted, or None. Accepts a file path or a folder path."""
    parts = _parts(path)
    if not parts:
        return None
    last = parts[-1]
    # Drive file names sometimes have no extension, so the last part counts as a folder only when asked,
    # or when the whole path is a known Drive folder (a project folder like "064 ... MOU ..." or a corporate folder).
    looks_like_file = not is_folder and "/".join(parts) not in KNOWN_FOLDERS
    folders = parts if not looks_like_file else parts[:-1]
    for folder in folders:
        why = folder_restriction(folder)
        if why:
            return why
    if not looks_like_file:
        return None
    if PurePosixPath(last).suffix.lower() in RESTRICTION_RULES["skip_extensions"]:
        return None
    plain = re.sub(r"[_\-]+", " ", last)
    if classify("", plain, "/".join(folders)).restricted:
        return "restricted document type"
    # "Long Term Agreement (LTA)" names a framework tender, not a signed agreement.
    plain_names = re.sub(r"long term agreements?", " ", plain, flags=re.I)
    # Exceptions only soften the name rules below (e.g. "SOS_CV_Somalia" is a client name, not a CV).
    if any(rx.search(plain) for rx in _EXCEPTIONS):
        return None
    for rx, why in _NAMES:
        if rx.search(plain_names):
            return why
    return None


def is_restricted(path: str, *, is_folder: bool = False) -> bool:
    return restriction_reason(path, is_folder=is_folder) is not None
