"""Background worker for dashboard-triggered runs and recurring discovery.

Runs as a separate Render service. LLM calls take minutes, so a trigger cannot
be executed inside an HTTP request.

Manual jobs call the same single-URL pipeline function as the CLI:

    main.submit_single_url(url, force=..., retry_dead_letter=...)

That is the same function ``python main.py --submit-url`` calls. There is no
parallel job-pipeline implementation — the recurring discovery path also calls
the existing source adapters and opportunity ledger, without analysis/drafting.
Spend cap, dead-letter, resume and the consultancy gate remain in the job path.

Two controls live here and nowhere else, because they are about *requests*,
not about the pipeline:

* the **aggregate cap** (DASHBOARD_AGGREGATE_CAP_USD) — checked before a
  claimed job is started, against spend recorded on trigger rows;
* **cancel** — the heartbeat sees ``cancel_requested_at`` and calls
  ``utils.observability.request_run_halt()`` before the next model call; and
* one **two-hour discovery schedule**, enabled only for the exact production
  worker identity and protected by a durable Supabase lease.

    python -m dashboard.worker
"""
from __future__ import annotations

import os
import signal
import sys
import threading
import time
import uuid

from loguru import logger

from config import require_env
from dashboard import settings, triggers
from database.supabase_client import get_supabase, rewind_opportunity_stage
from utils.errors import ErrorType, RunHaltRequested, SpendCapError, classify_exception
from utils.observability import (
    configure_logging,
    latest_run_spend_snapshot,
    request_run_halt,
)
from utils.urls import canonicalize_url

_stop = threading.Event()

#: The one Render service allowed to consume the production scope. Any other
#: service running this image (BD-Intelligence-System, a preview, a hand-made
#: copy) resolves to idle unless it is explicitly given a non-production scope.
PRODUCTION_WORKER_SERVICE = "cortech-bd-worker"
SCOPE_ENV = "DASHBOARD_WORKER_SCOPE"
#: Off Render, production is never the default. Set to "1" only to run the
#: production queue from a laptop on purpose (for example during an outage).
LOCAL_PRODUCTION_OVERRIDE_ENV = "DASHBOARD_WORKER_ALLOW_LOCAL_PRODUCTION"
REGISTRY_INTERVAL_SECONDS = 60.0
DISCOVERY_INTERVAL_SECONDS = 2 * 60 * 60
DISCOVERY_LEASE_SECONDS = 900
DISCOVERY_POLL_SECONDS = 30.0
_last_schedule_unavailable_log = 0.0


def worker_identity(env: dict | None = None) -> dict:
    env = os.environ if env is None else env
    return {
        "service_name": str(env.get("RENDER_SERVICE_NAME") or "").strip(),
        "service_id": str(env.get("RENDER_SERVICE_ID") or "").strip(),
        "instance_id": str(env.get("RENDER_INSTANCE_ID") or "").strip(),
        "git_commit": str(env.get("RENDER_GIT_COMMIT") or "").strip()[:12],
        "on_render": bool(env.get("RENDER") or env.get("RENDER_SERVICE_ID")),
    }


def resolve_worker_scope(env: dict | None = None) -> tuple[str | None, str]:
    """Which queue scope this process consumes, and why. ``None`` = idle.

    * On Render, production belongs to the service named cortech-bd-worker
      and to no other, whatever its environment says.
    * Another Render service may consume ``staging`` or ``test`` only when
      DASHBOARD_WORKER_SCOPE says so; otherwise it idles.
    * Off Render, DASHBOARD_WORKER_SCOPE must be set; production also needs
      DASHBOARD_WORKER_ALLOW_LOCAL_PRODUCTION=1.
    """
    env = os.environ if env is None else env
    ident = worker_identity(env)
    raw = str(env.get(SCOPE_ENV) or "").strip().lower()
    if raw and raw not in triggers.SCOPES:
        return None, f"{SCOPE_ENV}={raw!r} is not one of {', '.join(triggers.SCOPES)}"
    name = ident["service_name"]
    if ident["on_render"]:
        if name == PRODUCTION_WORKER_SERVICE:
            if raw and raw != triggers.PRODUCTION:
                return raw, f"{name} explicitly set to {raw}"
            return triggers.PRODUCTION, f"Render service {name} owns the production queue"
        if raw == triggers.PRODUCTION or not raw:
            return None, (
                f"Render service {name or ident['service_id'] or 'unknown'} is not "
                f"{PRODUCTION_WORKER_SERVICE}; it may not consume production triggers"
            )
        return raw, f"Render service {name or ident['service_id']} set to {raw}"
    if not raw:
        return None, f"not on Render and {SCOPE_ENV} is unset"
    if raw == triggers.PRODUCTION and str(env.get(LOCAL_PRODUCTION_OVERRIDE_ENV) or "") != "1":
        return None, (
            f"production from a local process needs {LOCAL_PRODUCTION_OVERRIDE_ENV}=1"
        )
    return raw, f"local process set to {raw}"


