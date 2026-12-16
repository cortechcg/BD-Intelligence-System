"""Read the past-proposal corpus from the canonical library (not from disk).

The repo holds code only. Scripts that need the original files (style-guide
and voice-exemplar extraction) fetch them from the object store into a
temporary directory that is deleted when the block ends.

    with materialize_corpus(limit=18) as files:
        ...  # list[Path], names keep the original filename (dates are parsed from it)
"""
from __future__ import annotations

import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from database.object_store import safe_filename, sha256_hex


@dataclass
class CorpusFile:
    path: Path
    document_id: str
    doc_type: str
    title: str


@contextmanager
def materialize_corpus(doc_types=("technical_proposal", "eoi"), limit: int | None = None,
                       conn=None, store=None) -> Iterator[list[CorpusFile]]:
    from database import bd_db
    from database.object_store import from_env

    store = store or from_env()
    owns_conn = conn is None
    ctx = bd_db.connect() if owns_conn else None
    conn = ctx.__enter__() if ctx else conn
    try:
        rows = bd_db.corpus_documents(conn, doc_types=doc_types, limit=limit)
        with tempfile.TemporaryDirectory(prefix="bd-corpus-") as tmp:
            files: list[CorpusFile] = []
            used: set[str] = set()
            for row in rows:
                if not row.get("object_key"):
                    continue
                data = store.get(row["object_key"])
                if sha256_hex(data) != row["content_hash"]:
                    raise IOError(f"hash mismatch for document {row['id']}")
                name = safe_filename(row["original_filename"])
                if name in used:
                    name = f"{row['content_hash'][:8]}_{name}"
                used.add(name)
                path = Path(tmp) / name
                path.write_bytes(data)
                files.append(CorpusFile(path, str(row["id"]), row["doc_type"], row.get("title") or name))
            yield files
    finally:
        if ctx:
            ctx.__exit__(None, None, None)


def canonical_proposal_texts(doc_types=("technical_proposal",), conn=None) -> list[dict]:
    """Submitted proposals with their extracted text, straight from the table."""
    from database import bd_db

    if conn is not None:
        return [r for r in bd_db.corpus_documents(conn, doc_types=doc_types) if r.get("extracted_text")]
    with bd_db.connect() as owned:
        return [r for r in bd_db.corpus_documents(owned, doc_types=doc_types) if r.get("extracted_text")]
