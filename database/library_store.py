"""Engine-agnostic access to the document library tables.

The dashboard library, the Drive data library, CV embedding and proposal
matching used to call supabase-py directly. They now call this module, which
has two backends with the same behaviour:

  supabase  the existing supabase-py client (default, unchanged behaviour)
  pg        plain SQL through psycopg and BD_DATABASE_URL (or BD_LIBRARY_DATABASE_URL),
            which works on Supabase's Postgres today and on self-hosted Postgres later

Choose with BD_LIBRARY_BACKEND=supabase|pg. On the pg backend the `supabase`
argument that callers still pass is ignored, so call sites keep their signature.

Only identifiers from a fixed allow-list are interpolated into SQL; every value
is bound as a parameter.
"""
from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from typing import Any, Iterable

TABLES = frozenset({
    "library_documents", "library_events", "consultants", "cv_embeddings", "proposal_embeddings",
    "data_library_documents", "style_artifacts",
})
FUNCTIONS = frozenset({"match_proposals", "match_consultants", "data_library_search", "data_library_filter_options"})
_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")


def backend() -> str:
    return (os.getenv("BD_LIBRARY_BACKEND") or "supabase").strip().lower()


def use_pg() -> bool:
    return backend() == "pg"


def _url() -> str:
    url = os.getenv("BD_LIBRARY_DATABASE_URL") or os.getenv("BD_DATABASE_URL") or ""
    if not url:
        raise RuntimeError("BD_LIBRARY_BACKEND=pg needs BD_LIBRARY_DATABASE_URL or BD_DATABASE_URL")
    return url


@contextmanager
def _conn():
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(_url(), row_factory=dict_row) as conn:
        yield conn


def _table(name: str) -> str:
    if name not in TABLES or not _IDENT.match(name):
        raise ValueError(f"table {name!r} is not part of the library store")
    return f'public."{name}"'


def _col(name: str) -> str:
    if not _IDENT.match(name):
        raise ValueError(f"bad column {name!r}")
    return f'"{name}"'


def _cols(select: str) -> str:
    if select.strip() == "*":
        return "*"
    return ", ".join(_col(c.strip()) for c in select.split(","))


class _PgArray(list):
    """A Python list bound to a Postgres array column (text[]), not to jsonb."""


def _jsonable(value: Any) -> Any:
    if isinstance(value, _PgArray):
        return list(value)
    if isinstance(value, dict):
        return json.dumps(value)
    if isinstance(value, list):
        # Plain lists are jsonb arrays in these tables (thematic_expertise, languages, ...),
        # except embeddings, which are sent as vector literals.
        if value and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value):
            return _vector(value)
        return json.dumps(value)
    return value


_COLUMN_TYPES: dict[tuple[str, str], dict[str, str]] = {}


def _column_types(conn, table: str) -> dict[str, str]:
    key = (_url(), table)
    if key not in _COLUMN_TYPES:
        rows = conn.execute("SELECT column_name, data_type FROM information_schema.columns "
                            "WHERE table_schema = 'public' AND table_name = %s", (table,)).fetchall()
        _COLUMN_TYPES[key] = {r["column_name"]: r["data_type"] for r in rows}
    return _COLUMN_TYPES[key]


def _primary_key(conn, table: str) -> list[str]:
    rows = conn.execute(
        "SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey) "
        "WHERE i.indrelid = %s::regclass AND i.indisprimary ORDER BY a.attnum", (f"public.{table}",)).fetchall()
    return [r["attname"] for r in rows] or ["id"]


def _bind(conn, table: str, row: dict) -> list[Any]:
    types = _column_types(conn, table)
    out = []
    for c, v in row.items():
        if isinstance(v, list) and types.get(c) == "ARRAY":
            v = _PgArray(v)
        out.append(_jsonable(v))
    return out


def _plain(row: dict) -> dict:
    """Match supabase-py output: JSON columns as dicts, timestamps as ISO strings, vectors as lists."""
    import datetime as dt
    import decimal
    import uuid

    out = {}
    for k, v in row.items():
        if isinstance(v, (dt.datetime, dt.date)):
            v = v.isoformat()
        elif isinstance(v, uuid.UUID):
            v = str(v)
        elif isinstance(v, decimal.Decimal):
            v = float(v)
        elif k == "embedding" and isinstance(v, list):
            v = _vector(v)  # supabase-py returns the pgvector text form
        out[k] = v
    return out