def production_discovery_enabled(env: dict | None = None, scope: str | None = None) -> bool:
    """Only the existing, exact-name Render worker may schedule production discovery."""
    env = os.environ if env is None else env
    identity = worker_identity(env)
    return bool(
        identity["on_render"]
        and identity["service_name"] == PRODUCTION_WORKER_SERVICE
        and (scope or resolve_worker_scope(env)[0]) == triggers.PRODUCTION
    )


def run_scheduled_discovery_if_due(
    scope: str,
    *,
    env: dict | None = None,
    runner=None,
    schedule_store=None,
) -> bool:
    """Claim the durable schedule lease and run one source-only pass if due."""
    global _last_schedule_unavailable_log
    if not production_discovery_enabled(env, scope):
        return False

    if schedule_store is None:
        from database import discovery_schedule as schedule_store
    try:
        token, claimed = schedule_store.claim_due(lease_seconds=DISCOVERY_LEASE_SECONDS)
    except Exception as exc:
        now = time.monotonic()
        if now - _last_schedule_unavailable_log >= 300:
            logger.error(
                "automatic discovery is unavailable; apply "
                "supabase_migration_discovery_schedule.sql before enabling it "
                f"({type(exc).__name__})"
            )
            _last_schedule_unavailable_log = now
        return False
    if not claimed:
        return False

    logger.info("scheduled discovery lease acquired; interval=2h; mode=discovery-only")
    try:
        if runner is None:
            import main as pipeline
            runner = pipeline.run_scheduled_discovery
        summary = runner() or {}
        failures = int(summary.get("source_failures") or 0)
        checked = int(summary.get("sources_checked") or 0)
        outcome = "partial" if failures else "success"
        error = f"{failures} source check(s) failed; source-level backoff will retry them." if failures else ""
        finished = schedule_store.finish(
            token,
            outcome=outcome,
            error=error,
            summary=summary,
            interval_seconds=DISCOVERY_INTERVAL_SECONDS,
        )
        logger.info(
            f"scheduled discovery finished outcome={outcome} sources_ok={checked} "
            f"sources_failed={failures} discovered={summary.get('candidates', 0)} "
            f"duplicates={summary.get('duplicates', 0)} filtered={summary.get('filtered', 0)} "
            f"stored={summary.get('stored', 0)} lease_released={finished}"
        )
    except Exception as exc:
        logger.exception(f"scheduled discovery failed ({type(exc).__name__})")
        try:
            schedule_store.finish(
                token,
                outcome="failure",
                error=f"Scheduled discovery failed ({type(exc).__name__}).",
                summary={},
                interval_seconds=DISCOVERY_INTERVAL_SECONDS,
            )
        except Exception:
            logger.exception("could not release failed discovery schedule lease")
    return True


def _handle_signal(signum, _frame):
    logger.info(f"worker received signal {signum}; finishing current run then exiting")
    _stop.set()


def _ledger_snapshot(source_url: str) -> dict:
    """Re-read the real ledger row after a run. Never invents an outcome."""
    canonical = canonicalize_url(source_url) or source_url
    try:
        res = (
            get_supabase()
            .table("opportunity_processing")
            .select("state,pipeline_stage,draft_fail_count,last_error")
            .eq("source_url", canonical)
            .limit(1)
            .execute()
        )
        rows = res.data or []
        return rows[0] if rows and isinstance(rows[0], dict) else {}
    except Exception as exc:
        logger.warning(f"could not re-read ledger after run (non-fatal): {exc}")
        return {}


