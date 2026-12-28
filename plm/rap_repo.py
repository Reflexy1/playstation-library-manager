"""RAP lookup in user-owned local or remote repositories."""
from __future__ import annotations

import csv
import html
import io
import json
import os
import re
import ssl
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .config import load_config, ps3_license_dir, resolve_app_path
from .http_utils import USER_AGENT

RAP_SIZE = 16

_GDRIVE_FILE_RE = re.compile(r"(?:/file/d/|/d/|[?&]id=)([A-Za-z0-9_-]{15,})")
_GDRIVE_FOLDER_RE = re.compile(r"/folders/([A-Za-z0-9_-]{15,})")
_HEX32_RE = re.compile(r"^[0-9A-Fa-f]{32}$")
_CONTENT_ID_RE = re.compile(r"[A-Z0-9]{6}-[A-Z0-9]{9}_[A-Z0-9]{2}-[A-Z0-9_]{16}")


@dataclass
class RapFetchResult:
    found: bool
    rap_path: Path | None
    content_id: str
    source_desc: str
    message: str


def _strict_https_ctx() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    return ctx


def _http_get(url: str, token: str = "", timeout: int = 25, max_bytes: int = 64 << 20) -> bytes:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"Unsupported URL: {url}")
    headers = {"User-Agent": USER_AGENT}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    ctx = _strict_https_ctx() if parsed.scheme.lower() == "https" else None
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        data = resp.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("The remote license file exceeds the 64 MB size limit.")
        return data


def _download_gdrive_file(file_id: str, token: str = "") -> bytes:
    """Download a Drive file via API v3 with OAuth or through a direct link."""
    if token:
        api_url = f"https://www.googleapis.com/drive/v3/files/{urllib.parse.quote(file_id)}?alt=media"
        return _http_get(api_url, token=token)

    dl_url = f"https://drive.google.com/uc?export=download&id={urllib.parse.quote(file_id)}&confirm=t"
    data = _http_get(dl_url)
    # Handle the Google Drive download confirmation page.
    if data[:64].lstrip().lower().startswith((b"<!doctype html", b"<html")):
        text = data.decode("utf-8", errors="replace")
        m_uuid = re.search(r'name="uuid"\s+value="([^"]+)"', text)
        m_id = re.search(r'name="id"\s+value="([^"]+)"', text)
        if m_uuid:
            fid = m_id.group(1) if m_id else file_id
            confirm_url = (
                f"https://drive.usercontent.google.com/download?id={urllib.parse.quote(fid)}"
                f"&export=download&confirm=t&uuid={urllib.parse.quote(m_uuid.group(1))}"
            )
            data = _http_get(confirm_url)
    return data


def _validate_rap_bytes(raw: bytes, label: str) -> bytes:
    """Require a 16-byte RAP file."""
    if len(raw) == RAP_SIZE:
        return raw
    # Detect HTML sign-in and permission responses.
    if raw[:64].lstrip().lower().startswith((b"<!doctype html", b"<html")):
        raise ValueError(f"{label}: authentication is required or the link is inaccessible.")
    raise ValueError(f"{label}: invalid RAP size ({len(raw)} bytes, expected 16).")


def parse_rap_hex(value: str) -> bytes | None:
    return bytes.fromhex(value) if _HEX32_RE.fullmatch(value) else None


def normalize_content_id(value: str) -> str:
    cid = value.strip().upper()
    return cid if _CONTENT_ID_RE.fullmatch(cid) else ""


def _write_rap(path: Path, data: bytes) -> None:
    temp = tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False)
    temp_path = Path(temp.name)
    try:
        with temp:
            temp.write(data)
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def _extract_rap_from_zip_bytes(zip_bytes: bytes, want_filename_lower: str) -> bytes | None:
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            base_name = Path(info.filename.replace("\\", "/")).name.lower()
            if base_name == want_filename_lower:
                raw = zf.read(info)
                return _validate_rap_bytes(raw, info.filename)
    return None


def _extract_rap_from_zip_file(zip_path: Path, want_filename_lower: str) -> bytes | None:
    if not zipfile.is_zipfile(zip_path):
        return None
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            base_name = Path(info.filename.replace("\\", "/")).name.lower()
            if base_name == want_filename_lower:
                raw = zf.read(info)
                return _validate_rap_bytes(raw, f"{zip_path.name}:{info.filename}")
    return None


