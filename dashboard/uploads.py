"""Bounded reads for uploaded files.

Starlette spools multipart parts to a temporary file, so parsing a big upload
does not by itself fill RAM. The cost arrives when a handler calls
``await upload.read()`` with no size and gets the whole file as one bytes
object (plus the copy made by ``bytes(...)``). On the 1 GB Oracle origins an
oversized upload could therefore be pulled into memory in full before any size
check ran.

``read_limited`` reads the spooled file in fixed chunks and stops the moment
the running total passes the cap, so an oversized upload is refused after at
most ``max_bytes + CHUNK_BYTES`` have been read, never the full file.
"""
from __future__ import annotations

CHUNK_BYTES = 1024 * 1024  # 1 MiB per read


class UploadTooLarge(Exception):
    """An uploaded file is larger than the allowed size."""

    def __init__(self, filename: str, max_bytes: int):
        self.filename = filename
        self.max_bytes = max_bytes
        super().__init__(f"{filename or 'The file'} is larger than {max_bytes // (1024 * 1024)} MiB")


async def read_limited(upload, max_bytes: int) -> bytes:
    """Read ``upload`` in chunks; raise ``UploadTooLarge`` once it passes ``max_bytes``."""
    buffer = bytearray()
    while True:
        chunk = await upload.read(CHUNK_BYTES)
        if not chunk:
            break
        buffer += chunk
        if len(buffer) > max_bytes:
            raise UploadTooLarge(str(getattr(upload, "filename", "") or ""), max_bytes)
    return bytes(buffer)
