"""Count direct supabase-py data calls (.table/.rpc/.from_/storage) in application code (tests excluded)."""
from __future__ import annotations

import collections
import re
import subprocess
import sys

CALL = re.compile(r"(?<!library_store)\.(table|rpc|from_)\(|\.storage\.|(?<!library_store\.)storage\.from_\(")
LIBRARY = re.compile(r"library_documents|library_events|cv_embeddings|proposal_embeddings|consultants|data_library|"
                     r"style_artifacts|match_proposals|match_consultants|\"documents\"|cortech-documents|storage")


def main() -> int:
    files = subprocess.run(["git", "ls-files", "*.py"], capture_output=True, text=True, check=True).stdout.split()
    total = collections.Counter()
    library = collections.Counter()
    for f in files:
        if f.startswith("tests/"):
            continue
        for line in open(f, encoding="utf-8"):
            if line.lstrip().startswith("#"):
                continue
            n = len(CALL.findall(line))
            if n:
                total[f] += n
                if LIBRARY.search(line) or f in ("dashboard/library.py", "dashboard/data_library.py", "embed_cvs.py",
                                                 "intelligence/library_ingest.py", "dashboard/track_record.py"):
                    library[f] += n
    for f, n in total.most_common():
        print(f"{n:4d}  {library.get(f, 0):4d} library/docs   {f}")
    print(f"total {sum(total.values())}; document/CV/embedding/library {sum(library.values())}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