def _lookup_in_manifest_text(text: str, content_id: str, token: str = "") -> bytes | None:
    """Read a JSON, TSV, or CSV index mapping Content IDs to URLs or 32 hex characters."""
    cid_up = content_id.upper()
    target_val = ""
    stripped = text.lstrip()

    if stripped.startswith(("{", "[")):
        obj = json.loads(stripped)
        if isinstance(obj, dict):
            for k, v in obj.items():
                if str(k).strip().upper().removesuffix(".RAP") == cid_up:
                    target_val = str(v).strip()
                    break
        elif isinstance(obj, list):
            for item in obj:
                if isinstance(item, dict):
                    k = str(item.get("content_id") or item.get("Content ID") or item.get("id") or "").strip().upper()
                    if k.removesuffix(".RAP") == cid_up:
                        target_val = str(item.get("url") or item.get("rap") or item.get("RAP") or "").strip()
                        break
    else:
        delim = "\t" if "\t" in stripped[:2048] else ","
        reader = csv.DictReader(io.StringIO(stripped), delimiter=delim)
        for row in reader:
            lmap = {str(k).strip().lower(): str(v or "").strip() for k, v in row.items() if k}
            rcid = (lmap.get("content id") or lmap.get("content_id") or lmap.get("id") or "").upper().removesuffix(".RAP")
            if rcid == cid_up:
                target_val = (
                    lmap.get("download .rap file")
                    or lmap.get("rap_url")
                    or lmap.get("url")
                    or lmap.get("rap")
                    or ""
                )
                break

    if not target_val:
        return None
    clean_hex = re.sub(r"[\s\-:]", "", target_val)
    rap_data = parse_rap_hex(clean_hex)
    if rap_data is not None:
        return rap_data
    m_gd = _GDRIVE_FILE_RE.search(target_val)
    if m_gd and "drive.google.com" in target_val.lower():
        raw = _download_gdrive_file(m_gd.group(1), token=token)
        return _validate_rap_bytes(raw, f"{cid_up}.rap")
    if target_val.lower().startswith(("http://", "https://")):
        raw = _http_get(target_val, token=token)
        return _validate_rap_bytes(raw, f"{cid_up}.rap")
    return None


def _search_local_source(local_src: Path, content_id: str) -> tuple[bytes | None, str]:
    want_lower = f"{content_id.upper()}.rap".lower()

    if local_src.is_file():
        ext = local_src.suffix.lower()
        if ext == ".rap" and local_src.name.lower() == want_lower:
            return _validate_rap_bytes(local_src.read_bytes(), local_src.name), f"local file ({local_src.name})"
        if ext == ".zip":
            found = _extract_rap_from_zip_file(local_src, want_lower)
            if found:
                return found, f"local ZIP ({local_src.name})"
        if ext in (".json", ".tsv", ".csv", ".txt"):
            found = _lookup_in_manifest_text(local_src.read_text(encoding="utf-8-sig", errors="replace"), content_id)
            if found:
                return found, f"local index ({local_src.name})"
        return None, ""

    if local_src.is_dir():
        # 1. Look for a direct match at the top of the folder.
        direct = local_src / f"{content_id.upper()}.rap"
        if direct.is_file():
            return _validate_rap_bytes(direct.read_bytes(), direct.name), f"local folder ({local_src})"
        # 2. Search subfolders for a case-insensitive RAP match or ZIP packages.
        zips_to_check: list[Path] = []
        manifests_to_check: list[Path] = []
        for root_str, _dirs, files in os.walk(local_src):
            root_p = Path(root_str)
            for fname in files:
                fl = fname.lower()
                if fl == want_lower:
                    fp = root_p / fname
                    return _validate_rap_bytes(fp.read_bytes(), fp.name), f"local folder ({fp.parent})"
                elif fl.endswith(".zip"):
                    zips_to_check.append(root_p / fname)
                elif fl.endswith((".json", ".tsv", ".csv")):
                    manifests_to_check.append(root_p / fname)
        for zp in zips_to_check:
            found = _extract_rap_from_zip_file(zp, want_lower)
            if found:
                return found, f"local ZIP ({zp.name})"
        for mp in manifests_to_check:
            try:
                found = _lookup_in_manifest_text(mp.read_text(encoding="utf-8-sig", errors="replace"), content_id)
                if found:
                    return found, f"local index ({mp.name})"
            except Exception:
                continue
    return None, ""