class _Result:
    def __init__(self, data, count=None):
        self.data = data
        self.count = count


class _PgQuery:
    """The subset of the supabase-py query builder the library code uses."""

    def __init__(self, table: str, op: str, payload=None, select="*", count=None, on_conflict=None):
        self.table, self.op, self.payload = table, op, payload
        self.select, self.count, self.on_conflict = select, count, on_conflict
        self.where: list[str] = []
        self.params: list[Any] = []
        self.order_by: str | None = None
        self.limit_n: int | None = None
        self.range_: tuple[int, int] | None = None

    def select(self, columns: str = "*", count: str | None = None):
        self.select, self.count = columns, count
        return self

    def eq(self, column, value):
        self.where.append(f"{_col(column)} = %s")
        self.params.append(value)
        return self

    def in_(self, column, values: Iterable):
        values = list(values)
        if not values:
            self.where.append("FALSE")
            return self
        self.where.append(f"{_col(column)} = ANY(%s)")
        self.params.append(values)
        return self

    def is_(self, column, value):
        if value not in ("null", None):
            raise ValueError("only IS NULL is supported")
        self.where.append(f"{_col(column)} IS NULL")
        return self

    def contains(self, column, value):
        self.where.append(f"{_col(column)} @> %s")
        self.params.append(list(value) if isinstance(value, (list, tuple)) and not isinstance(value, dict) else json.dumps(value))
        return self

    @property
    def not_(self):
        outer = self

        class _Not:
            def is_(self, column, value):
                if value not in ("null", None):
                    raise ValueError("only IS NOT NULL is supported")
                outer.where.append(f"{_col(column)} IS NOT NULL")
                return outer
        return _Not()

    def order(self, column, desc: bool = False):
        self.order_by = f"{_col(column)} {'DESC' if desc else 'ASC'}"
        return self

    def limit(self, n: int):
        self.limit_n = int(n)
        return self

    def range(self, start: int, end: int):
        self.range_ = (int(start), int(end))
        return self

    def _where(self) -> str:
        return (" WHERE " + " AND ".join(self.where)) if self.where else ""

    def execute(self) -> _Result:
        t = _table(self.table)
        with _conn() as conn:
            if self.op == "select":
                sql = f"SELECT {_cols(self.select)} FROM {t}{self._where()}"
                if self.order_by:
                    sql += f" ORDER BY {self.order_by}"
                if self.range_:
                    sql += f" LIMIT {self.range_[1] - self.range_[0] + 1} OFFSET {self.range_[0]}"
                elif self.limit_n is not None:
                    sql += f" LIMIT {self.limit_n}"
                rows = [_plain(r) for r in conn.execute(sql, self.params).fetchall()]
                count = None
                if self.count == "exact":
                    count = conn.execute(f"SELECT count(*) AS n FROM {t}{self._where()}", self.params).fetchone()["n"]
                return _Result(rows, count)
            if self.op == "insert":
                rows = self.payload if isinstance(self.payload, list) else [self.payload]
                out = []
                for row in rows:
                    cols = list(row)
                    sql = (f"INSERT INTO {t} ({', '.join(_col(c) for c in cols)}) "
                           f"VALUES ({', '.join(['%s'] * len(cols))}) RETURNING *")
                    out.extend(_plain(r) for r in conn.execute(sql, _bind(conn, self.table, row)).fetchall())
                return _Result(out)
            if self.op == "upsert":
                row = self.payload
                cols = list(row)
                conflict_cols = [c.strip() for c in self.on_conflict.split(",")] if self.on_conflict else _primary_key(conn, self.table)
                conflict = ", ".join(_col(c) for c in conflict_cols)
                updates = ", ".join(f"{_col(c)} = EXCLUDED.{_col(c)}" for c in cols if c not in conflict_cols)
                action = f"DO UPDATE SET {updates}" if updates else "DO NOTHING"
                sql = (f"INSERT INTO {t} ({', '.join(_col(c) for c in cols)}) VALUES ({', '.join(['%s'] * len(cols))}) "
                       f"ON CONFLICT ({conflict}) {action} RETURNING *")
                out = [_plain(r) for r in conn.execute(sql, _bind(conn, self.table, row)).fetchall()]
                if not out and not updates:
                    where = " AND ".join(f"{_col(c)} = %s" for c in conflict_cols)
                    out = [_plain(r) for r in conn.execute(f"SELECT * FROM {t} WHERE {where}", [row[c] for c in conflict_cols]).fetchall()]
                return _Result(out)
            if self.op == "update":
                cols = list(self.payload)
                sql = (f"UPDATE {t} SET {', '.join(f'{_col(c)} = %s' for c in cols)}{self._where()} RETURNING *")
                out = [_plain(r) for r in conn.execute(sql, _bind(conn, self.table, self.payload) + self.params).fetchall()]
                return _Result(out)
            if self.op == "delete":
                out = [_plain(r) for r in conn.execute(f"DELETE FROM {t}{self._where()} RETURNING *", self.params).fetchall()]
                return _Result(out)
        raise ValueError(self.op)


