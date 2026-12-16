"""Build the BD.Cortech classification manifest from Drive metadata.

Reads manifest_by_project.csv (the index of the Drive folder "Cortech
Documents by Project"), classifies every row with metadata only, labels
project outcomes, and writes:

  <out>/classification_manifest.csv   one row per file, with target table
  <out>/classification_summary.json   counts per table, type, outcome

No document is downloaded or opened.

    python scripts/build_classification_manifest.py manifest_by_project.csv --out artifacts/bd_cortech
"""
from __future__ import annotations

import argparse
import collections
import csv
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from intelligence.document_classifier import classify, label_project_outcomes  # noqa: E402

FIELDS = (
    "category", "filename", "project_folder", "doc_type", "target_table", "restricted",
    "reason", "project_code", "client", "country", "sectors", "tender_reference",
    "document_date", "certificate_kind", "deliverable_kind", "project_outcome",
    "outcome_confidence", "training_eligible", "dedup_key",
)


def dedup_key(filename: str) -> str:
    import re
    name = re.sub(r"^20\d{2}-\d{2}-\d{2}_[^_]*_", "", str(filename or "")).casefold()
    name = re.sub(r"\s*\(\d+\)(?=\.[a-z0-9]+$)", "", name)
    return re.sub(r"[^a-z0-9.]+", "", name)


def build(rows: list[dict], today: date | None = None) -> tuple[list[dict], dict]:
    for row in rows:
        row["classification"] = classify(
            row.get("category", ""), row.get("filename", ""), row.get("project_folder", ""), row.get("subject", "")
        )
    labels = label_project_outcomes(rows, today=today)
    seen: set[str] = set()
    out: list[dict] = []
    for row in rows:
        c = row["classification"]
        label = labels.get(c.project_code or "", {"outcome": "unknown", "confidence": "none"})
        dk = dedup_key(row.get("filename", ""))
        duplicate = dk in seen
        seen.add(dk)
        eligible = (
            c.doc_type in ("technical_proposal", "eoi", "deliverable")
            and not c.restricted
            and not duplicate
        )
        out.append({
            "category": row.get("category", ""),
            "filename": row.get("filename", ""),
            "project_folder": row.get("project_folder", ""),
            "doc_type": c.doc_type,
            "target_table": c.target_table or "cortech_documents only",
            "restricted": c.restricted,
            "reason": c.reason,
            "project_code": c.project_code or "",
            "client": c.client or "",
            "country": c.country or "",
            "sectors": ";".join(c.sectors),
            "tender_reference": c.tender_reference or "",
            "document_date": c.document_date or "",
            "certificate_kind": c.certificate_kind or "",
            "deliverable_kind": c.deliverable_kind or "",
            "project_outcome": label["outcome"] if c.project_code and c.project_code != "00" else "n/a",
            "outcome_confidence": label["confidence"] if c.project_code and c.project_code != "00" else "",
            "training_eligible": eligible,
            "dedup_key": ("duplicate:" if duplicate else "") + dk,
        })
    summary = summarise(out, labels)
    return out, summary


def summarise(out: list[dict], labels: dict) -> dict:
    by_table = collections.Counter(r["target_table"] for r in out)
    by_type = collections.Counter(r["doc_type"] for r in out)
    by_ext = collections.Counter(Path(r["filename"]).suffix.lower() or "(none)" for r in out)
    proposals = [r for r in out if r["doc_type"] == "technical_proposal"]
    project_outcomes = collections.Counter(v["outcome"] for v in labels.values())
    return {
        "total_files": len(out),
        "by_target_table": dict(by_table.most_common()),
        "by_doc_type": dict(by_type.most_common()),
        "by_extension": dict(by_ext.most_common()),
        "restricted_files": sum(1 for r in out if r["restricted"]),
        "duplicate_names": sum(1 for r in out if r["dedup_key"].startswith("duplicate:")),
        "training_eligible_files": sum(1 for r in out if r["training_eligible"]),
        "technical_proposals_by_outcome": dict(collections.Counter(r["project_outcome"] for r in proposals).most_common()),
        "projects": len(labels),
        "project_outcomes": dict(project_outcomes.most_common()),
        "certificates_by_kind": dict(collections.Counter(r["certificate_kind"] for r in out if r["doc_type"] == "certificate").most_common()),
        "clients": dict(collections.Counter(r["client"] or "(unknown)" for r in out).most_common(15)),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--out", type=Path, default=ROOT / "artifacts" / "bd_cortech")
    parser.add_argument("--today", default=None, help="YYYY-MM-DD, for reproducible pending labels")
    args = parser.parse_args(argv)
    with args.manifest.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    today = date.fromisoformat(args.today) if args.today else None
    out, summary = build(rows, today=today)
    args.out.mkdir(parents=True, exist_ok=True)
    with (args.out / "classification_manifest.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(out)
    (args.out / "classification_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
