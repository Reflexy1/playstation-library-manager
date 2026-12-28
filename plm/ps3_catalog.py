"""PlayStation 3 game and DLC catalogs in NoPayStation-compatible TSV, CSV, or JSON."""
from __future__ import annotations

import csv
import json
import os
import shutil
import tempfile
from collections import defaultdict, deque
from dataclasses import dataclass, field, replace
from pathlib import Path

from .config import format_size
from .http_utils import fetch_bytes
from .rap_repo import normalize_content_id, parse_rap_hex

_RAP_STATUSES = {"", "REQUIRED", "MISSING", "NOT REQUIRED", "UNLOCK/LICENSE BY DLC", "FREE"}


@dataclass
class PS3GameEntry:
    title_id: str
    region: str
    name: str
    pkg_url: str
    rap_status: str
    content_id: str
    last_modified: str
    file_size: int
    sha256: str
    rap_data: bytes | None = field(default=None, repr=False)
    rap_link: str = field(default="", repr=False)
    catalog_path: Path | None = None
    is_dlc: bool = False

    @property
    def has_valid_url(self) -> bool:
        u = self.pkg_url.strip().lower()
        return u.startswith(("http://", "https://"))

    @property
    def size_formatted(self) -> str:
        return format_size(self.file_size) if self.file_size > 0 else "—"

    @property
    def license_label(self) -> str:
        if self.rap_data is not None:
            return "RAP available"
        r = self.rap_status.strip().upper()
        if r in ("NOT REQUIRED", "UNLOCK/LICENSE BY DLC", "FREE"):
            return "No RAP required"
        if not r or r in ("MISSING", "INVALID"):
            return "Unavailable"
        return "RAP required"


def _pick(row: dict, *candidates: str) -> str:
    lower_map = {str(k).strip().lower(): v for k, v in row.items() if k is not None}
    for c in candidates:
        val = lower_map.get(c.lower())
        if val is not None:
            return str(val).strip()
    return ""


def _parse_int(val: str) -> int:
    try:
        return int(float(val.strip()))
    except (ValueError, AttributeError, OverflowError):
        return 0


def load_ps3_catalog(path: str | Path, *, is_dlc: bool = False) -> list[PS3GameEntry]:
    """Load a PS3 game or DLC catalog from TSV, CSV, or JSON."""
    p = Path(path)
    if not p.is_file():
        return []

    ext = p.suffix.lower()
    rows: list[dict] = []
    with p.open(encoding="utf-8-sig", errors="replace", newline="") as f:
        sample = f.read(4096)
        f.seek(0)
        if sample.lstrip().startswith(("{", "[")):
            data = json.load(f)
            if isinstance(data, dict):
                data = data.get("dlcs", data.get("games", list(data.values())))
            if isinstance(data, list):
                rows = [r for r in data if isinstance(r, dict)]
        else:
            delim = "\t" if ext in (".tsv", ".txt") else ","
            if "\t" in sample and ext != ".csv":
                delim = "\t"
            elif "," in sample and "\t" not in sample:
                delim = ","
            reader = csv.DictReader(f, delimiter=delim)
            rows = list(reader)

    entries: list[PS3GameEntry] = []
    for row in rows:
        tid = _pick(row, "Title ID", "title_id", "id", "serial").upper().replace("-", "")
        name = _pick(row, "Name", "title", "game")
        if not tid and not name:
            continue
        region = _pick(row, "Region", "region").upper() or "UNKNOWN"
        pkg_url = _pick(row, "PKG direct link", "pkg_url", "url", "download_url")
        rap = _pick(row, "RAP", "rap", "license")
        rap_data = parse_rap_hex(rap)
        rap_status = "REQUIRED" if rap_data is not None else rap.upper()
        if rap_status not in _RAP_STATUSES:
            rap_status = "INVALID"
        cid = _pick(row, "Content ID", "content_id")
        mod = _pick(row, "Last Modification Date", "last_modified", "date")
        fsize = _parse_int(_pick(row, "File Size", "file_size", "size"))
        sha256 = _pick(row, "SHA256", "sha256").lower()

        entries.append(
            PS3GameEntry(
                title_id=tid,
                region=region,
                name=name,
                pkg_url=pkg_url,
                rap_status=rap_status,
                content_id=cid,
                last_modified=mod,
                file_size=fsize,
                sha256=sha256,
                rap_data=rap_data,
                rap_link=_pick(row, "Download .RAP file", "rap_url"),
                catalog_path=p,
                is_dlc=is_dlc,
            )
        )

    entries.sort(key=lambda e: (e.name.casefold(), e.title_id, e.region))
    return entries


