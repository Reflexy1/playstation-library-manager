"""Portable settings and relative path resolution."""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

DEFAULT_CONFIG = {
    "storage_dir": "Library",
    "ps3_catalog": "data/PS3_GAMES.tsv",
    "ps3_dlc_catalog": "data/PS3_DLCS.tsv",
    "rap_local_dir": "",
    "rap_remote_source": "",
    "rap_gdrive_token": "",
}


def app_root() -> Path:
    """Return the directory containing the executable or the project root."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def resolve_app_path(rel_or_abs: str | Path) -> Path:
    """Resolve an application-relative or absolute path."""
    p = Path(rel_or_abs)
    if p.is_absolute():
        return p
    candidate = app_root() / p
    if candidate.exists():
        return candidate
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / p
        if bundled.exists():
            return bundled
    return candidate


def imported_ps3_catalog_path(key: str) -> Path:
    data = app_root() / "data"
    name = Path(DEFAULT_CONFIG[key]).name
    legacy = data / "importados" / name
    return legacy if legacy.is_file() else data / "imported" / name


def compatible_folder(parent: Path, name: str, legacy_name: str) -> Path:
    legacy = parent / legacy_name
    return legacy if legacy.is_dir() else parent / name


def ps3_license_dir(storage_dir: str | Path) -> Path:
    return compatible_folder(Path(storage_dir) / "PS3", "Licenses", "Licencas")


def resolve_ps3_catalog_path(cfg: dict, key: str) -> Path:
    default = resolve_app_path(DEFAULT_CONFIG[key])
    configured = resolve_app_path(cfg.get(key) or DEFAULT_CONFIG[key])
    if configured.is_file() and configured.resolve() != default.resolve():
        return configured
    imported = imported_ps3_catalog_path(key)
    return imported if imported.is_file() else default


def to_portable_path_str(target: str | Path) -> str:
    """Store paths inside the application folder as relative paths and others as absolute paths."""
    p = Path(target).resolve()
    root = app_root().resolve()
    try:
        rel = p.relative_to(root)
        return rel.as_posix()
    except ValueError:
        return str(p)


def config_path() -> Path:
    return app_root() / "config.json"


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    cp = config_path()
    if cp.is_file():
        try:
            loaded = json.loads(cp.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                for k in DEFAULT_CONFIG:
                    if k in loaded and isinstance(loaded[k], str):
                        cfg[k] = loaded[k].strip()
        except (OSError, ValueError):
            pass
    return cfg


def save_config(cfg: dict) -> None:
    clean = {k: str(cfg.get(k, v)) for k, v in DEFAULT_CONFIG.items()}
    cp = config_path()
    tmp = cp.with_name("config.json.tmp")
    tmp.write_text(json.dumps(clean, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, cp)


def get_storage_dir(cfg: dict | None = None) -> Path:
    cfg = cfg or load_config()
    p = Path(cfg.get("storage_dir", DEFAULT_CONFIG["storage_dir"]) or DEFAULT_CONFIG["storage_dir"])
    if not p.is_absolute():
        target = app_root() / p
        if p == Path(DEFAULT_CONFIG["storage_dir"]) and not target.exists():
            return compatible_folder(app_root(), p.name, "Biblioteca")
        p = target
    return p


def free_disk_bytes(path: str | Path) -> int:
    """Return the free disk space for `path` even when its subdirectory does not exist."""
    p = Path(path).resolve()
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        return shutil.disk_usage(p).free
    except OSError:
        return 0


def format_size(num_bytes: int | float) -> str:
    n = float(num_bytes or 0)
    if n <= 0:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024.0 or unit == "TB":
            return f"{n:.0f} B" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024.0
    return f"{n:.2f} TB"
