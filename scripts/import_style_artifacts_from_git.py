"""One-time: move the formerly committed style guides into the style_artifacts table.

The repo no longer carries intelligence/style_guides/*.md (they quote real
proposals). This reads them from a git revision where they still existed and
publishes each as the active artifact. Dry run unless --publish.

    python scripts/import_style_artifacts_from_git.py --ref 30da99c
    BD_CORTECH_MIGRATION_CONFIRM=yes python scripts/import_style_artifacts_from_git.py --ref 30da99c --publish
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FILES = {
    "voice_exemplars": "intelligence/style_guides/voice_exemplars.md",
    "eoi_style": "intelligence/style_guides/eoi_style.md",
    "full_proposal_style": "intelligence/style_guides/full_proposal_style.md",
}


def read_at(ref: str, path: str) -> str:
    return subprocess.check_output(["git", "show", f"{ref}:{path}"], cwd=ROOT, text=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args(argv)
    contents = {kind: read_at(args.ref, path) for kind, path in FILES.items()}
    for kind, text in contents.items():
        print(f"{kind}: {len(text.split())} words")
    if not args.publish:
        print("Dry run: pass --publish to save them as active artifacts")
        return 0
    if os.getenv("BD_CORTECH_MIGRATION_CONFIRM", "").lower() != "yes":
        raise SystemExit("set BD_CORTECH_MIGRATION_CONFIRM=yes to publish")
    from database import bd_db
    with bd_db.connect() as conn:
        for kind, text in contents.items():
            version = bd_db.publish_style_artifact(conn, kind, text, [], f"git:{args.ref}")
            print(f"published {kind} v{version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
