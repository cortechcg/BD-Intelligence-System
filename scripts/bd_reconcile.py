"""Reconcile the canonical library with the object store. Read-only by default.

Flags, and exits 1 when any blocking problem exists:
  * objects in the store with no document_objects row      (orphan bytes)
  * document_objects rows whose bytes are missing           (broken link)
  * bytes whose sha256 no longer matches the row            (--rehash)
  * everything in the bd_integrity_issues view              (orphans, type-row gaps,
    supersede-chain breaks, duplicates, pairs from ineligible sources, ...)

Schedule nightly on the server (cron or systemd timer) and alert on exit 1:
    python scripts/bd_reconcile.py --json
    python scripts/bd_reconcile.py --rehash --sample 50 --mark-verified   # weekly, rotating sample
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

NON_BLOCKING = {"possible_duplicate", "object_never_verified"}


def staged_keys(conn) -> set[str]:
    """Bytes held by the email/upload review queue are not orphans; they have no document_objects row until approval."""
    try:
        rows = conn.execute("SELECT object_key FROM ingestion_queue WHERE status IN ('pending_review', 'duplicate', 'rejected')")
        return {row["object_key"] for row in rows}
    except Exception:  # noqa: BLE001 - 004 not applied yet
        conn.rollback()
        return set()


def reconcile(conn, store, *, rehash: bool = False, sample: int | None = None, mark_verified: bool = False,
              seed: int | None = None) -> dict:
    from database import bd_db
    from database.object_store import sha256_hex

    rows = bd_db.objects(conn)
    db_keys = {r["object_key"]: r for r in rows if r["store"] == store.name and r["bucket"] == store.bucket}
    other_store = [r["content_hash"] for r in rows if r["store"] != store.name or r["bucket"] != store.bucket]
    store_keys = set(store.list_keys())
    staged = staged_keys(conn)
    orphan_bytes = sorted(store_keys - set(db_keys) - staged)
    missing = sorted(k for k in db_keys if k not in store_keys)
    mismatched: list[str] = []
    checked = 0
    if rehash:
        candidates = [k for k in db_keys if k in store_keys]
        if sample:
            candidates = random.Random(seed).sample(candidates, min(sample, len(candidates)))
        for key in candidates:
            checked += 1
            if sha256_hex(store.get(key)) != db_keys[key]["content_hash"]:
                mismatched.append(db_keys[key]["content_hash"])
            elif mark_verified:
                bd_db.mark_object_verified(conn, db_keys[key]["content_hash"])
    issues = bd_db.integrity_issues(conn)
    by_issue = collections.Counter(i["issue"] for i in issues)
    blocking = bool(orphan_bytes or missing or mismatched or other_store
                    or any(k not in NON_BLOCKING for k in by_issue))
    return {
        "ok": not blocking,
        "store": f"{store.name}:{store.bucket}",
        "objects_in_db": len(rows),
        "objects_in_store": len(store_keys),
        "orphan_bytes": orphan_bytes[:50],
        "orphan_bytes_count": len(orphan_bytes),
        "staged_bytes_count": len(staged & store_keys),
        "missing_bytes": missing[:50],
        "missing_bytes_count": len(missing),
        "rows_pointing_at_another_store": len(other_store),
        "rehashed": checked,
        "hash_mismatches": mismatched,
        "integrity_issues": dict(by_issue),
        "integrity_examples": [{k: str(v) for k, v in i.items()} for i in issues[:20]],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rehash", action="store_true")
    parser.add_argument("--sample", type=int, default=None)
    parser.add_argument("--mark-verified", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.mark_verified and os.getenv("BD_CORTECH_MIGRATION_CONFIRM", "").lower() != "yes":
        raise SystemExit("--mark-verified writes verified_at; set BD_CORTECH_MIGRATION_CONFIRM=yes")

    from database import bd_db
    from database.object_store import from_env

    with bd_db.connect() as conn:
        report = reconcile(conn, from_env(), rehash=args.rehash, sample=args.sample, mark_verified=args.mark_verified)
    print(json.dumps(report, indent=None if args.json else 2, default=str))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
