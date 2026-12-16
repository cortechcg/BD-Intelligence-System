"""Style material (house-voice exemplars and style guides) lives in the database.

proposal_writer reads the active style_artifacts row for each kind. Nothing
derived from real proposals is committed to the repo.
"""
from __future__ import annotations

from loguru import logger

_CACHE: dict[str, str] = {}


def load_style_artifact(kind: str) -> str:
    """Active artifact text, or '' when the database is unreachable or empty."""
    if kind in _CACHE:
        return _CACHE[kind]
    text = ""
    try:
        from database import bd_db

        if bd_db.configured():
            with bd_db.connect() as conn:
                text = bd_db.active_style_artifact(conn, kind)
        else:
            from database.supabase_client import get_supabase

            rows = (get_supabase().table("style_artifacts").select("content")
                    .eq("kind", kind).eq("active", True).limit(1).execute().data or [])
            text = (rows[0].get("content") if rows else "") or ""
    except Exception as exc:  # noqa: BLE001 - drafting must continue without style material
        logger.warning(f"Could not load style artifact {kind!r}: {exc}")
        text = ""
    _CACHE[kind] = text
    return text


def clear_cache() -> None:
    _CACHE.clear()
