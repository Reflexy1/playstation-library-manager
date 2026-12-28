"""PS3 update discovery, downloads, and local license imports."""
from __future__ import annotations

import os
import re
import shutil
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .config import compatible_folder, format_size, load_config, ps3_license_dir
from .http_utils import DownloadError, download_file, fetch_bytes, verify_file_integrity
from .ps3_catalog import PS3GameEntry
from .rap_repo import RapFetchResult, normalize_content_id, obtain_rap_for_pkg

PSN_UPDATE_XML_URL = "https://a0.ww.np.dl.playstation.net/tpl/np/{tid}/{tid}-ver.xml"
SONY_CDN_SUFFIX = ".dl.playstation.net"
TITLE_ID_RE = re.compile(r"^[A-Z]{4}[0-9]{5}$")


class UpdateDiscoveryError(Exception):
    """PSN update manifest lookup or parsing failure."""


@dataclass
class PS3UpdatePackage:
    title_id: str
    version: str
    size: int
    sha1sum: str
    url: str
    ps3_system_ver: str = ""
    title: str = ""

    @property
    def filename(self) -> str:
        name = Path(urllib.parse.urlparse(self.url).path).name
        return name if name.lower().endswith(".pkg") else f"{self.title_id}-v{self.version}.pkg"

    @property
    def size_formatted(self) -> str:
        return format_size(self.size)


def normalize_title_id(title_id: str) -> str:
    tid = (title_id or "").strip().replace("-", "").replace("_", "").upper()
    if not TITLE_ID_RE.match(tid):
        raise UpdateDiscoveryError(f"Invalid Title ID {title_id!r}. Expected a format such as NPUA80472 or BCUS98148.")
    return tid


def version_tuple(ver: str) -> tuple[int, ...]:
    s = (ver or "").strip()
    if not s:
        return (0,)
    parts = []
    for p in s.split("."):
        digits = re.sub(r"\D", "", p)
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def parse_update_xml(xml_bytes: bytes, expected_tid: str) -> list[PS3UpdatePackage]:
    """Parse the PSN titlepatch manifest and return the available updates."""
    text = xml_bytes.decode("utf-8", errors="replace").strip()
    if not text or "Not found" in text or "NoSuchKey" in text:
        return []
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise UpdateDiscoveryError("The update manifest contains unsupported DTD or ENTITY declarations.")

    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise UpdateDiscoveryError(f"Invalid XML from the update server: {e}") from None

    if root.tag == "Error":
        code_el = root.find("Code")
        if code_el is not None and code_el.text in ("NoSuchKey", "AccessDenied"):
            return []
        raise UpdateDiscoveryError(f"The PSN server returned an XML error: {ET.tostring(root, encoding='unicode')[:120]}")

    if root.tag != "titlepatch":
        return []

    xml_tid = (root.get("titleid") or expected_tid).strip().replace("-", "").upper()
    if xml_tid and xml_tid != expected_tid:
        raise UpdateDiscoveryError(f"The update manifest is for {xml_tid}. The requested Title ID was {expected_tid}.")

    packages: list[PS3UpdatePackage] = []
    last_title = ""
    for pkg_el in root.iter("package"):
        ver = (pkg_el.get("version") or "").strip()
        url = (pkg_el.get("url") or "").strip()
        sha1 = (pkg_el.get("sha1sum") or "").strip().lower()
        sys_ver = (pkg_el.get("ps3_system_ver") or "").strip()
        try:
            size = int(pkg_el.get("size") or "0")
        except ValueError:
            raise UpdateDiscoveryError(f"Invalid package size in the manifest for version {ver}.") from None

        if not ver or not url or size <= 0:
            continue

        parsed_url = urllib.parse.urlparse(url)
        host = (parsed_url.hostname or "").lower()
        if parsed_url.scheme not in ("http", "https") or not host.endswith(SONY_CDN_SUFFIX):
            raise UpdateDiscoveryError(f"Update URL outside the official Sony domain: {url}")
        if sha1 and (len(sha1) != 40 or any(c not in "0123456789abcdef" for c in sha1)):
            raise UpdateDiscoveryError(f"Invalid SHA-1 in the manifest for version {ver}.")

        title_el = pkg_el.find("./paramsfo/TITLE")
        if title_el is not None and title_el.text:
            last_title = title_el.text.replace("\n", " ").strip()

        packages.append(
            PS3UpdatePackage(
                title_id=expected_tid,
                version=ver,
                size=size,
                sha1sum=sha1,
                url=url,
                ps3_system_ver=sys_ver,
                title=last_title,
            )
        )

    if last_title:
        for p in packages:
            if not p.title:
                p.title = last_title

    packages.sort(key=lambda p: version_tuple(p.version))
    return packages