def _failure_from_ledger(snapshot: dict) -> tuple[str, str, str]:
    """Map the ledger's own words to (status, error_kind, error_message).

    The reason shown in the UI is whatever the ledger actually recorded — this
    function classifies it, it does not author it.
    """
    state = (snapshot.get("state") or "").strip()
    last_error = (snapshot.get("last_error") or "").strip()
    low = last_error.lower()

    if state == "dead_letter":
        return "failed", "DEAD_LETTER", last_error or (
            "drafting dead-lettered after 3 failures (ADR 011 §5)"
        )
    if "cancelled" in low or "halted at operator request" in low:
        return "cancelled", ErrorType.CANCELLED, last_error
    if "spend cap" in low or "max_run_cost_usd" in low:
        return "failed", ErrorType.SPEND_CAP_ERROR, last_error
    if "rejected the api key" in low or "401 invalid" in low:
        return "failed", ErrorType.AUTH_ERROR, last_error
    if "analysis timed out" in low or "timed out after" in low:
        return "failed", ErrorType.TIMEOUT_ERROR, last_error
    if "rate limit" in low:
        return "failed", ErrorType.RATE_LIMIT_ERROR, last_error
    if any(marker in low for marker in (
        "analysis returned empty",
        "not a json object",
        "empty analysis payload",
        "no text in the reply",
        "stop_reason=",
        "schema validation failed",
        "empty document",
        "analysis failed",
    )):
        return "failed", ErrorType.ANALYSIS_ERROR, last_error
    if last_error:
        return "failed", ErrorType.INGESTION_ERROR, last_error
    return "failed", ErrorType.INGESTION_ERROR, (
        "the pipeline did not produce a result and recorded no error; "
        f"ledger state={state or 'unknown'}, "
        f"stage={snapshot.get('pipeline_stage') or 'unknown'}"
    )


def _result_summary(result: dict | None, snapshot: dict) -> dict:
    """A small, explicitly non-authoritative echo for the queue list."""
    summary = {
        "ledger_state": snapshot.get("state"),
        "pipeline_stage": snapshot.get("pipeline_stage"),
        "draft_fail_count": snapshot.get("draft_fail_count"),
    }
    if isinstance(result, dict):
        # These are the keys OpportunityContext.to_result() actually emits.
        summary.update({
            "recommendation": result.get("recommendation"),
            "score": result.get("score"),
            "client": result.get("client"),
            "deadline": result.get("deadline"),
            "estimated_cost_usd": result.get("estimated_cost_usd"),
            "draft_path": result.get("_draft_path"),
        })
        summary["has_draft"] = bool(result.get("proposal_sections"))
        sections = result.get("proposal_sections")
        gate = sections.get("quality_gate") if isinstance(sections, dict) else None
        if isinstance(gate, dict):
            summary["quality_gate"] = gate.get("status")
            summary["quality_score"] = gate.get("score")
        panel = sections.get("panel_grade") if isinstance(sections, dict) else None
        if isinstance(panel, dict) and panel.get("status"):
            summary["panel_status"] = panel.get("status")
            if panel.get("score") is not None:
                summary["panel_score"] = panel.get("score")
        summary["awaiting_outline"] = bool(result.get("awaiting_outline"))
        outline = result.get("recommended_outline")
        if isinstance(outline, dict) and outline.get("name"):
            summary["recommended_template"] = outline.get("name")
            if outline.get("submission_type"):
                summary["outline_submission_type"] = outline.get("submission_type")
    return {k: v for k, v in summary.items() if v is not None}


def _pipeline_args(kind: str) -> dict:
    """How each trigger kind enters main.submit_single_url. Nothing else."""
    if kind == triggers.SUBMIT_URL:
        # A pasted URL is exactly `main.py --submit-url`.
        return {"force": True}
    if kind == triggers.RETRY_DEAD_LETTER:
        # Resume a dead_letter row from its checkpoint with a fresh
        # MAX_DRAFT_FAILURES budget (supabase_migration_dashboard_controls.sql).
        return {"force": False, "retry_dead_letter": True}
    # draft_existing / rerun_from_*: honour the Phase 7 checkpoint.
    return {"force": False}


