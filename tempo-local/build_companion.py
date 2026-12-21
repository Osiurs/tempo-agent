#!/usr/bin/env python3
"""Build a standalone, zero-Python System Tray executable for Tempo Companion.

Usage (on Windows, macOS, or Linux):
    pip install -e "./tempo-local[build]"
    python tempo-local/build_companion.py --server https://tempo.your-domain.com

Produces:
- Windows : `tempo-local/dist/TempoCompanion.exe` (~12-14 MB, --noconsole, System Tray enabled)
- macOS   : `tempo-local/dist/TempoCompanion.app` (+ `TempoCompanion.dmg` if `hdiutil` is available)
- Linux   : `tempo-local/dist/TempoCompanion-linux`

When placed in `tempo-local/dist/` or `storage/bin/`, the Tempo web page (`/machines`)
automatically displays direct 1-click `.exe` / `.dmg` download buttons!
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
COMPANION_SRC = HERE / "tempo_local" / "companion.py"
DIST_DIR = HERE / "dist"


def build(default_server: str = "") -> int:
    try:
        import PyInstaller.__main__  # type: ignore[import-not-found]
    except ImportError:
        print("✗ Chưa cài PyInstaller. Hãy chạy: pip install pyinstaller pystray Pillow websockets", file=sys.stderr)
        return 1

    DIST_DIR.mkdir(parents=True, exist_ok=True)
    src_text = COMPANION_SRC.read_text(encoding="utf-8")
    if default_server.strip():
        src_text = src_text.replace("__TEMPO_DEFAULT_SERVER__", default_server.strip())

    exe_name = (
        "TempoCompanion"
        if sys.platform in ("win32", "cygwin", "darwin")
        else "TempoCompanion-linux"
    )

    with tempfile.TemporaryDirectory() as tmp:
        staged_py = Path(tmp) / "tempo_companion_entry.py"
        staged_py.write_text(src_text, encoding="utf-8")

        pyi_args = [
            str(staged_py),
            "--name", exe_name,
            "--onefile",
            "--windowed",
            "--clean",
            "--noconfirm",
            "--distpath", str(DIST_DIR),
            "--workpath", str(Path(tmp) / "build"),
            "--specpath", str(Path(tmp)),
            "--hidden-import", "websockets",
        ]
        for opt_mod in ("pystray", "PIL", "PIL.Image", "PIL.ImageDraw"):
            try:
                __import__(opt_mod)
                pyi_args.extend(["--hidden-import", opt_mod])
            except ImportError:
                pass

        PyInstaller.__main__.run(pyi_args)

    if sys.platform == "darwin" and shutil.which("hdiutil"):
        app_bundle = DIST_DIR / "TempoCompanion.app"
        dmg_out = DIST_DIR / "TempoCompanion.dmg"
        if app_bundle.exists():
            subprocess.run(
                ["hdiutil", "create", "-volname", "Tempo Companion", "-srcfolder", str(app_bundle), "-ov", "-format", "UDZO", str(dmg_out)],
                check=False,
            )

    print(f"✓ Đã đóng gói thành công tại: {DIST_DIR}")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description="Build standalone Tempo Companion executable")
    ap.add_argument("--server", default="", help="Optional default Tempo server URL to bake into binary")
    args = ap.parse_args()
    sys.exit(build(args.server))


if __name__ == "__main__":
    main()