def query_ps3_updates(title_id: str) -> list[PS3UpdatePackage]:
    """Query the official PSN update server by Title ID, following Rusty PSN's approach."""
    tid = normalize_title_id(title_id)
    url = PSN_UPDATE_XML_URL.format(tid=tid)
    try:
        xml_bytes = fetch_bytes(url, timeout=20, max_bytes=2 << 20)
    except DownloadError as e:
        msg = str(e)
        if "HTTP 404" in msg:
            return []
        raise UpdateDiscoveryError(msg) from None
    return parse_update_xml(xml_bytes, tid)


def ps3_dirs(storage_dir: str | Path, title_id: str) -> dict[str, Path]:
    """Return PS3 library paths for a Title ID."""
    base = Path(storage_dir) / "PS3"
    tid = title_id.strip().upper()
    dl_root = base / "Downloads" / tid
    installed = compatible_folder(base, "Installed Games", "Jogos Instalados")
    return {
        "ps3_root": base,
        "downloads_dir": dl_root,
        "dlc_downloads_dir": dl_root / "DLCs",
        "dlc_installed_dir": compatible_folder(base, "Installed DLCs", "DLCs Instaladas") / tid,
        "updates_dir": dl_root / "Updates",
        "licenses_dir": ps3_license_dir(storage_dir),
        "installed_root": installed,
        "installed_game_dir": installed / tid,
    }


def read_pkg_content_id(pkg_path: Path) -> str:
    try:
        with open(pkg_path, "rb") as f:
            head = f.read(0x54)
        if len(head) >= 0x54 and head[:4] == b"\x7fPKG":
            return head[0x30:0x54].split(b"\x00", 1)[0].decode("ascii", errors="replace").strip().upper()
    except OSError:
        pass
    return ""


def resolve_rap_alongside_pkg(
    pkg_path: Path,
    content_id: str,
    storage_dir: str | Path,
    entry: PS3GameEntry | None = None,
    cfg: dict | None = None,
    log_cb: Callable[[str], None] | None = None,
) -> tuple[RapFetchResult, str]:
    """
    Look up the Content ID and its 16-byte RAP in the catalog or user sources.
    Save the license alongside the PKG and log the result.
    Return the lookup result and a warning if the RAP is unavailable.
    """
    header_cid = read_pkg_content_id(pkg_path)
    cid = header_cid or normalize_content_id(content_id or "")
    if log_cb:
        log_cb(f"Detected Content ID: {cid or 'Unknown'}")

    catalog_cid = normalize_content_id(entry.content_id) if entry else ""
    if header_cid and catalog_cid and header_cid != catalog_cid:
        warning = f"PKG Content ID {header_cid} differs from the selected entry ({catalog_cid}). RAP unavailable."
        if log_cb:
            log_cb(f"WARNING: {warning}")
        return RapFetchResult(False, None, cid, "", warning), warning

    catalog_rap = entry.rap_data if entry and catalog_cid and catalog_cid == cid else None
    catalog_source = f"catalog {entry.catalog_path}" if entry and entry.catalog_path else "imported PS3 catalog"
    if entry and catalog_rap is None and log_cb:
        log_cb(f"RAP from {catalog_source} for {cid or 'unknown Content ID'}: {entry.rap_status or 'empty field'}.")

    res = obtain_rap_for_pkg(
        content_id=cid,
        pkg_dir=pkg_path.parent,
        storage_dir=storage_dir,
        cfg=cfg or load_config(),
        log_cb=log_cb,
        catalog_rap=catalog_rap,
        catalog_source=catalog_source,
    )

    if res.found and res.rap_path is not None:
        if log_cb:
            log_cb(res.message)
            log_cb(
                f"SUCCESS: PKG ({pkg_path.name}) and RAP license ({res.rap_path.name}, 16 bytes) "
                f"saved to {res.rap_path.parent}"
            )
        return res, ""

    is_free_title = entry is not None and entry.license_label == "No RAP required"
    if is_free_title:
        if log_cb:
            log_cb(f"Note for {cid}: the catalog indicates no RAP is required.")
        return res, ""

    warn_msg = (
        f"{res.message} The PKG is ready. Its matching RAP license is unavailable."
    )
    if entry and entry.rap_status == "REQUIRED" and entry.rap_data is None:
        warn_msg += " Use Import PS3 Catalog to select the original TSV with the authorized license."
    if log_cb:
        log_cb(f"WARNING: {warn_msg}")
    return res, warn_msg


