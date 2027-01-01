#!/usr/bin/env python3
"""Package Antigravity-ColabHub into a distributable release ZIP + SHA256SUMS."""

from __future__ import annotations

import argparse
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
    "server/daemon.py",
    "server/ssh_bridge.py",
    "assets/pricing_catalog.json",
    "skills/colabhub/SKILL.md",
    "rules/AGENTS.md",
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
EXCLUDE_REL_DIRS = {
    "assets/screenshots",
}
EXCLUDE_SUFFIXES = (".pyc", ".pyo", ".log", ".tmp", ".bak", ".swp")


def _check_json_lock_version(path: Path, expected_version: str, label: str) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    root_ver = data.get("version")
    if root_ver != expected_version:
        raise RuntimeError(
            f"Version mismatch: plugin.json={expected_version} vs {label} version={root_ver}"
        )
    pkg_root = (data.get("packages") or {}).get("") or {}
    pkg_ver = pkg_root.get("version")
    if pkg_ver != expected_version:
        raise RuntimeError(
            f"Version mismatch: plugin.json={expected_version} vs {label} packages[''].version={pkg_ver}"
        )


def _check_versions(expected_version: str, expect_tag: str | None = None) -> None:
    ext_manifest = json.loads((ROOT / "extension" / "manifest.json").read_text(encoding="utf-8"))
    if ext_manifest.get("version") != expected_version:
        raise RuntimeError(
            f"Version mismatch: plugin.json={expected_version} vs extension/manifest.json={ext_manifest.get('version')}"
        )

    bg_js = (ROOT / "extension" / "background.js").read_text(encoding="utf-8")
    m_bg = re.search(r'^const\s+EXT_VERSION\s*=\s*"([^"]+)"\s*;', bg_js, flags=re.M)
    if not m_bg or m_bg.group(1) != expected_version:
        raise RuntimeError(
            f"Version mismatch: plugin.json={expected_version} vs extension/background.js EXT_VERSION={m_bg.group(1) if m_bg else 'missing'}"
        )

    ui_pkg = json.loads((ROOT / "ui" / "package.json").read_text(encoding="utf-8"))
    if ui_pkg.get("version") != expected_version:
        raise RuntimeError(
            f"Version mismatch: plugin.json={expected_version} vs ui/package.json={ui_pkg.get('version')}"
        )

    _check_json_lock_version(ROOT / "ui" / "package-lock.json", expected_version, "ui/package-lock.json")

    app_ts = (ROOT / "ui" / "src" / "app.ts").read_text(encoding="utf-8")
    m_app = re.search(r'new\s+App\(\s*\{\s*name:\s*"ColabHub"\s*,\s*version:\s*"([^"]+)"', app_ts)
    if not m_app or m_app.group(1) != expected_version:
        raise RuntimeError(
            f"Version mismatch: plugin.json={expected_version} vs ui/src/app.ts={m_app.group(1) if m_app else 'missing'}"
        )

    pyproj_txt = (ROOT / "server" / "pyproject.toml").read_text(encoding="utf-8")
    m_py = re.search(r'^version\s*=\s*"([^"]+)"', pyproj_txt, flags=re.M)
    if not m_py or m_py.group(1) != expected_version:
        raise RuntimeError(
            f"Version mismatch: plugin.json={expected_version} vs server/pyproject.toml={m_py.group(1) if m_py else 'missing'}"
        )

    uv_lock_txt = (ROOT / "server" / "uv.lock").read_text(encoding="utf-8")
    m_uv = re.search(
        r'^\[\[package\]\]\s*\nname\s*=\s*"antigravity-colabhub"\s*\nversion\s*=\s*"([^"]+)"',
        uv_lock_txt,
        flags=re.M,
    )
    if not m_uv or m_uv.group(1) != expected_version:
        raise RuntimeError(
            f"Version mismatch: plugin.json={expected_version} vs server/uv.lock={m_uv.group(1) if m_uv else 'missing'}"
        )

    docs_pkg = json.loads((ROOT / "docs" / "package.json").read_text(encoding="utf-8"))
    if docs_pkg.get("version") != expected_version:
        raise RuntimeError(
            f"Version mismatch: plugin.json={expected_version} vs docs/package.json={docs_pkg.get('version')}"
        )

    _check_json_lock_version(ROOT / "docs" / "package-lock.json", expected_version, "docs/package-lock.json")

    vp_cfg = (ROOT / "docs" / ".vitepress" / "config.mts").read_text(encoding="utf-8")
    m_vp = re.search(r"text:\s*['\"]v(\d+\.\d+\.\d+(?:-[^'\"]+)?)['\"]", vp_cfg)
    if not m_vp or m_vp.group(1) != expected_version:
        raise RuntimeError(
            f"Version mismatch: plugin.json={expected_version} vs docs/.vitepress/config.mts={m_vp.group(1) if m_vp else 'missing'}"
        )

    wsb_path = ROOT / "server" / "web_sniper_bridge.py"
    if wsb_path.is_file():
        wsb_txt = wsb_path.read_text(encoding="utf-8")
        m_wsb = re.search(
            r'"service"\s*:\s*"colabhub-web-bridge"\s*,\s*"version"\s*:\s*"([^"]+)"',
            wsb_txt,
        )
        if not m_wsb or m_wsb.group(1) != expected_version:
            raise RuntimeError(
                f"Version mismatch: plugin.json={expected_version} vs server/web_sniper_bridge.py={m_wsb.group(1) if m_wsb else 'missing'}"
            )

    settings_ts_path = ROOT / "ui" / "src" / "views" / "settings.ts"
    if settings_ts_path.is_file():
        settings_ts = settings_ts_path.read_text(encoding="utf-8")
        m_sts = re.search(r'current_version\s*\|\|\s*"([^"]+)"', settings_ts)
        if not m_sts or m_sts.group(1) != expected_version:
            raise RuntimeError(
                f"Version mismatch: plugin.json={expected_version} vs ui/src/views/settings.ts={m_sts.group(1) if m_sts else 'missing'}"
            )

    readme_path = ROOT / "README.md"
    if readme_path.is_file():
        readme_txt = readme_path.read_text(encoding="utf-8")
        m_rm = re.search(r"img\.shields\.io/badge/version-v(\d+\.\d+\.\d+(?:-[A-Za-z0-9.]+)?)-", readme_txt)
        if not m_rm or m_rm.group(1) != expected_version:
            raise RuntimeError(
                f"Version mismatch: plugin.json={expected_version} vs README.md={m_rm.group(1) if m_rm else 'missing'}"
            )

    docs_index_path = ROOT / "docs" / "index.md"
    if docs_index_path.is_file():
        docs_idx = docs_index_path.read_text(encoding="utf-8")
        m_di = re.search(r'doc-version-tag">v(\d+\.\d+\.\d+(?:-[A-Za-z0-9.]+)?)<', docs_idx)
        if not m_di or m_di.group(1) != expected_version:
            raise RuntimeError(
                f"Version mismatch: plugin.json={expected_version} vs docs/index.md={m_di.group(1) if m_di else 'missing'}"
            )

    dash_html_path = ROOT / "ui" / "dist" / "dashboard.html"
    if dash_html_path.is_file():
        dash_html = dash_html_path.read_text(encoding="utf-8", errors="replace")
        m_dash = re.search(r'name\s*:\s*"ColabHub"\s*,\s*version\s*:\s*"([^"]+)"', dash_html)
        if m_dash:
            if m_dash.group(1) != expected_version:
                raise RuntimeError(
                    f"Version mismatch: plugin.json={expected_version} vs ui/dist/dashboard.html={m_dash.group(1)}"
                )
        elif (
            f'version:"{expected_version}"' not in dash_html
            and f'version: "{expected_version}"' not in dash_html
            and f'"{expected_version}"' not in dash_html
        ):
            raise RuntimeError(
                f"Version mismatch: plugin.json={expected_version} not found in ui/dist/dashboard.html"
            )

    tag = (expect_tag or "").strip()
    if not tag and (
        os.environ.get("GITHUB_REF_TYPE") == "tag"
        or os.environ.get("GITHUB_REF", "").startswith("refs/tags/")
    ):
        tag = os.environ.get("GITHUB_REF_NAME", "").strip()
    if tag and tag != f"v{expected_version}":
        raise RuntimeError(
            f"Release tag mismatch: expected v{expected_version} (from plugin.json) vs tag={tag}"
        )


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Package Antigravity-ColabHub release ZIP + SHA256SUMS.")
    parser.add_argument("--dry-run", action="store_true", help="Validate and list package count without writing ZIP.")
    parser.add_argument("--check-only", action="store_true", help="Only verify required artifacts and version alignment.")
    parser.add_argument("--expect-tag", default="", help="Require tag name (e.g. v1.3.0) to match plugin.json version.")
    parser.add_argument("--output-dir", default="", help="Optional output directory (defaults to dist-release/).")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)

    for req in REQUIRED_ARTIFACTS:
        p = ROOT / req
        if not p.is_file() or p.is_symlink():
            sys.stderr.write(f"ERROR: Missing required build artifact: {req}\n")
            return 1

    manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
    version = str(manifest["version"]).strip()
    _check_versions(version, expect_tag=args.expect_tag or None)

    if args.check_only:
        print(f"[check-only] All artifacts and version files match v{version}")
        return 0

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
        cur = ROOT
        for part in Path(rel_dir).parts:
            cur = cur / part
            if cur.is_symlink():
                sys.stderr.write(f"ERROR: Refusing to package symlinked directory: {cur.relative_to(ROOT)}\n")
                return 1
        if not base.exists() or not base.is_dir():
            sys.stderr.write(f"ERROR: Missing required directory: {rel_dir}\n")
            return 1
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            kept_dirs: list[str] = []
            for d in sorted(dirnames):
                full_d = Path(dirpath) / d
                rel_d = full_d.relative_to(ROOT).as_posix()
                if (
                    d in EXCLUDE_NAMES
                    or d == "tests"
                    or rel_d in EXCLUDE_REL_DIRS
                    or (rel_dir == "assets" and d == "screenshots")
                    or full_d.is_symlink()
                ):
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs
            for fn in sorted(filenames):
                if fn in EXCLUDE_NAMES or fn.startswith(".env.") or fn.endswith(EXCLUDE_SUFFIXES):
                    continue
                full = Path(dirpath) / fn
                if full.is_symlink():
                    sys.stderr.write(f"ERROR: Refusing to package symlink: {full.relative_to(ROOT)}\n")
                    return 1
                arc = "colabhub/" + full.relative_to(ROOT).as_posix()
                files_to_pack.append((full, arc))

    if args.dry_run:
        print(f"[dry-run] Would package {len(files_to_pack)} files for v{version}")
        return 0

    out_dir = Path(args.output_dir) if args.output_dir else (ROOT / "dist-release")
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / "antigravity-colabhub.zip"

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for src, arc in files_to_pack:
            zf.write(src, arc)

    sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    (out_dir / "SHA256SUMS").write_text(f"{sha}  {zip_path.name}\n", encoding="utf-8")
    print(f"Packaged {zip_path} ({zip_path.stat().st_size} bytes, {len(files_to_pack)} files, sha256={sha})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
