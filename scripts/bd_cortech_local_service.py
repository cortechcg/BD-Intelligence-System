"""BD.Cortech local service: the laptop model's only door to the library.

Runs on the laptop next to Ollama, bound to 127.0.0.1. It connects to the
canonical database with a scoped login (role bd_model: read non-restricted
rows, call bd_submit_draft, nothing else), so the model can:

  GET  /health               database + Ollama reachability, deployed model version
  POST /retrieve             pgvector search over document_chunks (RAG)
  POST /draft                retrieve exemplars, then write a section with bd.cortech
  POST /drafts               save a draft back to cortech_documents (lifecycle 'draft')

Drafts never train: they become training data only after a person uploads the
final file and calls bd_mark_submitted (dashboard), which flips lifecycle to
'submitted' and lets the database mark the row training_eligible.

    BD_MODEL_DATABASE_URL=postgresql://bd_model_laptop:...@host:5432/postgres?sslmode=require \
    OPENAI_API_KEY=... uvicorn scripts.bd_cortech_local_service:app --host 127.0.0.1 --port 8765

When the laptop sleeps the service stops; nothing canonical lives here, so
nothing is lost. The app falls back to the hosted model (utils/llm.py).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import FastAPI, HTTPException  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from intelligence.training_pairs import SECTION_TITLES, SYSTEM_PROMPT, redact  # noqa: E402

MODEL_URL_ENV = "BD_MODEL_DATABASE_URL"
OLLAMA_URL = os.getenv("BD_CORTECH_BASE_URL", "http://127.0.0.1:11434/v1")
MODEL = os.getenv("BD_CORTECH_MODEL", "bd.cortech")
EMBED_MODEL = "text-embedding-3-small"

app = FastAPI(title="BD.Cortech local service", version="1")


class RetrieveIn(BaseModel):
    query: str = Field(min_length=3, max_length=4000)
    doc_types: list[str] | None = None
    sections: list[str] | None = None
    outcomes: list[str] | None = ["won", "pending", "unknown"]
    k: int = Field(default=6, ge=1, le=20)


class DraftIn(BaseModel):
    section: str
    assignment: str = Field(min_length=3, max_length=500)
    client: str | None = None
    country: str | None = None
    tor_excerpt: str = Field(default="", max_length=8000)
    words: int = Field(default=600, ge=100, le=3000)


class SaveDraftIn(BaseModel):
    doc_type: str = Field(pattern="^(technical_proposal|eoi)$")
    title: str = Field(min_length=3, max_length=300)
    text: str = Field(min_length=50)
    project_code: str | None = None
    client: str | None = None
    country: str | None = None
    tender_reference: str | None = None
    model_version: str | None = None


def _connect():
    from database import bd_db
    return bd_db.connect(env=MODEL_URL_ENV)


def _embed(text: str) -> list[float]:
    from openai import OpenAI
    return OpenAI().embeddings.create(model=EMBED_MODEL, input=text[:8000]).data[0].embedding


def _chat(system: str, user: str, max_tokens: int) -> str:
    from openai import OpenAI
    client = OpenAI(base_url=OLLAMA_URL, api_key="local")
    out = client.chat.completions.create(model=MODEL, temperature=0.6, top_p=0.9, max_tokens=max_tokens,
                                         messages=[{"role": "system", "content": system},
                                                   {"role": "user", "content": user}])
    return (out.choices[0].message.content or "").strip()


def build_draft_prompt(body: DraftIn, exemplars: list[dict]) -> str:
    title = SECTION_TITLES.get(body.section, body.section.replace("_", " ").title())
    lines = [f"Write the \"{title}\" section of Cortech Consulting Group's technical proposal (about {body.words} words).",
             "", f"Assignment: {body.assignment}"]
    if body.client:
        lines.append(f"Client: {body.client}")
    if body.country:
        lines.append(f"Country: {body.country}")
    if body.tor_excerpt:
        tor, _ = redact(body.tor_excerpt)
        lines += ["", "Terms of Reference (excerpt):", tor]
    if exemplars:
        lines += ["", "Style references from Cortech's past submissions (copy the voice, not the facts):"]
        for ex in exemplars:
            lines.append(f"--- {ex.get('title')} ({ex.get('outcome')}) ---")
            lines.append((ex.get("content") or "")[:1500])
    return "\n".join(lines)


@app.get("/health")
def health() -> dict:
    out = {"database": False, "ollama": False, "model": MODEL, "deployed_version": None}
    try:
        with _connect() as conn:
            row = conn.execute("SELECT version FROM model_versions WHERE model_name = 'bd.cortech' AND status = 'deployed'").fetchone()
            out["database"] = True
            out["deployed_version"] = (row or {}).get("version")
    except Exception as exc:  # noqa: BLE001
        out["database_error"] = str(exc)[:200]
    try:
        from utils.llm import bd_cortech_healthy
        out["ollama"] = bool(bd_cortech_healthy())
    except Exception:  # noqa: BLE001
        pass
    return out


@app.post("/retrieve")
def retrieve(body: RetrieveIn) -> dict:
    from database import bd_db
    with _connect() as conn:
        rows = bd_db.match_chunks(conn, _embed(body.query), count=body.k, doc_types=body.doc_types,
                                  sections=body.sections, outcomes=body.outcomes)
    return {"results": [{k: (str(v) if k.endswith("_id") else v) for k, v in r.items()} for r in rows]}


@app.post("/draft")
def draft(body: DraftIn) -> dict:
    hits = retrieve(RetrieveIn(query=f"{body.section} {body.assignment} {body.tor_excerpt[:500]}",
                               doc_types=["technical_proposal", "eoi"], sections=[body.section], k=4))["results"]
    text = _chat(SYSTEM_PROMPT, build_draft_prompt(body, hits), max_tokens=min(4000, body.words * 3))
    if not text:
        raise HTTPException(502, "the local model returned no text")
    text, removed = redact(text)
    return {"text": text, "sources": [h.get("document_id") for h in hits], "redactions": removed}


@app.post("/drafts")
def save_draft(body: SaveDraftIn) -> dict:
    from database import bd_db
    payload = {
        "doc_type": body.doc_type, "title": body.title, "original_filename": f"{body.title[:80]}.md",
        "file_extension": "md", "extracted_text": body.text, "project_code": body.project_code,
        "client": body.client, "country": body.country, "tender_reference": body.tender_reference,
        "origin": "bd_cortech_draft", "created_by": "bd_cortech_local_service",
        "metadata": {"model": MODEL, "model_version": body.model_version},
    }
    with _connect() as conn:
        doc_id = bd_db.submit_draft(conn, payload)
    return {"document_id": doc_id, "lifecycle": "draft", "trainable": False}
