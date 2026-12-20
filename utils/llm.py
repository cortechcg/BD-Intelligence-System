# utils/llm.py
"""Chat wrapper. Call sites must not import the provider SDK."""

from __future__ import annotations

import json
import re
from typing import Any

from config import get_anthropic_client


def system_text(system: Any) -> str | None:
    """Flatten a string or Anthropic-style text-block list into one string.

    complete() passes system through to the API unchanged. This helper is
    for tests and for any caller that needs a concatenated view.
    """
    if system is None:
        return None
    if isinstance(system, str):
        return system or None
    if isinstance(system, list):
        parts: list[str] = []
        for block in system:
            if isinstance(block, str):
                if block:
                    parts.append(block)
            elif isinstance(block, dict):
                text = block.get("text") or ""
                if text:
                    parts.append(text)
            else:
                text = getattr(block, "text", "") or ""
                if text:
                    parts.append(text)
        joined = "\n\n".join(parts)
        return joined or None
    return str(system) or None


def complete(
    model: str,
    messages: list[dict],
    system: Any = None,
    max_tokens: int = 8192,
    timeout: float | None = None,
    max_retries: int | None = None,
    stage: str = "",
):
    """One Claude chat call with provider-bound usage recording.

    Recording here is the lowest reliable common boundary: every chat
    request, including retries/continuations, is counted exactly once from the
    provider response rather than from guessed section-level token totals.
    """
    # Local import avoids a module-import cycle: observability reads helpers
    # from this module when it processes the provider response.
    from utils.observability import assert_under_spend_cap, record_usage

    assert_under_spend_cap()
    if routes_to_bd_cortech(stage):
        try:
            response = _complete_bd_cortech(messages, system, max_tokens)
            record_usage(response, _bd_cortech_config()["model"], stage=stage)
            return response
        except Exception as exc:  # endpoint down, timeout, bad output
            if _bd_cortech_config()["fallback"] != "hosted":
                raise
            from loguru import logger

            logger.warning(
                f"BD.Cortech unavailable for stage {stage!r} ({type(exc).__name__}); "
                "falling back to the hosted model"
            )
    client = get_anthropic_client(timeout=timeout, max_retries=max_retries)
    kwargs = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": messages,
    }
    if system is not None:
        kwargs["system"] = system
    response = client.messages.create(**kwargs)
    record_usage(response, model, stage=stage)
    return response


def get_text(response) -> str:
    """Extract assistant text from an Anthropic (or leftover OpenAI) response."""
    content = getattr(response, "content", None)
    if content:
        parts: list[str] = []
        for block in content:
            if getattr(block, "type", None) == "text":
                parts.append(getattr(block, "text", None) or "")
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text") or "")
        if parts:
            return "".join(parts)

    choices = getattr(response, "choices", None) or []
    if not choices:
        return ""
    message = choices[0].message
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get("text"):
                parts.append(part["text"])
            else:
                text = getattr(part, "text", None)
                if text:
                    parts.append(text)
        return "".join(parts)
    return content or ""


def finish_reason(response) -> str:
    """Anthropic stop_reason, or OpenAI finish_reason if present.

    Proposal continuation treats both ``max_tokens`` and ``length`` as a cap hit.
    """
    stop = getattr(response, "stop_reason", None)
    if stop:
        return stop
    choices = getattr(response, "choices", None) or []
    if choices:
        return getattr(choices[0], "finish_reason", None) or ""
    return ""


def output_tokens(response) -> int:
    _, out = usage_totals(response)
    return out


def cached_tokens(response) -> int:
    usage = getattr(response, "usage", None)
    if usage is None:
        return 0
    cached = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
    if cached:
        return cached
    details = getattr(usage, "prompt_tokens_details", None)
    if details is None:
        return 0
    return int(getattr(details, "cached_tokens", 0) or 0)


