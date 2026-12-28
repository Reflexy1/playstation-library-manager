"""Build the Windows portable folder and ZIP with PyInstaller."""
from __future__ import annotations

import filecmp
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from plm.config import DEFAULT_CONFIG
from plm.ps3_catalog import replace_catalog_from_file

APP_NAME = "PlayStation Library Manager"
ZIP_NAME = "PlayStation_Library_Manager_Portable_Win64.zip"


def build() -> None:
    root = Path(__file__).resolve().parent
    build_dir = root / "build"
    dist_dir = root / "dist"
    package_dir = build_dir / "portable"
    app_out = package_dir / APP_NAME

    print(f"[1/4] Building {APP_NAME}.exe with PyInstaller in one-folder mode...")
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--name",
        APP_NAME,
        "--distpath",
        str(package_dir),
        str(root / "main.py"),
    ]
    subprocess.run(cmd, cwd=str(root), check=True)

    print("[2/4] Preparing the portable files...")
    data_out = app_out / "data"
    tools_out = app_out / "tools"
    data_out.mkdir(parents=True, exist_ok=True)
    tools_out.mkdir(parents=True, exist_ok=True)

    for tsv_name in ("PS3_GAMES.tsv", "PS3_DLCS.tsv"):
        src_tsv = root / "data" / tsv_name
        if src_tsv.is_file():
            replace_catalog_from_file(src_tsv, data_out / tsv_name, keep_rap=False)

    (tools_out / "INFO.txt").write_text(
        "Directory for optional helper tools.\n"
        "PLM handles PS3 PKG and SDAT extraction directly.\n",
        encoding="utf-8",
    )

    # Ship portable defaults without any private paths or repository credentials.
    (app_out / "config.json").write_text(
        json.dumps(DEFAULT_CONFIG, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    shutil.copy2(root / "README.md", app_out / "README.md")

    # Check that private game and license files stay out of the distribution.
    print("[3/4] Checking the portable package...")
    forbidden_exts = {".rap", ".pkg", ".iso", ".bin", ".chd"}
    for f in app_out.rglob("*"):
        if f.is_file() and f.suffix.lower() in forbidden_exts:
            raise RuntimeError(f"Unexpected private file in the distribution: {f}")

    dist_dir.mkdir(parents=True, exist_ok=True)
    zip_path = dist_dir / ZIP_NAME
    print(f"[4/4] Creating portable ZIP: {zip_path}...")
    zip_tmp = zip_path.with_suffix(".tmp")
    with zipfile.ZipFile(zip_tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in sorted(app_out.rglob("*")):
            if file_path.is_file():
                arcname = file_path.relative_to(package_dir).as_posix()
                zf.write(file_path, arcname)
    os.replace(zip_tmp, zip_path)

    live_out = dist_dir / APP_NAME
    exe_name = APP_NAME + ".exe"

    def copy_portable_file(source: str, target: str) -> None:
        relative = Path(source).relative_to(app_out)
        if Path(target).exists():
            if relative.parts[0] in ("data", "config.json") or filecmp.cmp(source, target, shallow=False):
                return
        shutil.copy2(source, target)

    shutil.copytree(app_out, live_out, dirs_exist_ok=True, copy_function=copy_portable_file,
                    ignore=shutil.ignore_patterns(exe_name))

    live_exe = live_out / exe_name
    with tempfile.TemporaryDirectory(dir=live_out) as tmp_dir:
        new_exe = Path(tmp_dir) / exe_name
        shutil.copy2(app_out / exe_name, new_exe)
        try:
            os.replace(new_exe, live_exe)
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32, 1224) or not live_exe.is_file():
                raise
            live_exe = live_out / f"{APP_NAME} (updated).exe"
            os.replace(new_exe, live_exe)
            print("Windows is using the previous executable. The updated executable is in the same folder.")

    size_mb = zip_path.stat().st_size / (1024 * 1024)
    print(f"Executable: {live_exe}")
    print(f"Portable ZIP: {zip_path} ({size_mb:.2f} MB)")


if __name__ == "__main__":
    build()
