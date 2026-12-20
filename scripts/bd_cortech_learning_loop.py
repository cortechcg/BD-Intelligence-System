"""BD.Cortech continuous-learning loop. Runs on the always-on server; no GPU.

The canonical library is the only training source. A document enters training
only when the database marks it training_eligible (submitted proposals and
EOIs, reference CVs and deliverables; never drafts, restricted or lost bids).
A trigger on cortech_documents queues learning_events; this script consumes them.

    process-events   learning_events -> training_pairs (bd_add_training_pairs / bd_sync_pairs_with_source)
    export           freeze a dataset version and write train/eval/test JSONL
    check-trigger    decide whether a fine-tune is due; --queue adds a training_runs row
    register         record a trained GGUF and its eval report in model_versions
    promote          mark an approved version deployed (after deploy_bd_cortech.sh)
    rollback         put the previous deployed version back

Engine-agnostic: BD_DATABASE_URL points at Supabase Postgres or self-hosted
PostgreSQL. Commands that write need BD_CORTECH_MIGRATION_CONFIRM=yes.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from intelligence.training_pairs import (  # noqa: E402
    TrainingPair,
    build_pairs,
    export_jsonl,
    should_trigger_training,
)

DEFAULT_BASE_MODEL = "unsloth/Qwen3.5-4B"
FALLBACK_BASE_MODEL = "unsloth/Qwen3.5-2B"
MODEL_NAME = "bd.cortech"
CONFIRM_ENV = "BD_CORTECH_MIGRATION_CONFIRM"


def require_confirmation() -> None:
    if os.getenv(CONFIRM_ENV, "").strip().lower() != "yes":
        raise SystemExit(f"Refusing to write: set {CONFIRM_ENV}=yes.")


# ── Pure steps (unit-tested) ───────────────────────────────────────────────

def pairs_for_event(event: dict, doc: dict | None) -> tuple[str, list[dict]]:
    """Return (action, rows): 'insert' new pairs, 'sync' existing ones, or 'skip'."""
    kind = event.get("event")
    if kind in ("outcome_changed", "no_longer_eligible"):
        return "sync", []
    if kind != "became_eligible" or not doc:
        return "skip", []
    if doc.get("restricted") or doc.get("training_eligible") is False:
        return "skip", []
    return "insert", [pair.as_row() for pair in build_pairs(doc)]


def rows_to_pairs(rows: list[dict]) -> list[TrainingPair]:
    keep = set(TrainingPair.__dataclass_fields__)
    out = []
    for row in rows:
        data = {k: v for k, v in row.items() if k in keep and v is not None}
        for key in ("source_document_id",):
            if key in data:
                data[key] = str(data[key])
        out.append(TrainingPair(**data))
    return out


def next_version(existing: list[int]) -> int:
    return (max(existing) if existing else 0) + 1


def choose_rollback_target(versions: list[dict]) -> dict | None:
    """The most recently deployed version before the current one."""
    history = sorted((v for v in versions if v.get("deployed_at") and v.get("status") in ("retired", "deployed")),
                     key=lambda v: str(v["deployed_at"]), reverse=True)
    current = next((v for v in history if v["status"] == "deployed"), None)
    return next((v for v in history if v is not current and v["status"] == "retired"), None)


def gpu_job_steps(run_id: str, dataset_version: int, base_model: str) -> list[str]:
    ds = f"artifacts/bd_cortech_datasets/v{dataset_version:04d}"
    return [
        "Rent one GPU with 24 GB+ VRAM (L4, A10G, RTX 4090 or A100) on RunPod, Vast.ai or Lambda; delete it after the run.",
        f"Copy {ds}/ and training/ to the instance (the dataset is exported from the library; nothing else is needed).",
        "pip install -r training/requirements-gpu.txt",
        f"python training/train_bd_cortech.py --dataset {ds} --base-model {base_model} --run-id {run_id} --out runs/{run_id}",
        f"python training/eval_gate.py --report runs/{run_id}/eval_outputs.jsonl --baseline runs/{run_id}/baseline_outputs.jsonl --out runs/{run_id}/eval_report.json",
        f"Download runs/{run_id}/bd-cortech-Q4_K_M.gguf and eval_report.json, then delete the instance.",
        f"python scripts/bd_cortech_learning_loop.py register --run-id {run_id} --version <v> --gguf <path> --eval-report <path>",
        "bash training/deploy_bd_cortech.sh <v> <path-to-gguf>   # on the laptop / Ollama host",
        "python scripts/bd_cortech_learning_loop.py promote --version <v>",
    ]


# ── Commands (psycopg connection) ──────────────────────────────────────────

def cmd_process_events(conn, limit: int) -> dict:
    require_confirmation()
    from database import bd_db

    events = conn.execute(
        "SELECT * FROM learning_events WHERE status = 'pending' ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED", (limit,)
    ).fetchall()
    stats = {"events": len(events), "pairs_inserted": 0, "synced": 0, "skipped": 0, "failed": 0}
    for event in events:
        try:
            doc = conn.execute("SELECT * FROM bd_cortech_training_corpus WHERE id = %s", (event["document_id"],)).fetchone()
            action, rows = pairs_for_event(event, dict(doc) if doc else None)
            if action == "insert":
                stats["pairs_inserted"] += bd_db.add_training_pairs(conn, rows)
            elif action == "sync":
                bd_db.sync_pairs_with_source(conn, str(event["document_id"]))
                stats["synced"] += 1
            else:
                stats["skipped"] += 1
            conn.execute("UPDATE learning_events SET status = %s, processed_at = NOW(), attempts = attempts + 1 WHERE id = %s",
                         ("skipped" if action == "skip" else "done", event["id"]))
        except Exception as exc:  # noqa: BLE001
            stats["failed"] += 1
            conn.execute("UPDATE learning_events SET status = 'failed', last_error = %s, attempts = attempts + 1 WHERE id = %s",
                         (str(exc)[:500], event["id"]))
    return stats


def cmd_export(conn, out_dir: Path, reason: str) -> dict:
    require_confirmation()
    versions = [r["version"] for r in conn.execute("SELECT version FROM training_dataset_versions")]
    version = next_version(versions)
    rows = conn.execute(
        "SELECT p.* FROM training_pairs p JOIN cortech_documents d ON d.id = p.source_document_id "
        "WHERE p.retired_in_version IS NULL AND d.training_eligible"
    ).fetchall()
    new = [r for r in rows if r["dataset_version"] is None]
    manifest = export_jsonl(rows_to_pairs([dict(r) for r in rows]), out_dir, version)
    conn.execute(
        "INSERT INTO training_dataset_versions (version, pair_count, train_count, eval_count, test_count, new_pairs, "
        "manifest_sha256, trigger_reason) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (version, len(rows), manifest["counts"]["train"], manifest["counts"]["eval"], manifest["counts"]["test"],
         len(new), manifest["sha256"], reason),
    )
    conn.execute("UPDATE training_pairs SET dataset_version = %s WHERE dataset_version IS NULL AND id = ANY(%s)",
                 (version, [r["id"] for r in new]))
    return manifest


def cmd_check_trigger(conn, queue: bool, base_model: str) -> dict:
    active = conn.execute("SELECT 1 FROM training_runs WHERE status IN ('queued','provisioning','running','evaluating')").fetchone()
    if active:
        return {"should_train": False, "reason": "a run is already queued or running"}
    last = conn.execute("SELECT * FROM training_runs WHERE status = 'passed' ORDER BY finished_at DESC NULLS LAST LIMIT 1").fetchone()
    last_version = (last or {}).get("dataset_version") or 0
    pairs = conn.execute(
        "SELECT p.dataset_version, p.split, p.outcome, p.source_document_id FROM training_pairs p "
        "JOIN cortech_documents d ON d.id = p.source_document_id "
        "WHERE p.retired_in_version IS NULL AND p.weight > 0 AND d.training_eligible"
    ).fetchall()
    new_pairs = [p for p in pairs if (p["dataset_version"] or 10**9) > last_version]
    days = None
    if last and last.get("finished_at"):
        days = (datetime.now(timezone.utc) - last["finished_at"]).days
    decision = should_trigger_training(
        new_pairs=len(new_pairs),
        total_train_pairs=sum(p["split"] == "train" for p in pairs),
        days_since_last_run=days,
        new_won_proposals=len({p["source_document_id"] for p in new_pairs if p["outcome"] == "won"}),
    )
    result = {"should_train": decision.should_train, "reason": decision.reason}
    if decision.should_train and queue:
        require_confirmation()
        version = conn.execute("SELECT max(version) AS v FROM training_dataset_versions").fetchone()["v"]
        if not version:
            raise SystemExit("export a dataset version first")
        run = conn.execute(
            "INSERT INTO training_runs (dataset_version, base_model, method, status, trigger_reason, requested_by) "
            "VALUES (%s, %s, 'bf16_lora', 'queued', %s, 'bd_cortech_learning_loop') RETURNING id, dataset_version",
            (version, base_model, decision.reason),
        ).fetchone()
        result["run_id"] = str(run["id"])
        result["next_steps"] = gpu_job_steps(str(run["id"]), run["dataset_version"], base_model)
    return result


def cmd_register(conn, run_id: str, version: str, gguf: Path | None, eval_report: Path, base_model: str) -> dict:
    require_confirmation()
    report = json.loads(eval_report.read_text(encoding="utf-8"))
    status = "approved" if report.get("passed") else "rejected"
    digest, size = None, None
    if gguf and gguf.exists():
        h = hashlib.sha256()
        with gguf.open("rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                h.update(block)
        digest, size = h.hexdigest(), gguf.stat().st_size
    conn.execute(
        "INSERT INTO model_versions (model_name, version, ollama_tag, training_run_id, base_model, quantization, "
        "gguf_sha256, size_bytes, eval_score, baseline_score, status, notes) "
        "VALUES (%s, %s, %s, %s, %s, 'Q4_K_M', %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (model_name, version) DO UPDATE SET status = EXCLUDED.status, eval_score = EXCLUDED.eval_score, "
        "baseline_score = EXCLUDED.baseline_score, gguf_sha256 = EXCLUDED.gguf_sha256, notes = EXCLUDED.notes",
        (MODEL_NAME, version, f"{MODEL_NAME}:{version}", run_id, base_model, digest, size,
         report.get("candidate_score"), report.get("baseline_score"), status,
         "; ".join(report.get("failures", []))[:1000] or None),
    )
    conn.execute("UPDATE training_runs SET status = %s, eval_report = %s::jsonb, finished_at = NOW() WHERE id = %s",
                 ("passed" if report.get("passed") else "failed", json.dumps(report), run_id))
    return {"version": version, "status": status}


def cmd_promote(conn, version: str, host: str) -> dict:
    require_confirmation()
    target = conn.execute("SELECT * FROM model_versions WHERE model_name = %s AND version = %s", (MODEL_NAME, version)).fetchone()
    if not target or target["status"] not in ("approved", "retired"):
        raise SystemExit(f"{version} is not an approved candidate")
    conn.execute("UPDATE model_versions SET status = 'retired' WHERE model_name = %s AND status = 'deployed'", (MODEL_NAME,))
    conn.execute("UPDATE model_versions SET status = 'deployed', deployed_host = %s, deployed_at = NOW() WHERE id = %s",
                 (host, target["id"]))
    return {"deployed": target["ollama_tag"]}


def cmd_rollback(conn, host: str) -> dict:
    require_confirmation()
    versions = [dict(r) for r in conn.execute("SELECT * FROM model_versions WHERE model_name = %s", (MODEL_NAME,))]
    target = choose_rollback_target(versions)
    if not target:
        raise SystemExit("no earlier deployed version to roll back to")
    conn.execute("UPDATE model_versions SET status = 'rolled_back' WHERE model_name = %s AND status = 'deployed'", (MODEL_NAME,))
    conn.execute("UPDATE model_versions SET status = 'deployed', deployed_host = %s, deployed_at = NOW() WHERE id = %s",
                 (host, target["id"]))
    return {"deployed": target["ollama_tag"], "next": f"bash training/deploy_bd_cortech.sh --rollback {target['version']}"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("process-events"); p.add_argument("--limit", type=int, default=100)
    p = sub.add_parser("export"); p.add_argument("--out", type=Path, default=ROOT / "artifacts" / "bd_cortech_datasets"); p.add_argument("--reason", default="manual")
    p = sub.add_parser("check-trigger"); p.add_argument("--queue", action="store_true"); p.add_argument("--base-model", default=DEFAULT_BASE_MODEL)
    p = sub.add_parser("register"); p.add_argument("--run-id", required=True); p.add_argument("--version", required=True)
    p.add_argument("--gguf", type=Path); p.add_argument("--eval-report", type=Path, required=True); p.add_argument("--base-model", default=DEFAULT_BASE_MODEL)
    p = sub.add_parser("promote"); p.add_argument("--version", required=True); p.add_argument("--host", default="laptop-ollama")
    p = sub.add_parser("rollback"); p.add_argument("--host", default="laptop-ollama")
    args = parser.parse_args(argv)

    from database import bd_db

    with bd_db.connect() as conn:
        if args.cmd == "process-events":
            out = cmd_process_events(conn, args.limit)
        elif args.cmd == "export":
            out = cmd_export(conn, args.out, args.reason)
        elif args.cmd == "check-trigger":
            out = cmd_check_trigger(conn, args.queue, args.base_model)
        elif args.cmd == "register":
            out = cmd_register(conn, args.run_id, args.version, args.gguf, args.eval_report, args.base_model)
        elif args.cmd == "promote":
            out = cmd_promote(conn, args.version, args.host)
        else:
            out = cmd_rollback(conn, args.host)
    print(json.dumps(out, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