def run_trigger(job: dict) -> dict:
    """Execute one claimed trigger. Returns the finish() kwargs.

    Kept separate from the loop so tests can drive it directly without a
    queue, a signal handler, or a sleep.
    """
    url = job["source_url"]
    kind = job["trigger_kind"]
    if kind == triggers.LIBRARY_INGEST:
        from dashboard.library import run_library_ingest

        return run_library_ingest(job)

    import main  # imported here so the module can be inspected without config

    # "Re-run from [stage]" is a ledger rewind followed by the ordinary resume.
    if kind in (triggers.RERUN_FROM_EXTRACTED, triggers.RERUN_FROM_SCORED):
        to_stage = "extracted" if kind == triggers.RERUN_FROM_EXTRACTED else "scored"
        ok, reason = rewind_opportunity_stage(url, to_stage)
        if not ok:
            return {
                "status": "failed",
                "error_kind": ErrorType.VALIDATION_ERROR,
                "error_message": f"could not rewind to {to_stage}: {reason}",
                "execution_id": "",
                "result": _result_summary(None, _ledger_snapshot(url)),
            }

    try:
        result = main.submit_single_url(url, **_pipeline_args(kind))
    except RunHaltRequested as exc:
        snapshot = _ledger_snapshot(url)
        return {
            "status": "cancelled",
            "error_kind": ErrorType.CANCELLED,
            "error_message": str(exc),
            "execution_id": "",
            "result": _result_summary(None, snapshot),
            "spend": latest_run_spend_snapshot(),
        }
    except SpendCapError as exc:
        snapshot = _ledger_snapshot(url)
        return {
            "status": "failed",
            "error_kind": ErrorType.SPEND_CAP_ERROR,
            "error_message": str(exc) or "per-run LLM spend cap reached",
            "execution_id": "",
            "result": _result_summary(None, snapshot),
            "spend": latest_run_spend_snapshot(),
        }
    except Exception as exc:
        snapshot = _ledger_snapshot(url)
        return {
            "status": "failed",
            "error_kind": classify_exception(exc),
            "error_message": f"{type(exc).__name__}: {exc}",
            "execution_id": "",
            "result": _result_summary(None, snapshot),
            "spend": latest_run_spend_snapshot(),
        }

    spend = latest_run_spend_snapshot()
    execution_id = str(result.get("execution_id") or "") if isinstance(result, dict) else ""
    snapshot = _ledger_snapshot(url)

    if result is None:
        status, kind_, message = _failure_from_ledger(snapshot)
        return {
            "status": status,
            "error_kind": kind_,
            "error_message": message,
            "execution_id": execution_id,
            "result": _result_summary(None, snapshot),
            "spend": spend,
        }

    return {
        "status": "succeeded",
        "error_kind": None,
        "error_message": None,
        "execution_id": execution_id,
        "result": _result_summary(result, snapshot),
        "spend": spend,
    }


def _heartbeat_loop(trigger_id: str, token: str, done: threading.Event, requested_by: str) -> None:
    """Every HEARTBEAT_SECONDS: extend the lease, publish live spend, honour cancel.

    Runs in its own thread. ``latest_run_spend_snapshot()`` is the process-
    level view of the very bucket the cap enforces against, so the figures the
    UI shows are the figures the cap will act on — not a parallel estimate.
    """
    halted = False
    while not done.wait(settings.HEARTBEAT_SECONDS):
        spend = latest_run_spend_snapshot()
        _alive, cancel_requested = triggers.heartbeat(
            trigger_id, token, settings.WORKER_LEASE_SECONDS, spend=spend or None
        )
        if cancel_requested and not halted:
            # Cooperative: the call already in flight completes and is paid
            # for; the next complete() raises RunHaltRequested.
            if request_run_halt(f"cancelled via dashboard by {requested_by}"):
                halted = True
                logger.info(
                    f"trigger {trigger_id}: halt requested; stopping before next model call"
                )
            else:
                logger.info(f"trigger {trigger_id}: cancel seen but no run is active yet")


def _with_heartbeat(job: dict, token: str, fn):
    done = threading.Event()
    t = threading.Thread(
        target=_heartbeat_loop,
        args=(str(job["id"]), token, done, str(job.get("requested_by") or "")),
        name="trigger-heartbeat",
        daemon=True,
    )
    t.start()
    try:
        return fn()
    finally:
        done.set()
        t.join(timeout=5)