def _search_gdrive_folder(folder_id: str, content_id: str, token: str = "") -> tuple[bytes | None, str]:
    want_name = f"{content_id.upper()}.rap"
    want_lower = want_name.lower()

    # 1. Use the official Google Drive v3 API when an OAuth token is supplied.
    if token:
        q = f"'{folder_id}' in parents and trashed = false and name = '{want_name}'"
        api_list = (
            "https://www.googleapis.com/drive/v3/files?"
            + urllib.parse.urlencode({"q": q, "fields": "files(id,name,size)", "pageSize": 5})
        )
        raw_json = _http_get(api_list, token=token)
        files = json.loads(raw_json.decode("utf-8", errors="replace")).get("files", [])
        if files:
            fid = files[0]["id"]
            raw_rap = _download_gdrive_file(fid, token=token)
            return _validate_rap_bytes(raw_rap, want_name), "Google Drive API (private folder)"
        return None, ""

    # 2. Read a Drive folder shared by link through embeddedfolderview.
    embed_url = f"https://drive.google.com/embeddedfolderview?id={urllib.parse.quote(folder_id)}#list"
    page = _http_get(embed_url).decode("utf-8", errors="replace")
    # Match entry-<FILE_ID> blocks to filenames in the listing.
    for m in re.finditer(
        r'id="entry-([A-Za-z0-9_-]{15,})".*?class="flip-entry-title">\s*([^<]+?)\s*</div>',
        page,
        re.DOTALL | re.IGNORECASE,
    ):
        fid = m.group(1)
        fname = html.unescape(m.group(2)).strip()
        if fname.lower() == want_lower:
            raw_rap = _download_gdrive_file(fid)
            return _validate_rap_bytes(raw_rap, fname), "Google Drive (folder link)"
        if fname.lower().endswith(".zip"):
            raw_zip = _download_gdrive_file(fid)
            found = _extract_rap_from_zip_bytes(raw_zip, want_lower)
            if found:
                return found, f"Google Drive ({fname})"
    return None, ""


def _search_remote_source(
    remote_src: str,
    content_id: str,
    token: str = "",
    cache_dir: Path | None = None,
) -> tuple[bytes | None, str]:
    src = remote_src.strip()
    if not src:
        return None, ""
    want_lower = f"{content_id.upper()}.rap".lower()

    # Google Drive folder link
    m_folder = _GDRIVE_FOLDER_RE.search(src)
    if m_folder and "drive.google.com" in src.lower():
        return _search_gdrive_folder(m_folder.group(1), content_id, token=token)

    # Google Drive file link for a ZIP, index, or RAP
    m_file = _GDRIVE_FILE_RE.search(src)
    if m_file and "drive.google.com" in src.lower():
        fid = m_file.group(1)
        cache_file = (cache_dir / f"gdrive_{fid}.cache") if cache_dir else None
        payload: bytes | None = None
        if cache_file and cache_file.is_file() and cache_file.stat().st_size > RAP_SIZE:
            payload = cache_file.read_bytes()
        else:
            payload = _download_gdrive_file(fid, token=token)
            if cache_file and len(payload) > RAP_SIZE and not payload[:32].lstrip().lower().startswith(b"<"):
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                cache_file.write_bytes(payload)

        if len(payload) == RAP_SIZE:
            return payload, "Google Drive (direct RAP file)"
        if payload[:4] == b"PK\x03\x04":
            found = _extract_rap_from_zip_bytes(payload, want_lower)
            if found:
                return found, "Google Drive (ZIP repository)"
            return None, ""
        text = payload.decode("utf-8-sig", errors="replace")
        found = _lookup_in_manifest_text(text, content_id, token=token)
        if found:
            return found, "Google Drive (license index)"
        return None, ""

    # HTTP/HTTPS template, directory, archive, or index URL
    if src.lower().startswith(("http://", "https://")):
        if "{content_id}" in src:
            target_url = src.replace("{content_id}", urllib.parse.quote(content_id.upper()))
            raw = _http_get(target_url, token=token)
            return _validate_rap_bytes(raw, f"{content_id}.rap"), "HTTP/HTTPS repository"

        lower_path = urllib.parse.urlparse(src).path.lower()
        if lower_path.endswith(".zip"):
            raw_zip = _http_get(src, token=token)
            found = _extract_rap_from_zip_bytes(raw_zip, want_lower)
            return (found, "remote ZIP repository") if found else (None, "")
        if lower_path.endswith((".json", ".tsv", ".csv")):
            raw_idx = _http_get(src, token=token).decode("utf-8-sig", errors="replace")
            found = _lookup_in_manifest_text(raw_idx, content_id, token=token)
            return (found, "remote index") if found else (None, "")
        if lower_path.endswith(".rap"):
            raw = _http_get(src, token=token)
            return _validate_rap_bytes(raw, f"{content_id}.rap"), "direct RAP URL"

        base_url = src.rstrip("/") + f"/{urllib.parse.quote(content_id.upper())}.rap"
        raw = _http_get(base_url, token=token)
        return _validate_rap_bytes(raw, f"{content_id}.rap"), "HTTP/HTTPS repository"

    return None, ""


def has_configured_rap_repo(cfg: dict | None = None) -> bool:
    cfg = cfg or load_config()
    return bool(cfg.get("rap_local_dir", "").strip() or cfg.get("rap_remote_source", "").strip())


