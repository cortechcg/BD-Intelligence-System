"""Object store for raw document bytes, behind one small interface.

Backends (OBJECT_STORE_BACKEND):
  supabase  the private Supabase Storage bucket (current; SUPABASE_URL + service key)
  s3 / r2   any S3-compatible bucket, e.g. Cloudflare R2 (OBJECT_STORE_ENDPOINT,
            OBJECT_STORE_ACCESS_KEY_ID, OBJECT_STORE_SECRET_ACCESS_KEY; needs boto3)
  fs        a directory on the database host (OBJECT_STORE_ROOT); also used in tests

Objects are content-addressed: key = '<hash[:2]>/<hash>/<safe filename>'. The
database row (document_objects) is written only after the bytes are stored and
read back with a matching sha256, so a row never points at missing bytes.
"""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Protocol

DEFAULT_BUCKET = "Cortech-documents"


class ObjectStore(Protocol):
    name: str
    bucket: str

    def put(self, key: str, data: bytes, mime_type: str) -> None: ...
    def get(self, key: str) -> bytes: ...
    def exists(self, key: str) -> bool: ...
    def list_keys(self, prefix: str = "") -> list[str]: ...
    def delete(self, key: str) -> None: ...
    def signed_url(self, key: str, ttl_seconds: int = 300) -> str: ...


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def safe_filename(name: str) -> str:
    base = Path(str(name or "document")).name
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._") or "document"
    return base[:120]


def object_key_for(content_hash: str, filename: str) -> str:
    return f"{content_hash[:2]}/{content_hash}/{safe_filename(filename)}"


class LocalFSStore:
    name = "fs"

    def __init__(self, root: str | Path, bucket: str = DEFAULT_BUCKET):
        self.root = Path(root)
        self.bucket = bucket

    def _path(self, key: str) -> Path:
        path = (self.root / self.bucket / key).resolve()
        if not str(path).startswith(str((self.root / self.bucket).resolve())):
            raise ValueError("key escapes the store root")
        return path

    def put(self, key, data, mime_type):
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".part")
        tmp.write_bytes(data)
        tmp.replace(path)

    def get(self, key):
        return self._path(key).read_bytes()

    def exists(self, key):
        return self._path(key).is_file()

    def delete(self, key):
        self._path(key).unlink(missing_ok=True)

    def signed_url(self, key, ttl_seconds=300):
        """No HTTP server for fs; the local service streams the file after bd_authorize_download."""
        return self._path(key).as_uri()

    def list_keys(self, prefix=""):
        base = (self.root / self.bucket)
        if not base.exists():
            return []
        return sorted(str(p.relative_to(base)) for p in base.rglob("*") if p.is_file()
                      and not p.name.endswith(".part") and str(p.relative_to(base)).startswith(prefix))


class S3Store:
    """S3-compatible (Cloudflare R2, Backblaze B2, MinIO, AWS)."""
    name = "s3"

    def __init__(self, bucket: str, endpoint: str | None, access_key: str, secret_key: str, name: str = "s3"):
        import boto3  # optional dependency, only where this backend is used

        self.name = name
        self.bucket = bucket
        self.client = boto3.client("s3", endpoint_url=endpoint, aws_access_key_id=access_key,
                                   aws_secret_access_key=secret_key, region_name="auto")

    def put(self, key, data, mime_type):
        self.client.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=mime_type)

    def get(self, key):
        return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    def delete(self, key):
        self.client.delete_object(Bucket=self.bucket, Key=key)

    def signed_url(self, key, ttl_seconds=300):
        return self.client.generate_presigned_url("get_object", Params={"Bucket": self.bucket, "Key": key},
                                                  ExpiresIn=max(30, min(int(ttl_seconds), 300)))

    def exists(self, key):
        try:
            self.client.head_object(Bucket=self.bucket, Key=key)
            return True
        except Exception:  # noqa: BLE001
            return False

    def list_keys(self, prefix=""):
        keys, token = [], None
        while True:
            kwargs = {"Bucket": self.bucket, "Prefix": prefix}
            if token:
                kwargs["ContinuationToken"] = token
            page = self.client.list_objects_v2(**kwargs)
            keys.extend(o["Key"] for o in page.get("Contents", []))
            if not page.get("IsTruncated"):
                return keys
            token = page.get("NextContinuationToken")


class SupabaseStorageStore:
    name = "supabase"

    def __init__(self, bucket: str = DEFAULT_BUCKET, client=None):
        if client is None:
            from database.supabase_client import get_supabase
            client = get_supabase()
        self.bucket = bucket
        self._bucket = client.storage.from_(bucket)

    def put(self, key, data, mime_type):
        self._bucket.upload(key, data, {"content-type": mime_type, "upsert": "false"})

    def get(self, key):
        return self._bucket.download(key)

    def delete(self, key):
        self._bucket.remove([key])

    def signed_url(self, key, ttl_seconds=300):
        res = self._bucket.create_signed_url(key, max(30, min(int(ttl_seconds), 300)))
        return res.get("signedURL") or res.get("signedUrl") or res["signed_url"]

    def exists(self, key):
        folder, _, name = key.rpartition("/")
        return any(item.get("name") == name for item in self._bucket.list(folder) or [])

    def list_keys(self, prefix=""):
        out, stack = [], [prefix.rstrip("/")]
        while stack:
            folder = stack.pop()
            for item in self._bucket.list(folder) or []:
                path = f"{folder}/{item['name']}" if folder else item["name"]
                if item.get("id") is None:   # folders have no id
                    stack.append(path)
                else:
                    out.append(path)
        return sorted(out)


def from_env() -> ObjectStore:
    backend = (os.getenv("OBJECT_STORE_BACKEND") or "supabase").strip().lower()
    bucket = os.getenv("OBJECT_STORE_BUCKET") or DEFAULT_BUCKET
    if backend == "fs":
        return LocalFSStore(os.getenv("OBJECT_STORE_ROOT") or "/var/lib/bd-cortech/objects", bucket)
    if backend in ("s3", "r2"):
        return S3Store(bucket, os.getenv("OBJECT_STORE_ENDPOINT"), os.environ["OBJECT_STORE_ACCESS_KEY_ID"],
                       os.environ["OBJECT_STORE_SECRET_ACCESS_KEY"], name=backend)
    if backend == "supabase":
        return SupabaseStorageStore(bucket)
    raise ValueError(f"unknown OBJECT_STORE_BACKEND {backend!r}")


def store_bytes(store: ObjectStore, conn, data: bytes, filename: str,
                mime_type: str = "application/octet-stream") -> str:
    """Put bytes (once), read them back, check the hash, then register the row."""
    from database import bd_db

    digest = sha256_hex(data)
    key = object_key_for(digest, filename)
    if not store.exists(key):
        store.put(key, data, mime_type)
    if sha256_hex(store.get(key)) != digest:
        raise IOError(f"read-back hash mismatch for {key}")
    bd_db.register_object(conn, digest, store.name, store.bucket, key, len(data), mime_type)
    return digest