def grade_one_pending_final() -> bool:
    """Grade one uploaded final. The web process only queues the text.

    Returns True when a request was claimed, including one that failed closed
    and stored nothing. Returns False when the queue is empty.
    """
    from database.supabase_client import (
        claim_final_grade_request,
        finish_final_grade_request,
        save_final_grade,
    )
    from intelligence.final_grade import GradeReplyError, NoStoredCriteria, grade_final, grade_record
    from utils.observability import reset_run_spend_cap, start_run_spend_cap

    job = claim_final_grade_request()
    if not job:
        return False
    url = job["source_url"]
    request_id = job["request_id"]

    def _fail(message: str) -> bool:
        finish_final_grade_request(url, request_id, message)
        return True

    blocked, why = triggers.aggregate_cap_reached()
    if blocked:
        return _fail(why)

    start_run_spend_cap()
    try:
        grade = grade_final(job["text"], job["criteria"], job.get("criteria_source") or "tor")
    except NoStoredCriteria:
        return _fail("No evaluation criteria are stored, so this file was not graded.")
    except SpendCapError as exc:
        return _fail(str(exc) or "per-run LLM spend cap reached")
    except GradeReplyError as exc:
        logger.warning(f"final grade failed: {exc}")
        return _fail(f"The file could not be graded: {exc}. Nothing was stored. Grade it again.")
    except Exception as exc:
        kind = classify_exception(exc)
        logger.warning(f"final grade failed ({kind}): {type(exc).__name__}: {exc}")
        return _fail(
            f"The file could not be graded ({kind}: {type(exc).__name__}). "
            "Nothing was stored. Grade it again."
        )
    finally:
        reset_run_spend_cap()

    record = grade_record(job["text"], job["filename"], job["uploaded_by"], grade)
    record["request_id"] = request_id
    ok, reason = save_final_grade(url, record, uploaded_by=job["uploaded_by"])
    if not ok:
        return _fail(reason or "could not save the grade")
    return True


def run_once(worker_token: str, scope: str = triggers.PRODUCTION) -> bool:
    """Claim and run at most one trigger in ``scope``, or one queued final grade."""
    job = triggers.claim(worker_token, settings.WORKER_LEASE_SECONDS, scope)
    if not job:
        if scope != triggers.PRODUCTION:
            return False  # uploaded finals are production data
        try:
            return grade_one_pending_final()
        except Exception as exc:
            logger.exception(f"final grade iteration failed: {exc}")
            return False

    trigger_id = str(job["id"])
    logger.info(
        f"claimed trigger {trigger_id} scope={scope} kind={job['trigger_kind']} "
        f"by={job['requested_by']} url={job['source_url'][:80]}"
    )

    # The database already refuses this; a second check costs nothing and
    # keeps a probe URL from ever reaching main.submit_single_url.
    if scope == triggers.PRODUCTION and triggers.is_test_url(job["source_url"]):
        triggers.finish(
            trigger_id, worker_token,
            status="failed",
            error_kind=ErrorType.VALIDATION_ERROR,
            error_message="refused: a reserved test host is never run by the production worker",
            result={"gate": "test_url"},
        )
        logger.error(f"trigger {trigger_id} refused: test URL in the production scope")
        return True

    # ── Aggregate cap: enforced here, before any provider call ──
    # A user who queues forty jobs gets forty rows; every one of them passes
    # through this gate, so the cap holds no matter how many were queued.
    blocked, reason = triggers.aggregate_cap_reached()
    if blocked:
        if job.get("trigger_kind") == triggers.LIBRARY_INGEST:
            try:
                from dashboard.library import document_id_from_source, _set_status
                from database.supabase_client import get_supabase

                document_id = document_id_from_source(str(job.get("source_url") or ""))
                if document_id:
                    _set_status(
                        get_supabase(), document_id, "failed",
                        "Embedding quota reached; retry later",
                    )
            except Exception:
                logger.warning("library document was not marked failed after the spend cap")
        triggers.finish(
            trigger_id, worker_token,
            status="failed",
            error_kind=ErrorType.SPEND_CAP_ERROR,
            error_message=f"not started: {reason}",
            result={"gate": "aggregate_cap"},
        )
        logger.warning(f"trigger {trigger_id} refused by aggregate cap: {reason}")
        return True

    try:
        outcome = _with_heartbeat(job, worker_token, lambda: run_trigger(job))
    except BaseException as exc:
        # Never leave a trigger stuck in `running` because of an unexpected
        # crash; the lease would eventually expire, but the UI should say why.
        triggers.finish(
            trigger_id,
            worker_token,
            status="failed",
            error_kind=classify_exception(exc) if isinstance(exc, Exception) else "FATAL",
            error_message=f"worker aborted: {type(exc).__name__}: {exc}",
            spend=latest_run_spend_snapshot() or None,
        )
        raise

    triggers.finish(trigger_id, worker_token, **outcome)
    logger.info(f"trigger {trigger_id} finished: {outcome['status']}")
    return True