def obtain_rap_for_pkg(
    content_id: str,
    pkg_dir: str | Path,
    storage_dir: str | Path | None = None,
    cfg: dict | None = None,
    log_cb: Callable[[str], None] | None = None,
    *,
    catalog_rap: bytes | None = None,
    catalog_source: str = "imported PS3 catalog",
) -> RapFetchResult:
    """
    Check the PKG directory, imported catalog, and user license sources.
    Validate the 16-byte license and save `<CONTENT_ID>.rap` alongside the PKG.
    """
    cid = normalize_content_id(content_id or "")
    if not cid:
        return RapFetchResult(
            found=False,
            rap_path=None,
            content_id="",
            source_desc="",
            message="RAP lookup needs a valid Content ID.",
        )

    cfg = cfg or load_config()
    target_dir = Path(pkg_dir)
    dest_rap = target_dir / f"{cid}.rap"

    if catalog_rap is not None and len(catalog_rap) == RAP_SIZE:
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            if not dest_rap.is_file() or dest_rap.stat().st_size != RAP_SIZE or dest_rap.read_bytes() != catalog_rap:
                _write_rap(dest_rap, catalog_rap)
        except OSError as exc:
            return RapFetchResult(False, None, cid, catalog_source, f"Could not write RAP from {catalog_source}: {exc}")
        return RapFetchResult(True, dest_rap, cid, catalog_source,
                              f"Verified the 16-byte RAP from {catalog_source} at {dest_rap}.")

    # 0. Look for an existing 16-byte RAP next to the PKG.
    for existing in target_dir.iterdir() if target_dir.is_dir() else []:
        if existing.is_file() and existing.name.lower() == f"{cid}.rap".lower():
            if existing.stat().st_size == RAP_SIZE:
                return RapFetchResult(
                    found=True,
                    rap_path=existing,
                    content_id=cid,
                    source_desc="present in the PKG folder",
                    message=f"Found an existing 16-byte RAP in the PKG folder: {existing.name}",
                )

    rap_bytes: bytes | None = None
    source_desc = ""
    errors: list[str] = []

    # 1. Check the library for previously imported licenses.
    if storage_dir:
        lib_lic_dir = ps3_license_dir(storage_dir)
        if lib_lic_dir.is_dir():
            try:
                rap_bytes, source_desc = _search_local_source(lib_lic_dir, cid)
            except Exception as e:
                errors.append(f"local library: {e}")

    # 2. Check the configured local source, including synced Drive folders.
    local_cfg = cfg.get("rap_local_dir", "").strip()
    if rap_bytes is None and local_cfg:
        local_path = resolve_app_path(local_cfg)
        if local_path.exists():
            if log_cb:
                log_cb(f"Looking up {cid} in the local RAP repository...")
            try:
                rap_bytes, source_desc = _search_local_source(local_path, cid)
            except Exception as e:
                errors.append(f"local repository: {e}")
        else:
            errors.append(f"configured local path not found ({local_path})")

    # 3. Check the configured remote repository.
    remote_cfg = cfg.get("rap_remote_source", "").strip()
    token_cfg = cfg.get("rap_gdrive_token", "").strip()
    if rap_bytes is None and remote_cfg:
        if log_cb:
            log_cb(f"Looking up {cid} in the remote RAP repository...")
        cache_dir = ps3_license_dir(storage_dir) / "_cache" if storage_dir else None
        try:
            rap_bytes, source_desc = _search_remote_source(remote_cfg, cid, token=token_cfg, cache_dir=cache_dir)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                errors.append(f"remote repository (HTTP {e.code})")
        except Exception as e:
            errors.append(f"remote repository: {e}")

    if rap_bytes is None:
        if errors:
            reason = "; ".join(errors)
        else:
            reason = "no valid RAP in the catalog or configured license sources"
        return RapFetchResult(
            found=False,
            rap_path=None,
            content_id=cid,
            source_desc="",
            message=f"RAP license unavailable for {cid} ({reason}).",
        )

    if len(rap_bytes) != RAP_SIZE:
        return RapFetchResult(
            found=False,
            rap_path=None,
            content_id=cid,
            source_desc=source_desc,
            message=f"Invalid RAP size for {cid} ({len(rap_bytes)} bytes, expected 16).",
        )

    # Atomically save the RAP beside the PKG and copy it to the library when applicable.
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        _write_rap(dest_rap, rap_bytes)
    except OSError as exc:
        return RapFetchResult(False, None, cid, source_desc, f"Could not write RAP from {source_desc}: {exc}")

    if storage_dir:
        lic_copy_dir = ps3_license_dir(storage_dir)
        try:
            lic_copy_dir.mkdir(parents=True, exist_ok=True)
            lic_copy = lic_copy_dir / f"{cid}.rap"
            if lic_copy.resolve() != dest_rap.resolve() and not lic_copy.is_file():
                _write_rap(lic_copy, rap_bytes)
        except OSError:
            pass

    return RapFetchResult(
        found=True,
        rap_path=dest_rap,
        content_id=cid,
        source_desc=source_desc,
        message=f"Verified 16-byte RAP from {source_desc} and saved it to {dest_rap}.",
    )