class _SupabaseTable:
    def __init__(self, client, name: str):
        self._q = client.table(name)

    def __getattr__(self, item):
        return getattr(self._q, item)


def table(supabase, name: str):
    """Start a query on a library table, on whichever backend is configured."""
    if use_pg():
        _table(name)
        return _PgTable(name)
    return supabase.table(name)


class _PgTable:
    def __init__(self, name: str):
        self.name = name

    def select(self, columns: str = "*", count: str | None = None):
        return _PgQuery(self.name, "select", select=columns, count=count)

    def insert(self, payload):
        return _PgQuery(self.name, "insert", payload)

    def upsert(self, payload, on_conflict: str | None = None):
        return _PgQuery(self.name, "upsert", payload, on_conflict=on_conflict)

    def update(self, payload):
        return _PgQuery(self.name, "update", payload)

    def delete(self):
        return _PgQuery(self.name, "delete")


class _Done:
    """An executed call that still accepts .execute(), so both call styles work."""

    def __init__(self, result):
        self._result = result

    def execute(self):
        return self._result

    @property
    def data(self):
        return self._result.data


def rpc(supabase, name: str, params: dict | None = None):
    """Like supabase.rpc(name, params): call .execute() on what comes back."""
    params = params or {}
    if not use_pg():
        return supabase.rpc(name, params)
    return _Done(_rpc_pg(name, params))


def _rpc_pg(name: str, params: dict) -> _Result:
    if name not in FUNCTIONS:
        raise ValueError(f"function {name!r} is not part of the library store")
    args = ", ".join(f"{_col(k)} => %s" for k in params)
    with _conn() as conn:
        rows = [_plain(r) for r in conn.execute(f"SELECT * FROM public.{name}({args})",
                                                [_jsonable(v) if not isinstance(v, list) else _vector(v) for v in params.values()]).fetchall()]
    return _Result(rows)


def _vector(values: list) -> Any:
    if values and isinstance(values[0], (int, float)):
        return "[" + ",".join(repr(float(v)) for v in values) + "]"
    return values


# ── Storage (legacy library bucket) ────────────────────────────────────────

def _bucket(supabase, bucket: str):
    return supabase.storage.from_(bucket)


def storage_upload(supabase, bucket: str, path: str, data: bytes, options: dict | None = None):
    if use_pg():
        from database.object_store import from_env
        store = from_env()
        if store.name == "supabase":
            raise RuntimeError("BD_LIBRARY_BACKEND=pg with OBJECT_STORE_BACKEND=supabase still needs the Supabase client")
        store.put(path, data, (options or {}).get("content-type", "application/octet-stream"))
        return {"path": path}
    return _bucket(supabase, bucket).upload(path, data, options or {})


def storage_download(supabase, bucket: str, path: str) -> bytes:
    if use_pg():
        from database.object_store import from_env
        return from_env().get(path)
    return _bucket(supabase, bucket).download(path)


def storage_signed_url(supabase, bucket: str, path: str, ttl_seconds: int):
    if use_pg():
        from database.object_store import from_env
        return {"signedURL": from_env().signed_url(path, ttl_seconds)}
    return _bucket(supabase, bucket).create_signed_url(path, ttl_seconds)