def download_ps3_base_game(
    entry: PS3GameEntry,
    storage_dir: str | Path,
    cfg: dict | None = None,
    fetch_rap: bool = True,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_cb: Callable[[], bool] | None = None,
    log_cb: Callable[[str], None] | None = None,
) -> tuple[Path, Path | None, str]:
    """
    Download a game or DLC PKG from the authorized catalog URL.
    When requested, save the matching 16-byte RAP alongside it.
    Return the PKG path, optional RAP path, and any RAP warning.
    """
    if not entry.has_valid_url:
        raise DownloadError(
            f"{entry.name} ({entry.title_id}) has no direct PKG link in the catalog. "
            "Use Import Local Files to register a PKG already on disk."
        )
    cid = normalize_content_id(entry.content_id)
    tid = cid[7:16] if entry.is_dlc and cid else entry.title_id
    if not TITLE_ID_RE.fullmatch(tid):
        tid = cid[7:16]
    if not TITLE_ID_RE.fullmatch(tid):
        raise DownloadError(f"Invalid Title ID for {entry.name}.")
    dirs = ps3_dirs(storage_dir, tid)
    kind = "DLC" if entry.is_dlc else "base game"
    suffix = "_dlc" if entry.is_dlc else "_base"
    fname = f"{cid or (tid + suffix)}.pkg"
    dest = dirs["dlc_downloads_dir" if entry.is_dlc else "downloads_dir"] / fname
    if log_cb:
        log_cb(f"Starting {kind} download for {entry.name} ({tid}) -> {dest.name}")
    path = download_file(
        url=entry.pkg_url,
        dest_path=dest,
        expected_size=entry.file_size,
        expected_sha256=entry.sha256,
        progress_cb=progress_cb,
        cancel_cb=cancel_cb,
        log_cb=log_cb,
    )
    if log_cb:
        log_cb(f"{kind} PKG ready at {path}")

    if not fetch_rap:
        return path, None, ""

    rap_res, warn_msg = resolve_rap_alongside_pkg(
        pkg_path=path,
        content_id=entry.content_id,
        storage_dir=storage_dir,
        entry=entry,
        cfg=cfg,
        log_cb=log_cb,
    )
    return path, rap_res.rap_path, warn_msg


def download_ps3_updates(
    updates: list[PS3UpdatePackage],
    storage_dir: str | Path,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_cb: Callable[[], bool] | None = None,
    log_cb: Callable[[str], None] | None = None,
) -> list[Path]:
    """Download update packages and check their sizes and SHA-1 hashes."""
    if not updates:
        return []
    total_bytes = sum(u.size for u in updates) or 1
    completed_bytes = 0
    downloaded_paths: list[Path] = []

    for idx, upd in enumerate(updates, start=1):
        dirs = ps3_dirs(storage_dir, upd.title_id)
        dest = dirs["updates_dir"] / upd.filename
        if log_cb:
            log_cb(
                f"[{idx}/{len(updates)}] Downloading update v{upd.version} "
                f"({upd.size_formatted}) -> {upd.filename}"
            )

        def _sub_progress(got: int, _tot: int, base_done: int = completed_bytes) -> None:
            if progress_cb:
                progress_cb(base_done + got, total_bytes)

        path = download_file(
            url=upd.url,
            dest_path=dest,
            expected_size=upd.size,
            expected_sha1=upd.sha1sum,
            allow_pkg_body_sha1=True,
            progress_cb=_sub_progress,
            cancel_cb=cancel_cb,
            log_cb=log_cb,
        )
        downloaded_paths.append(path)
        completed_bytes += upd.size
        if log_cb:
            log_cb(f"Verified update v{upd.version} (SHA-1: {upd.sha1sum[:12]}...).")

    return downloaded_paths


def import_rap_license(rap_path: str | Path, storage_dir: str | Path) -> Path:
    """Validate and copy the user's RAP license into the library."""
    src = Path(rap_path)
    if not src.is_file():
        raise ValueError(f"RAP file not found: {src}")
    if src.stat().st_size != 16:
        raise ValueError(f"Invalid RAP file {src.name}. Expected 16 bytes, got {src.stat().st_size}.")
    if any(c in '<>:"/\\|?*' for c in src.name):
        raise ValueError(f"Invalid RAP filename: {src.name}")

    lic_dir = ps3_license_dir(storage_dir)
    lic_dir.mkdir(parents=True, exist_ok=True)
    dst = lic_dir / src.name
    if src.resolve() != dst.resolve():
        tmp = dst.with_name(dst.name + ".tmp")
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    return dst


def find_user_rap_for_content(content_id: str, storage_dir: str | Path, extra_dirs: list[Path] | None = None) -> Path | None:
    """Look up a user-imported RAP by Content ID without reading its contents."""
    if not content_id:
        return None
    want = f"{content_id.strip().upper()}.rap".lower()
    search = [ps3_license_dir(storage_dir)]
    if extra_dirs:
        search.extend(extra_dirs)
    for d in search:
        if d and d.is_dir():
            try:
                for f in d.iterdir():
                    if f.is_file() and f.name.lower() == want and f.stat().st_size == 16:
                        return f
            except OSError:
                continue
    return None
