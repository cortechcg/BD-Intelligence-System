"""Regression tests for restricted-path detection over every real Drive folder path (metadata only)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from dashboard.data_library import is_restricted_path
from intelligence.restriction_rules import restriction_reason

FIXTURE = Path(__file__).parent / "fixtures" / "drive_manifest_paths.json"
ROWS = json.loads(FIXTURE.read_text())
FOLDERS = sorted({r["folder"] for r in ROWS})

RESTRICTED_FOLDERS = {
    "00 Company Corporate Documents/02 Tax Compliance",
    "00 Company Corporate Documents/04 Audited Accounts and Banking",
    "00 Company Corporate Documents/07 Office and Administrative Agreements",
}


def test_fixture_covers_the_manifest():
    assert len(ROWS) == 478 and len(FOLDERS) == 117


@pytest.mark.parametrize("folder", FOLDERS)
def test_every_drive_folder_path(folder):
    expected = folder in RESTRICTED_FOLDERS
    assert is_restricted_path(folder) is expected, folder
    for row in ROWS:
        if row["folder"] == folder and expected:
            assert is_restricted_path(f"{folder}/{row['filename']}"), row["filename"]


def test_audited_accounts_and_banking_folder_is_restricted():
    folder = "00 Company Corporate Documents/04 Audited Accounts and Banking"
    files = [r for r in ROWS if r["folder"] == folder]
    assert len(files) == 9
    assert all(is_restricted_path(f"{folder}/{r['filename']}") for r in files)
    assert is_restricted_path("00 Company Corporate Documents\\04 Audited Accounts and Banking\\Bank statement.pdf")


def test_every_manifest_file_agrees_with_the_classifier():
    extra = []
    for row in ROWS:
        path = f"{row['folder']}/{row['filename']}"
        got = is_restricted_path(path)
        if row["restricted"]:
            assert got, path
        elif got:
            extra.append(row["filename"])
    # Only the priced financial bid forms are restricted beyond the classifier.
    assert sorted(extra) == [
        "2026-07-24_cortechconsulting_Annex_A_Financial_Bid_Form_Cortech_2026.pdf",
        "2026-09-29_cortechconsulting_Annex_A_Financial_Bid_Form_Cortech_2026_P2P.pdf",
    ]


@pytest.mark.parametrize("path,restricted", [
    ("Team/CVs/Jane Doe CV.pdf", True),
    ("Team/Jane_Doe_CV.pdf", True),
    ("099 SOS/SOS_CV_Somalia.pdf", False),
    ("x/Budget 2026.xlsx", True),
    ("x/Invoice 0042.pdf", True),
    ("x/KRA PIN certificate.pdf", True),
    ("x/Bank_statement.pdf", True),
    ("x/Contract_Cortech_QRCS.pdf", True),
    ("x/Technical Proposal.pdf", False),
    ("x/ISO 9001 certificate.pdf", False),
    ("x/Inception Report.docx", False),
    ("x/Expert 4 (Finance and Contract Expert)_Declaration of Availability_.pdf", False),
    ("x/Technical and Financial Proposal.zip", False),
    ("", False),
])
def test_restricted_classes_by_name(path, restricted):
    assert is_restricted_path(path) is restricted


def test_reason_is_reported():
    assert restriction_reason("00 Company Corporate Documents/02 Tax Compliance/a.pdf") == "tax compliance folder"