def probe_embeddings() -> bool:
    """One tiny embedding at boot so the platform log shows whether THIS
    service's OPENAI_API_KEY works, before a tender depends on it. Non-fatal:
    CV search has a flagged lexical fallback (intelligence/cv_matcher.py)."""
    from database.supabase_client import EmbeddingError, get_embedding

    try:
        get_embedding("monitoring and evaluation consultant, Somalia")
    except EmbeddingError as exc:
        logger.error(f"OPENAI_API_KEY check failed at boot: {exc}")
        return False
    except Exception as exc:
        logger.error(f"OPENAI_API_KEY check could not run at boot: {type(exc).__name__}: {exc}")
        return False
    logger.info("OPENAI_API_KEY check: embeddings OK (HTTP 200)")
    return True


def main_loop() -> int:
    configure_logging()
    require_env()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    logger.info(
        "IDENTITY: cortech-bd-worker — dashboard background worker. Consumes "
        "dashboard_triggers and owns the single durable two-hour discovery "
        "schedule only when this exact Render production service is active. "
        "Scheduled runs discover and store opportunities only; they do not draft."
    )
    worker_token = f"{os.getenv('RENDER_INSTANCE_ID') or 'local'}-{uuid.uuid4()}"
    identity = worker_identity()
    scope, why = resolve_worker_scope()
    logger.info(
        f"dashboard worker up (token {worker_token[:24]}…); aggregate cap "
        f"{settings.AGGREGATE_CAP_USD:.2f} USD / {settings.AGGREGATE_WINDOW_HOURS}h"
    )
    logger.info(
        f"QUEUE SCOPE: {scope or 'NONE (idle)'} — {why} "
        f"[service={identity['service_name'] or '-'} id={identity['service_id'] or '-'}]"
    )
    if production_discovery_enabled(scope=scope):
        logger.info(
            "SCHEDULE: this worker is the only production recurring runner; "
            "interval=2h; lease=900s; source leases/backoff are enabled"
        )

    if scope is None:
        # Stay up and consume nothing. Exiting would make the platform restart
        # the process in a loop (and may keep an older, consuming build live).
        logger.critical(
            "This worker consumes NO triggers. If this service should not exist, "
            "delete it on Render; production jobs run only on "
            f"{PRODUCTION_WORKER_SERVICE}."
        )
        while not _stop.is_set():
            triggers.register_worker(worker_token, None, identity, note=why)
            _stop.wait(REGISTRY_INTERVAL_SECONDS)
        return 0

    probe_embeddings()

    if not triggers.queue_available():
        logger.critical(
            "dashboard_triggers is not present or predates the controls migration. "
            "Apply supabase_migration_dashboard_triggers.sql and "
            "supabase_migration_dashboard_controls.sql. Exiting so the platform "
            "surfaces this rather than idling silently."
        )
        return 1

    idle = settings.WORKER_POLL_SECONDS
    last_registered = 0.0
    last_discovery_poll = 0.0
    while not _stop.is_set():
        now = time.monotonic()
        if now - last_registered >= REGISTRY_INTERVAL_SECONDS:
            triggers.register_worker(worker_token, scope, identity, note=why)
            last_registered = now
        if (
            production_discovery_enabled(scope=scope)
            and now - last_discovery_poll >= DISCOVERY_POLL_SECONDS
        ):
            run_scheduled_discovery_if_due(scope)
            last_discovery_poll = time.monotonic()
        try:
            did_work = run_once(worker_token, scope)
        except triggers.QueueUnavailable as exc:
            logger.critical(str(exc))
            return 1
        except Exception as exc:
            logger.exception(f"worker iteration failed: {exc}")
            did_work = False
        if not did_work:
            _stop.wait(idle)
    logger.info("dashboard worker stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main_loop())