def find_ps3_entry(entries: list[PS3GameEntry], content_id: str) -> PS3GameEntry | None:
    """Find the license by Content ID when matching entries agree."""
    cid = normalize_content_id(content_id)
    if not cid:
        return None
    matches = [e for e in entries if e.content_id.strip().upper() == cid]
    with_rap = [e for e in matches if e.rap_data is not None]
    if with_rap:
        return with_rap[0] if len({e.rap_data for e in with_rap}) == 1 else None
    return matches[0] if matches else None


def filter_ps3_catalog(
    entries: list[PS3GameEntry],
    query: str = "",
    region: str = "All",
) -> list[PS3GameEntry]:
    q = query.strip().casefold()
    q_clean = q.replace("-", "")
    reg = region.strip().upper()
    use_reg = reg and reg not in ("TODAS", "ALL", "*")

    result = []
    for e in entries:
        if use_reg and e.region != reg:
            continue
        if q:
            if (
                q not in e.name.casefold()
                and q_clean not in e.title_id.casefold()
                and q not in e.content_id.casefold()
            ):
                continue
        result.append(e)
    return result


def _write_catalog(entries: list[PS3GameEntry], dst: Path, *, keep_rap: bool) -> None:
    with dst.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, delimiter="\t", lineterminator="\n")
        writer.writerow([
            "Title ID", "Region", "Name", "PKG direct link", "RAP",
            "Content ID", "Last Modification Date", "Download .RAP file", "File Size", "SHA256"
        ])
        for e in entries:
            rap = e.rap_data.hex() if keep_rap and e.rap_data is not None else e.rap_status
            writer.writerow([
                e.title_id, e.region, e.name, e.pkg_url, rap,
                e.content_id, e.last_modified, e.rap_link if keep_rap else "", e.file_size or "", e.sha256
            ])


def replace_catalog_from_file(src_path: str | Path, dest_path: str | Path, *, keep_rap: bool = True) -> int:
    """Validate the catalog and preserve the original TSV on local imports."""
    src, dst = Path(src_path), Path(dest_path)
    entries = load_ps3_catalog(src)
    if not entries:
        raise ValueError("The selected file contains no valid PS3 entries.")
    dst.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dst.parent) as tmp_dir:
        tmp = Path(tmp_dir) / dst.name
        with src.open(encoding="utf-8-sig", errors="replace") as f:
            header = f.readline()
        if keep_rap and "\t" in header and not header.lstrip().startswith(("{", "[")):
            shutil.copyfile(src, tmp)
        else:
            _write_catalog(entries, tmp, keep_rap=keep_rap)
        os.replace(tmp, dst)
    return len(entries)


def refresh_catalog_from_url(url: str, dest_path: str | Path) -> int:
    """Refresh metadata and keep locally imported license data."""
    raw = fetch_bytes(url, timeout=30, max_bytes=32 << 20)
    dst = Path(dest_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dst.parent) as tmp_dir:
        dl_tmp = Path(tmp_dir) / "catalog.download"
        dl_tmp.write_bytes(raw)
        online = load_ps3_catalog(dl_tmp)
        if not online:
            raise ValueError("The URL contains no valid PS3 entries.")
        local: dict[tuple[str, str, str], deque[PS3GameEntry]] = defaultdict(deque)
        for entry in load_ps3_catalog(dst):
            if entry.rap_data is not None or entry.rap_link:
                local[entry.content_id.upper(), entry.pkg_url, entry.name].append(entry)
        entries = []
        for entry in online:
            previous_rows = local.get((entry.content_id.upper(), entry.pkg_url, entry.name))
            if previous_rows:
                previous = previous_rows.popleft()
                entry = replace(entry, rap_data=previous.rap_data, rap_link=previous.rap_link,
                                rap_status=previous.rap_status)
            else:
                entry = replace(entry, rap_data=None, rap_link="")
            entries.append(entry)
        entries.extend(entry for remaining in local.values() for entry in remaining)
        _write_catalog(entries, dl_tmp, keep_rap=True)
        os.replace(dl_tmp, dst)
    return len(entries)
