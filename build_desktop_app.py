#!/usr/bin/env python3
"""Build a standalone portable MerchantMasterSync binary via PyInstaller."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parent


def _generate_app_icons(asset_dir: Path) -> tuple[Path, Path]:
    from PIL import Image, ImageDraw  # type: ignore[import-untyped]

    size = 256
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Dark rounded glass tile background + subtle green rim + bright orb
    draw.rounded_rectangle(
        [8, 8, size - 9, size - 9],
        radius=56,
        fill=(18, 22, 24, 255),
        outline=(48, 209, 88, 220),
        width=6,
    )
    draw.ellipse([54, 54, size - 55, size - 55], fill=(48, 209, 88, 42))
    draw.ellipse([80, 80, size - 81, size - 81], fill=(48, 209, 88, 255))
    draw.ellipse([98, 96, 134, 126], fill=(220, 255, 232, 160))

    png_path = asset_dir / "MerchantMasterSync.png"
    ico_path = asset_dir / "MerchantMasterSync.ico"
    img.save(png_path, format="PNG")
    img.save(
        ico_path,
        format="ICO",
        sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)],
    )
    return ico_path, png_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Build portable MerchantMasterSync binary")
    parser.add_argument("--out-dir", default=str(ROOT / "dist_desktop"))
    parser.add_argument("--artifact-name", default=None)
    args = parser.parse_args()

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    ui_dir = ROOT / "snapshot_builder" / "desktop_ui"
    if not (ui_dir / "index.html").is_file():
        raise FileNotFoundError(f"Missing UI asset: {ui_dir / 'index.html'}")

    default_name = (
        "MerchantMasterSync-Windows.exe"
        if sys.platform == "win32"
        else ("MerchantMasterSync-macOS.zip" if sys.platform == "darwin" else "MerchantMasterSync-Linux")
    )
    artifact_name = args.artifact_name or default_name

    with tempfile.TemporaryDirectory(prefix="mm_build_") as tmp:
        tmp_path = Path(tmp)
        asset_dir = tmp_path / "assets"
        asset_dir.mkdir()
        ico_path, png_path = _generate_app_icons(asset_dir)

        entry_stub = tmp_path / "run_desktop_entry.py"
        entry_stub.write_text(
            "from snapshot_builder.desktop_app import main\n"
            "if __name__ == '__main__':\n"
            "    raise SystemExit(main())\n",
            encoding="utf-8",
        )

        dist_work = tmp_path / "dist"
        build_work = tmp_path / "build"
        icon_arg = str(ico_path if sys.platform == "win32" else png_path)

        cmd = [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--onefile",
            "--windowed",
            "--name",
            "MerchantMasterSync",
            "--icon",
            icon_arg,
            "--distpath",
            str(dist_work),
            "--workpath",
            str(build_work),
            "--specpath",
            str(tmp_path),
            "--paths",
            str(ROOT),
            "--add-data",
            f"{ui_dir}{os.pathsep}snapshot_builder/desktop_ui",
            "--collect-all",
            "webview",
            "--collect-data",
            "certifi",
            "--hidden-import",
            "certifi",
            "--collect-submodules",
            "pystray",
            "--collect-submodules",
            "PIL",
            str(entry_stub),
        ]
        if sys.platform == "win32":
            cmd.extend(["--hidden-import", "winreg"])

        res = subprocess.run(cmd, cwd=str(ROOT), check=False)
        if res.returncode != 0:
            return int(res.returncode)

        target_path = out_dir / artifact_name
        if sys.platform == "darwin" and artifact_name.lower().endswith(".zip"):
            app_bundle = dist_work / "MerchantMasterSync.app"
            raw_bin = dist_work / "MerchantMasterSync"
            source_item = app_bundle if app_bundle.exists() else raw_bin
            ditto_bin = shutil.which("ditto")
            if source_item.is_dir() and ditto_bin:
                if target_path.exists():
                    target_path.unlink()
                subprocess.run(
                    [ditto_bin, "-c", "-k", "--keepParent", str(source_item), str(target_path)],
                    check=True,
                )
            else:
                with zipfile.ZipFile(target_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    if source_item.is_dir():
                        for file in sorted(source_item.rglob("*")):
                            if file.is_file():
                                zf.write(file, arcname=str(file.relative_to(dist_work)))
                    else:
                        zf.write(source_item, arcname=source_item.name)
        else:
            built_bin = dist_work / ("MerchantMasterSync.exe" if sys.platform == "win32" else "MerchantMasterSync")
            if not built_bin.is_file():
                raise FileNotFoundError(f"Expected built binary missing: {built_bin}")
            shutil.copy2(built_bin, target_path)

        size_mb = target_path.stat().st_size / 1_000_000
        print(f"[build] built {target_path} ({size_mb:.2f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
