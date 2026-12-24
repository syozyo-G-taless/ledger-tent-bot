#!/usr/bin/env python3
"""Write SOURCE_MANIFEST.json for the public code package."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INCLUDE = [
    ".gitignore",
    "LICENSE",
    "NOTICE",
    "PUBLICATION.md",
    "README.md",
    "SECURITY.md",
    "SPEC_REVIEW.md",
    "run.py",
]
INCLUDE_DIRS = ["examples", "ledger_bot", "tests", "tools"]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    files: dict[str, str] = {}
    for name in INCLUDE:
        path = ROOT / name
        files[name] = sha256(path)
    for dirname in INCLUDE_DIRS:
        for path in sorted((ROOT / dirname).rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                files[str(path.relative_to(ROOT))] = sha256(path)
    joined = "\n".join(f"{name} {digest}" for name, digest in sorted(files.items()))
    manifest = {
        "format": "ledger-tent-source-manifest-v1",
        "files": files,
        "source_sha256": hashlib.sha256((joined + "\n").encode("utf-8")).hexdigest(),
    }
    out = ROOT / "SOURCE_MANIFEST.json"
    out.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(manifest["source_sha256"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
