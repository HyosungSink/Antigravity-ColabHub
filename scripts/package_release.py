#!/usr/bin/env python3
"""Package Antigravity-ColabHub into a distributable release ZIP + SHA256SUMS."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INCLUDE_DIRS = ("assets", "extension", "rules", "server", "skills", "ui/dist")
INCLUDE_FILES = ("plugin.json", "mcp_config.json", "README.md", "CHANGELOG.md", "LICENSE", "NOTICE")
REQUIRED_ARTIFACTS = (
    "plugin.json",
    "mcp_config.json",
    "server/supervisor.py",
    "server/server.py",
    "ui/dist/dashboard.html",
    "extension/manifest.json",
)
EXCLUDE_NAMES = {
    ".git",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    "node_modules",
    ".DS_Store",
    "client_secret.json",
    ".env",
}
EXCLUDE_SUFFIXES = (".pyc", ".pyo", ".log", ".tmp", ".bak", ".swp")


def _check_versions(expected_version: str) -> None:
    ext_manifest = json.loads((ROOT / "extension" / "manifest.json").read_text(encoding="utf-8"))
    if ext_manifest.get("version") != expected_version:
        raise RuntimeError(
            f"Version mismatch: plugin.json={expected_version} vs extension/manifest.json={ext_manifest.get('version')}"
        )
    ui_pkg = json.loads((ROOT / "ui" / "package.json").read_text(encoding="utf-8"))
    if ui_pkg.get("version") != expected_version:
        raise RuntimeError(
            f"Version mismatch: plugin.json={expected_version} vs ui/package.json={ui_pkg.get('version')}"
        )
    pyproj_txt = (ROOT / "server" / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproj_txt, flags=re.M)
    if not m or m.group(1) != expected_version:
        raise RuntimeError(
            f"Version mismatch: plugin.json={expected_version} vs server/pyproject.toml={m.group(1) if m else 'missing'}"
        )


def main() -> int:
    for req in REQUIRED_ARTIFACTS:
        p = ROOT / req
        if not p.is_file() or p.is_symlink():
            sys.stderr.write(f"ERROR: Missing required build artifact: {req}\n")
            return 1

    manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
    version = str(manifest["version"]).strip()
    _check_versions(version)

    out_dir = ROOT / "dist-release"
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / "antigravity-colabhub.zip"
    dry_run = "--dry-run" in sys.argv

    files_to_pack: list[tuple[Path, str]] = []
    for rel in INCLUDE_FILES:
        p = ROOT / rel
        if p.is_symlink():
            sys.stderr.write(f"ERROR: Refusing to package symlink: {rel}\n")
            return 1
        if p.is_file():
            files_to_pack.append((p, f"colabhub/{rel}"))

    for rel_dir in INCLUDE_DIRS:
        base = ROOT / rel_dir
        if not base.exists():
            sys.stderr.write(f"ERROR: Missing required directory: {rel_dir}\n")
            return 1
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d not in EXCLUDE_NAMES
                and d != "tests"
                and not (Path(dirpath) / d).is_symlink()
            )
            for fn in sorted(filenames):
                if fn in EXCLUDE_NAMES or fn.startswith(".env.") or fn.endswith(EXCLUDE_SUFFIXES):
                    continue
                full = Path(dirpath) / fn
                if full.is_symlink():
                    sys.stderr.write(f"ERROR: Refusing to package symlink: {full.relative_to(ROOT)}\n")
                    return 1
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
