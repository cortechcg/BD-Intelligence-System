"""Import the Cortech Documents by Project Drive tree into the data catalogue.

Run with ``python -m dashboard.import_drive_library`` after applying
``supabase_migration_data_library.sql`` and configuring Drive credentials in
the environment. No document is written to a local file.
"""
from __future__ import annotations

import argparse
import os
import sys

from dashboard.data_library import (
    DEFAULT_FOLDER_ID,
    DriveError,
    GoogleDriveClient,
    SupabaseDataStore,
    create_drive_client,
    import_drive_folder,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Import all documents from a Google Drive project folder")
    parser.add_argument("--folder-id", default=os.getenv("GOOGLE_DRIVE_FOLDER_ID") or DEFAULT_FOLDER_ID)
    args = parser.parse_args(argv)

    drive: GoogleDriveClient | None = None
    try:
        drive = create_drive_client()
        supabase_url = os.getenv("SUPABASE_URL") or ""
        service_key = os.getenv("SUPABASE_SERVICE_KEY") or ""
        if not supabase_url or not service_key:
            raise DriveError("Supabase credentials are not configured")
        from supabase import create_client

        store = SupabaseDataStore(create_client(supabase_url, service_key))
        report = import_drive_folder(drive, store, args.folder_id)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, DriveError) else f"operation failed ({type(exc).__name__})"
        print(f"Import could not complete: {reason}", file=sys.stderr)
        return 2
    finally:
        if drive:
            drive.close()

    print(f"Found: {report['found']}")
    print(f"Imported: {report['imported']}")
    print(f"Failed: {report['failed']}")
    print(f"Restricted metadata-only: {report['restricted']}")
    print(f"Drive files listed: {report['listing_count']}")
    print(f"Manifest rows: {report['manifest_rows']}")
    print(f"Metadata rows written: {report['metadata_rows_written']}")
    print(f"Database IDs verified: {report['database_verified']} of {report['database_expected']}")
    if report["manifest_error"]:
        print(f"Manifest error: {report['manifest_error']}")
    if report["database_error"]:
        print(f"Database verification error: {report['database_error']}")
    for path in report["missing_manifest_files"]:
        print(f"Missing from Drive (manifest entry): {path}")
    for path in report["missing_from_manifest"]:
        print(f"Missing from manifest (Drive file): {path}")
    for path in report["missing_from_database"]:
        print(f"Missing from database (Drive file): {path}")
    for item in report["failed_files"]:
        print(f"Failed file: {item['path']} — {item['reason']}")

    mismatch = (
        report["manifest_error"]
        or report["missing_manifest_files"]
        or report["missing_from_manifest"]
        or report["database_error"]
        or report["missing_from_database"]
        or report["database_verified"] != report["database_expected"]
        or report["manifest_rows"] != report["found"]
        or report["listing_count"] != report["found"] + 1
    )
    return 1 if report["failed"] or mismatch else 0


if __name__ == "__main__":
    raise SystemExit(main())
