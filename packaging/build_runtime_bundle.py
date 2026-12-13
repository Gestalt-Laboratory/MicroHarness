"""Build the embeddable MicroHarness runtime bundle (`MicroHarness-runtime-<version>.tar.gz`).

This archive contains `micro_harness/` Python modules, compiled `frontend/dist/`
assets, and `manifest.json` so host apps (like OmniLLm) can verify its SHA-256
and install MicroHarness runtime updates independently without rebuilding the host.
"""
from __future__ import annotations

import argparse
import io
import json
import sys
import tarfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from micro_harness.version import APP_NAME, APP_VERSION, GITHUB_REPO


def build_runtime_bundle(version: str = APP_VERSION, output_dir: Path | None = None) -> Path:
    pkg_dir = ROOT / "micro_harness"
    ui_dist = ROOT / "frontend" / "dist"
    if not (pkg_dir / "__init__.py").is_file():
        raise FileNotFoundError(f"Missing micro_harness package at {pkg_dir}")
    if not (ui_dist / "index.html").is_file():
        raise FileNotFoundError(f"Missing compiled frontend at {ui_dist / 'index.html'}. Run `npm run build` first.")

    out_dir = output_dir or (ROOT / "release")
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_path = out_dir / f"MicroHarness-runtime-{version}.tar.gz"

    manifest = json.dumps(
        {
            "app": APP_NAME,
            "version": version,
            "repo": GITHUB_REPO,
            "built_at": datetime.now(timezone.utc).isoformat(),
        },
        indent=2,
        ensure_ascii=False,
    ).encode("utf-8")

    with tarfile.open(archive_path, "w:gz") as tar:
        info = tarfile.TarInfo(name="manifest.json")
        info.size = len(manifest)
        info.mode = 0o644
        tar.addfile(info, io.BytesIO(manifest))

        for path in sorted(pkg_dir.rglob("*")):
            if "__pycache__" in path.parts or path.suffix == ".pyc" or not path.is_file():
                continue
            rel = Path("micro_harness") / path.relative_to(pkg_dir)
            tar.add(path, arcname=rel.as_posix())

        for path in sorted(ui_dist.rglob("*")):
            if not path.is_file():
                continue
            rel = Path("frontend/dist") / path.relative_to(ui_dist)
            tar.add(path, arcname=rel.as_posix())

    return archive_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Build embeddable MicroHarness runtime archive")
    parser.add_argument("--version", default=APP_VERSION, help="Runtime version tag (without leading v)")
    parser.add_argument("--output-dir", default="", help="Output directory (defaults to release/)")
    args = parser.parse_args()

    out = Path(args.output_dir) if args.output_dir else None
    path = build_runtime_bundle(version=args.version.lstrip("vV"), output_dir=out)
    print(f"Runtime bundle created: {path}")


if __name__ == "__main__":
    main()
