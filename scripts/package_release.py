#!/usr/bin/env python3
"""Package Antigravity-ColabHub into a distributable release ZIP + SHA256SUMS."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INCLUDE_DIRS = ("assets", "extension", "rules", "server", "skills", "ui/dist")
INCLUDE_FILES = ("plugin.json", "mcp_config.json", "README.md", "CHANGELOG.md", "LICENSE", "NOTICE")
EXCLUDE_NAMES = {".git", ".venv", "__pycache__", ".pytest_cache", "node_modules", ".DS_Store", "client_secret.json"}


def main() -> int:
    manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
    version = manifest["version"]
    out_dir = ROOT / "dist-release"
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / "antigravity-colabhub.zip"
    dry_run = "--dry-run" in sys.argv

    files_to_pack: list[tuple[Path, str]] = []
    for rel in INCLUDE_FILES:
        p = ROOT / rel
        if p.is_file():
            files_to_pack.append((p, f"colabhub/{rel}"))

    for rel_dir in INCLUDE_DIRS:
        base = ROOT / rel_dir
        if not base.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in EXCLUDE_NAMES and d != "tests"]
            for fn in sorted(filenames):
                if fn in EXCLUDE_NAMES or fn.endswith((".pyc", ".pyo")):
                    continue
                full = Path(dirpath) / fn
                arc = "colabhub/" + full.relative_to(ROOT).as_posix()
                files_to_pack.append((full, arc))

    if dry_run:
        print(f"[dry-run] Would package {len(files_to_pack)} files for v{version}")
        return 0

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for src, arc in files_to_pack:
            zf.write(src, arc)

    sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    (out_dir / "SHA256SUMS").write_text(f"{sha}  {zip_path.name}\n", encoding="utf-8")
    print(f"Packaged {zip_path} ({zip_path.stat().st_size} bytes, sha256={sha})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