def usage_totals(response) -> tuple[int, int]:
    """(input_tokens, output_tokens) from Anthropic or OpenAI usage objects."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return 0, 0
    inp = int(
        getattr(usage, "input_tokens", None)
        or getattr(usage, "prompt_tokens", None)
        or 0
    )
    out = int(
        getattr(usage, "output_tokens", None)
        or getattr(usage, "completion_tokens", None)
        or 0
    )
    return inp, out


def loads_json_object(text: str) -> dict:
    """Parse a JSON object from model output (fences, leading prose, or raw)."""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("empty JSON")
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw).strip()
    try:
        data = json.loads(raw)
    except ValueError:
        start = raw.find("{")
        end = raw.rfind("}")
        if start < 0 or end <= start:
            raise
        data = json.loads(raw[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


# ── BD.Cortech local provider ───────────────────────────────────────────────
# OpenAI-compatible endpoint (Ollama /v1 or llama-server). Call sites do not
# change: they keep calling complete(model=..., stage=...). Routing is by stage
# prefix so grading and ToR reading can never silently move to the small model.

_HEALTH_CACHE: dict[str, tuple[float, bool]] = {}
_HEALTH_TTL_SECONDS = 60.0


def _bd_cortech_config() -> dict:
    import config

    return {
        "provider": getattr(config, "LLM_PROVIDER", "hosted"),
        "base_url": getattr(config, "BD_CORTECH_BASE_URL", "http://127.0.0.1:11434/v1"),
        "model": getattr(config, "BD_CORTECH_MODEL", "bd.cortech"),
        "stages": tuple(getattr(config, "BD_CORTECH_STAGES", ()) or ()),
        "timeout": float(getattr(config, "BD_CORTECH_TIMEOUT_SECONDS", 1800)),
        "fallback": getattr(config, "BD_CORTECH_FALLBACK", "hosted"),
    }


def _stage_matches(stage: str, prefixes: tuple[str, ...]) -> bool:
    stage = (stage or "").strip()
    return bool(stage) and any(stage == p or stage.startswith(p + ":") for p in prefixes)


def bd_cortech_healthy(base_url: str | None = None, timeout: float = 3.0) -> bool:
    """True when the local endpoint lists models. Cached for a minute."""
    import time

    import httpx

    url = (base_url or _bd_cortech_config()["base_url"]).rstrip("/")
    now = time.monotonic()
    cached = _HEALTH_CACHE.get(url)
    if cached and now - cached[0] < _HEALTH_TTL_SECONDS:
        return cached[1]
    try:
        ok = httpx.get(f"{url}/models", timeout=timeout).status_code == 200
    except Exception:
        ok = False
    _HEALTH_CACHE[url] = (now, ok)
    return ok


def routes_to_bd_cortech(stage: str) -> bool:
    cfg = _bd_cortech_config()
    if cfg["provider"] not in ("bd_cortech", "auto"):
        return False
    if not _stage_matches(stage, cfg["stages"]):
        return False
    if cfg["provider"] == "auto":
        return bd_cortech_healthy(cfg["base_url"])
    return True


def _flatten_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return system_text(content) or ""
    return str(content or "")


def to_openai_messages(messages: list[dict], system: Any = None) -> list[dict]:
    """Anthropic-style messages + system blocks -> OpenAI chat messages."""
    out: list[dict] = []
    flat_system = system_text(system)
    if flat_system:
        out.append({"role": "system", "content": flat_system})
    for message in messages or []:
        role = message.get("role") or "user"
        if role not in ("user", "assistant", "system"):
            role = "user"
        out.append({"role": role, "content": _flatten_content(message.get("content"))})
    return out


def _complete_bd_cortech(messages: list[dict], system: Any, max_tokens: int):
    from openai import OpenAI

    cfg = _bd_cortech_config()
    client = OpenAI(
        base_url=cfg["base_url"],
        api_key="local",  # required by the SDK, ignored by Ollama / llama-server
        timeout=cfg["timeout"],
        max_retries=1,
    )
    response = client.chat.completions.create(
        model=cfg["model"],
        messages=to_openai_messages(messages, system),
        max_tokens=max_tokens,
        temperature=0.6,
        top_p=0.9,
    )
    if not get_text(response).strip():
        raise ValueError("BD.Cortech returned empty text")
    return response
