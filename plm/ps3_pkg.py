"""Safe inspection and extraction of PS3 PKGs with sequential patch installation."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import struct
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .config import format_size, free_disk_bytes
from .crypto_ps3 import (
    CryptoPS3Error,
    PS3_GPKG_KEY,
    PSP_PKG_KEY,
    aes_ctr_at,
    decrypt_sdat_in_place,
    merge_sfo_bytes,
    parse_sfo_bytes,
    pkg_debug_at,
)
from .http_utils import verify_file_integrity
from .ps3_catalog import PS3GameEntry
from .rap_repo import normalize_content_id
from .ps3_updates import (
    PS3UpdatePackage,
    download_ps3_base_game,
    download_ps3_updates,
    ps3_dirs,
    query_ps3_updates,
    resolve_rap_alongside_pkg,
    version_tuple,
)

PKG_MAGIC = b"\x7fPKG"
EXTRACTION_CHUNK = 4 << 20  # 4 MB
PKG_FLAG_OVERWRITE = 0x80000000
PKG_FLAG_PSP_KEY = 0x10000000
PKG_TYPE_DIR_SET = (0x04, 0x12)
PKG_TYPE_SDAT = 0x09

_WIN_RESERVED = re.compile(
    r"^(con|prn|aux|nul|conin\$|conout\$|com[0-9\u00b9\u00b2\u00b3]|lpt[0-9\u00b9\u00b2\u00b3])(\..*)?$",
    re.IGNORECASE,
)
_WIN_BAD_CHARS = set('<>:"|?*') | {chr(c) for c in range(32)}


class PkgInstallError(Exception):
    """PKG validation, extraction, or patch installation failure."""


@dataclass
class PkgEntry:
    name: str
    data_offset: int
    data_size: int
    flags: int
    use_psp_key: bool

    @property
    def is_dir(self) -> bool:
        return (self.flags & 0xFF) in PKG_TYPE_DIR_SET

    @property
    def overwrite(self) -> bool:
        return bool(self.flags & PKG_FLAG_OVERWRITE)

    @property
    def is_sdat(self) -> bool:
        return (self.flags & 0xFF) == PKG_TYPE_SDAT or self.name.lower().endswith(".sdat")


@dataclass
class PkgMetadata:
    path: Path
    content_id: str
    title_id: str
    title: str
    category: str
    version: str
    app_ver: str
    target_app_ver: str
    system_ver: str
    item_count: int
    unpacked_size: int
    has_eboot: bool

    @property
    def effective_version(self) -> str:
        if self.app_ver and version_tuple(self.app_ver) >= version_tuple(self.version):
            return self.app_ver
        return self.version or self.app_ver or "01.00"

    @property
    def is_dlc_only(self) -> bool:
        return not self.has_eboot and not self.app_ver and self.category not in ("HG", "DG")


def safe_pkg_target(out_dir: Path, raw_entry_name: str) -> Path:
    """Block path traversal, reserved Windows names, and unsafe characters."""
    if not raw_entry_name or raw_entry_name.startswith("/") or "\\" in raw_entry_name:
        raise PkgInstallError(f"Invalid path inside PKG: {raw_entry_name!r}")
    trimmed = raw_entry_name[:-1] if raw_entry_name.endswith("/") else raw_entry_name
    parts = trimmed.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise PkgInstallError(f"Unsafe path component inside PKG: {raw_entry_name!r}")
        if part[-1] in ". " or part[0] == " ":
            raise PkgInstallError(f"Name with an invalid leading space or trailing space or period: {raw_entry_name!r}")
        if any(c in _WIN_BAD_CHARS for c in part):
            raise PkgInstallError(f"Character prohibited by Windows in PKG path: {raw_entry_name!r}")
        stem = part.split(".")[0].rstrip(" ")
        if _WIN_RESERVED.match(stem) or _WIN_RESERVED.match(part):
            raise PkgInstallError(f"Reserved Windows device name inside PKG: {raw_entry_name!r}")

    root_resolved = out_dir.resolve()
    target = root_resolved.joinpath(*parts).resolve()
    if root_resolved != target and root_resolved not in target.parents:
        raise PkgInstallError(f"Blocked extraction outside the destination folder: {raw_entry_name!r}")
    return target


def _content_id_to_title_id(content_id: str) -> str:
    parts = (content_id or "").split("-")
    if len(parts) >= 2 and len(parts[1]) >= 9:
        return parts[1][:9].upper()
    return ""


class PkgArchive:
    """Reader and extractor for retail and debug PS3 PKG files."""

    HEADER_STRUCT = struct.Struct(">4sHHIIIIQQQ36s")

    def __init__(self, path: str | Path):
        self.path = Path(path)
        if not self.path.is_file():
            raise PkgInstallError(f"PKG file not found: {self.path}")
        file_size = self.path.stat().st_size
        if file_size < 0xE0:
            raise PkgInstallError(f"{self.path.name}: file is too small to be a valid PKG.")

        with open(self.path, "rb") as f:
            head = f.read(0xC0)

        if head[:4] != PKG_MAGIC:
            raise PkgInstallError(f"{self.path.name}: unsupported format (missing \\x7fPKG signature).")

        (
            _magic,
            self.revision,
            self.pkg_type,
            _meta_off,
            _meta_cnt,
            _meta_sz,
            self.item_count,
            self.total_size,
            self.data_offset,
            self.data_size,
            raw_cid,
        ) = self.HEADER_STRUCT.unpack_from(head, 0)

        if self.pkg_type not in (1, 2):
            raise PkgInstallError(f"{self.path.name}: incompatible package type ({self.pkg_type}). Expected a PS3 package.")
        if self.revision not in (0x8000, 0x0000):
            raise PkgInstallError(f"{self.path.name}: unsupported PKG revision ({self.revision:#x}).")
        if self.data_offset + self.data_size > file_size or self.item_count > 200000:
            raise PkgInstallError(f"{self.path.name}: truncated package or corrupt header.")

        self.content_id = raw_cid.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
        self.qa_digest = head[0x60:0x70]
        self.riv = head[0x70:0x80]
        self.is_debug = self.revision == 0x0000
        self.table_use_psp_key = self.pkg_type == 2
        self._entries_cache: list[PkgEntry] | None = None

    def verify_internal_footer_sha1(self) -> None:
        """Check the internal SHA-1 stored in the PKG footer."""
        size = self.path.stat().st_size
        if size <= 0x20:
            raise PkgInstallError(f"{self.path.name}: invalid PKG file.")
        cut = size - 0x20
        h = hashlib.sha1()
        done = 0
        with open(self.path, "rb") as f:
            while done < cut:
                b = f.read(min(EXTRACTION_CHUNK, cut - done))
                if not b:
                    break
                h.update(b)
                done += len(b)
            f.seek(cut)
            footer = f.read(20)
        if h.digest() != footer:
            raise PkgInstallError(
                f"{self.path.name}: the internal SHA-1 does not match. The package may be corrupt or incomplete."
            )

    def _decrypt_slice(self, f, rel_offset: int, length: int, use_psp_key: bool = False) -> bytes:
        if length <= 0:
            return b""
        aligned = rel_offset - (rel_offset % 16)
        pad_lead = rel_offset - aligned
        read_len = ((pad_lead + length + 15) // 16) * 16
        f.seek(self.data_offset + aligned)
        raw = f.read(read_len)
        if self.is_debug:
            dec = pkg_debug_at(self.qa_digest, aligned, raw)
        else:
            key = PSP_PKG_KEY if use_psp_key else PS3_GPKG_KEY
            dec = aes_ctr_at(key, self.riv, aligned, raw)
        return dec[pad_lead:pad_lead + length]

    def entries(self) -> list[PkgEntry]:
        if self._entries_cache is not None:
            return self._entries_cache

        with open(self.path, "rb") as f:
            for table_psp in ([self.table_use_psp_key, not self.table_use_psp_key] if not self.is_debug else [False]):
                raw_table = self._decrypt_slice(f, 0, 0x20 * self.item_count, use_psp_key=table_psp)
                if len(raw_table) < 0x20 * self.item_count:
                    continue
                parsed: list[PkgEntry] = []
                valid = True
                for i in range(self.item_count):
                    noff, nsize, doff, dsize, flags, _pad = struct.unpack_from(">IIQQII", raw_table, 0x20 * i)
                    if noff + nsize > self.data_size or doff + dsize > self.data_size or nsize == 0 or nsize > 1024:
                        valid = False
                        break
                    entry_psp = (not self.is_debug) and (table_psp or bool(flags & PKG_FLAG_PSP_KEY))
                    raw_name = self._decrypt_slice(f, noff, nsize, use_psp_key=entry_psp).split(b"\x00", 1)[0]
                    if not raw_name or any(b < 0x20 for b in raw_name):
                        valid = False
                        break
                    name = raw_name.decode("utf-8", errors="replace")
                    parsed.append(PkgEntry(name=name, data_offset=doff, data_size=dsize, flags=flags, use_psp_key=entry_psp))
                if valid:
                    self._entries_cache = parsed
                    return parsed

        raise PkgInstallError(f"{self.path.name}: could not read the PKG file table.")

    def read_entry_bytes(self, target_rel_name: str) -> bytes | None:
        want = target_rel_name.replace("\\", "/").strip("/").lower()
        for e in self.entries():
            if not e.is_dir and e.name.replace("\\", "/").strip("/").lower() == want:
                with open(self.path, "rb") as f:
                    return self._decrypt_slice(f, e.data_offset, e.data_size, use_psp_key=e.use_psp_key)
        return None

    def inspect_metadata(self) -> PkgMetadata:
        items = self.entries()
        # Validate every entry path before extraction.
        dummy_root = Path("path_validation")
        for e in items:
            safe_pkg_target(dummy_root, e.name)

        unpacked_size = sum(e.data_size for e in items if not e.is_dir)
        lower_names = {e.name.replace("\\", "/").strip("/").lower() for e in items if not e.is_dir}
        has_eboot = "usrdir/eboot.bin" in lower_names

        sfo_bytes = self.read_entry_bytes("PARAM.SFO")
        sfo: dict[str, str | int] = {}
        if sfo_bytes:
            try:
                sfo = parse_sfo_bytes(sfo_bytes)
            except CryptoPS3Error as err:
                raise PkgInstallError(f"{self.path.name}: invalid PARAM.SFO ({err}).") from None

        tid = str(sfo.get("TITLE_ID") or _content_id_to_title_id(self.content_id)).strip().upper()
        if not tid:
            raise PkgInstallError(f"{self.path.name}: could not identify the package Title ID.")

        title = str(sfo.get("TITLE") or sfo.get("TITLE_00") or tid).replace("\n", " ").strip()
        category = str(sfo.get("CATEGORY") or "").strip().upper()
        version = str(sfo.get("VERSION") or "").strip()
        app_ver = str(sfo.get("APP_VER") or "").strip()
        target_app_ver = str(sfo.get("TARGET_APP_VER") or "").strip()
        system_ver = str(sfo.get("PS3_SYSTEM_VER") or "").strip()

        return PkgMetadata(
            path=self.path,
            content_id=self.content_id,
            title_id=tid,
            title=title,
            category=category,
            version=version,
            app_ver=app_ver,
            target_app_ver=target_app_ver,
            system_ver=system_ver,
            item_count=self.item_count,
            unpacked_size=unpacked_size,
            has_eboot=has_eboot,
        )

    def extract_into(
        self,
        dest_dir: Path,
        is_patch: bool = False,
        progress_cb: Callable[[int, int], None] | None = None,
        cancel_cb: Callable[[], bool] | None = None,
        log_cb: Callable[[str], None] | None = None,
    ) -> int:
        """Extract or apply a patch, honoring overwrite flags and processing PARAM.SFO and SDAT."""
        items = self.entries()
        total_bytes = sum(e.data_size for e in items if not e.is_dir) or 1
        done_bytes = 0
        written_files = 0
        sdat_candidates: list[Path] = []

        dest_dir = dest_dir.resolve()
        dest_dir.mkdir(parents=True, exist_ok=True)

        with open(self.path, "rb") as f:
            for e in items:
                if cancel_cb and cancel_cb():
                    raise PkgInstallError("Extraction or installation canceled.")

                target = safe_pkg_target(dest_dir, e.name)
                if e.is_dir:
                    target.mkdir(parents=True, exist_ok=True)
                    continue

                norm_rel = e.name.replace("\\", "/").strip("/").lower()
                target.parent.mkdir(parents=True, exist_ok=True)

                # Merge PARAM.SFO metadata when applying a patch.
                if is_patch and norm_rel == "param.sfo" and target.is_file():
                    patch_sfo = self._decrypt_slice(f, e.data_offset, e.data_size, use_psp_key=e.use_psp_key)
                    merged_sfo = merge_sfo_bytes(target.read_bytes(), patch_sfo)
                    tmp = target.with_name(target.name + ".tmp")
                    tmp.write_bytes(merged_sfo)
                    os.replace(tmp, target)
                    done_bytes += e.data_size
                    written_files += 1
                    if progress_cb:
                        progress_cb(done_bytes, total_bytes)
                    continue

                # Honor the PKG_FLAG_OVERWRITE bit for existing files.
                if is_patch and target.exists() and not e.overwrite:
                    done_bytes += e.data_size
                    if progress_cb:
                        progress_cb(done_bytes, total_bytes)
                    continue

                tmp = target.with_name(target.name + ".tmp")
                try:
                    with open(tmp, "wb") as out_f:
                        pos = 0
                        while pos < e.data_size:
                            if cancel_cb and cancel_cb():
                                raise PkgInstallError("Extraction or installation canceled.")
                            step = min(EXTRACTION_CHUNK, e.data_size - pos)
                            out_f.write(self._decrypt_slice(f, e.data_offset + pos, step, use_psp_key=e.use_psp_key))
                            pos += step
                            done_bytes += step
                            if progress_cb:
                                progress_cb(done_bytes, total_bytes)
                    os.replace(tmp, target)
                    written_files += 1
                    if e.is_sdat:
                        sdat_candidates.append(target)
                except BaseException:
                    tmp.unlink(missing_ok=True)
                    raise

        for sdat_path in sdat_candidates:
            try:
                if decrypt_sdat_in_place(sdat_path) and log_cb:
                    log_cb(f"  Processed SDATA: {sdat_path.relative_to(dest_dir).as_posix()}")
            except CryptoPS3Error as err:
                raise PkgInstallError(f"Failed to process {sdat_path.name}: {err}") from None

        return written_files


def _looks_like_update_filename(name: str) -> bool:
    return bool(re.search(r"-A\d{4}-V\d{4}", name, re.IGNORECASE))


def plan_installation_sequence(
    base_pkg_path: str | Path,
    update_pkg_paths: list[str | Path],
    manifest_updates: list[PS3UpdatePackage] | None = None,
    verify_footers: bool = True,
    log_cb: Callable[[str], None] | None = None,
) -> tuple[tuple[PkgArchive, PkgMetadata], list[tuple[PkgArchive, PkgMetadata]], str]:
    """Validate metadata and Title IDs, then determine the patch order."""
    base_arch = PkgArchive(base_pkg_path)
    base_meta = base_arch.inspect_metadata()

    if base_meta.is_dlc_only or not base_meta.has_eboot:
        raise PkgInstallError(
            f"Base package {base_meta.path.name} is missing USRDIR/EBOOT.BIN. "
            "Select the full base-game PKG."
        )
    if base_meta.target_app_ver or _looks_like_update_filename(base_meta.path.name):
        raise PkgInstallError(
            f"{base_meta.path.name} is an update package that requires prior version "
            f"{base_meta.target_app_ver or 'base'}. Select the base-game PKG."
        )
    if verify_footers:
        if log_cb:
            log_cb(f"Verifying the base game internal SHA-1: {base_meta.path.name}...")
        base_arch.verify_internal_footer_sha1()

    inspected_updates: list[tuple[PkgArchive, PkgMetadata]] = []
    seen_versions: dict[str, Path] = {}

    for up_path in update_pkg_paths:
        up_arch = PkgArchive(up_path)
        up_meta = up_arch.inspect_metadata()
        if up_meta.title_id != base_meta.title_id:
            raise PkgInstallError(
                f"Incompatible package {up_meta.path.name} has Title ID {up_meta.title_id}. "
                f"The base-game Title ID is {base_meta.title_id}."
            )
        if up_meta.is_dlc_only:
            raise PkgInstallError(
                f"{up_meta.path.name} appears to be DLC without an update version. "
                "Select update packages for this operation."
            )
        if verify_footers:
            if log_cb:
                log_cb(f"Verifying the update's internal SHA-1: {up_meta.path.name}...")
            up_arch.verify_internal_footer_sha1()

        ver = up_meta.effective_version
        if ver in seen_versions and seen_versions[ver].resolve() != up_meta.path.resolve():
            if log_cb:
                log_cb(f"Skipping duplicate version {ver} package ({up_meta.path.name}).")
            continue
        seen_versions[ver] = up_meta.path
        inspected_updates.append((up_arch, up_meta))

    # Sort by numeric version from the manifest or PARAM.SFO.
    inspected_updates.sort(key=lambda pair: version_tuple(pair[1].effective_version))

    base_ver = base_meta.effective_version
    applicable_updates: list[tuple[PkgArchive, PkgMetadata]] = []
    for arch, meta in inspected_updates:
        if version_tuple(meta.effective_version) <= version_tuple(base_ver):
            if log_cb:
                log_cb(
                    f"Skipping {meta.path.name} (v{meta.effective_version}). The base game is already at v{base_ver}."
                )
            continue
        applicable_updates.append((arch, meta))

    # Check for intermediate updates required by the Sony manifest or TARGET_APP_VER.
    curr_ver = base_ver
    if applicable_updates and manifest_updates:
        highest_target = applicable_updates[-1][1].effective_version
        available_vers = {m.effective_version for _, m in applicable_updates}
        for man_pkg in manifest_updates:
            if version_tuple(base_ver) < version_tuple(man_pkg.version) <= version_tuple(highest_target):
                if man_pkg.version not in available_vers:
                    raise PkgInstallError(
                        f"Required version {man_pkg.version} is missing from the installation plan. "
                        f"It must be installed before version {highest_target}."
                    )

    for _arch, meta in applicable_updates:
        if meta.target_app_ver:
            if version_tuple(meta.target_app_ver) != version_tuple(curr_ver):
                raise PkgInstallError(
                    f"Invalid update sequence for {meta.path.name} (v{meta.effective_version}). It "
                    f"requires v{meta.target_app_ver}, but the preceding installed version is v{curr_ver}. "
                    "Import or download the required intermediate update."
                )
        curr_ver = meta.effective_version

    return (base_arch, base_meta), applicable_updates, curr_ver


def _replace_dir_retry(src: Path, dst: Path, tries: int = 8) -> None:
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.4)


def _publish_installation(stage_dir: Path, final_dir: Path, backup_dir: Path) -> None:
    if final_dir.exists():
        if backup_dir.exists():
            shutil.rmtree(backup_dir)
        _replace_dir_retry(final_dir, backup_dir)
    try:
        _replace_dir_retry(stage_dir, final_dir)
    except BaseException:
        if not final_dir.exists() and backup_dir.exists():
            _replace_dir_retry(backup_dir, final_dir)
        raise
    if backup_dir.exists():
        shutil.rmtree(backup_dir, ignore_errors=True)


def extract_and_install_ps3_game(
    base_pkg_path: str | Path,
    update_pkg_paths: list[str | Path] | None,
    install_root_dir: str | Path,
    manifest_updates: list[PS3UpdatePackage] | None = None,
    verify_footers: bool = True,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_cb: Callable[[], bool] | None = None,
    log_cb: Callable[[str], None] | None = None,
) -> tuple[Path, str]:
    """
    Verify and extract the base PKG and apply the patches in order.
    Preserve the original PKGs and publish the installed game under <install_root_dir>/<TITLE_ID>.
    Return the installation path and the final verified version.
    """
    (base_arch, base_meta), updates_plan, expected_final_ver = plan_installation_sequence(
        base_pkg_path=base_pkg_path,
        update_pkg_paths=list(update_pkg_paths or []),
        manifest_updates=manifest_updates,
        verify_footers=verify_footers,
        log_cb=log_cb,
    )

    install_root = Path(install_root_dir)
    install_root.mkdir(parents=True, exist_ok=True)

    total_unpacked = base_meta.unpacked_size + sum(m.unpacked_size for _, m in updates_plan)
    required_space = total_unpacked + (128 << 20)
    free_space = free_disk_bytes(install_root)
    if free_space < required_space:
        raise PkgInstallError(
            f"Not enough disk space in {install_root}. {format_size(free_space)} free, "
            f"at least {format_size(required_space)} required."
        )

    tid = base_meta.title_id
    final_dir = install_root / tid
    stage_dir = install_root / f"{tid}.installing"
    backup_dir = install_root / f"{tid}.old_backup"

    if stage_dir.exists():
        shutil.rmtree(stage_dir, ignore_errors=True)
    stage_dir.mkdir(parents=True, exist_ok=True)

    grand_total = max(1, total_unpacked)
    completed_before = 0

    try:
        if log_cb:
            log_cb(
                f"Extracting base game: {base_meta.title} ({tid}) v{base_meta.effective_version} "
                f"[{base_meta.item_count} entries, {format_size(base_meta.unpacked_size)}]..."
            )

        def _base_prog(done: int, _tot: int) -> None:
            if progress_cb:
                progress_cb(min(grand_total, done), grand_total)

        base_arch.extract_into(
            stage_dir,
            is_patch=False,
            progress_cb=_base_prog,
            cancel_cb=cancel_cb,
            log_cb=log_cb,
        )
        completed_before += base_meta.unpacked_size

        for idx, (up_arch, up_meta) in enumerate(updates_plan, start=1):
            if log_cb:
                log_cb(
                    f"Applying patch [{idx}/{len(updates_plan)}]: v{up_meta.effective_version} "
                    f"({up_meta.path.name}, {up_meta.item_count} entries)..."
                )

            def _patch_prog(done: int, _tot: int, offset: int = completed_before) -> None:
                if progress_cb:
                    progress_cb(min(grand_total, offset + done), grand_total)

            up_arch.extract_into(
                stage_dir,
                is_patch=True,
                progress_cb=_patch_prog,
                cancel_cb=cancel_cb,
                log_cb=log_cb,
            )
            completed_before += up_meta.unpacked_size

        # Verify the final installed version.
        sfo_file = stage_dir / "PARAM.SFO"
        eboot_file = stage_dir / "USRDIR" / "EBOOT.BIN"
        if not sfo_file.is_file() or not eboot_file.is_file():
            raise PkgInstallError(
                "Final validation failed. PARAM.SFO or USRDIR/EBOOT.BIN is missing."
            )

        final_sfo = parse_sfo_bytes(sfo_file.read_bytes())
        installed_tid = str(final_sfo.get("TITLE_ID") or "").strip().upper()
        installed_app_ver = str(final_sfo.get("APP_VER") or "").strip()
        installed_ver = str(final_sfo.get("VERSION") or "").strip()
        actual_ver = (
            installed_app_ver
            if installed_app_ver and version_tuple(installed_app_ver) >= version_tuple(installed_ver)
            else (installed_ver or installed_app_ver)
        )

        if installed_tid != tid:
            raise PkgInstallError(
                f"Final validation failed. Installed Title ID {installed_tid}, expected {tid}."
            )
        if version_tuple(actual_ver) != version_tuple(expected_final_ver):
            raise PkgInstallError(
                f"Final validation failed. Installed version {actual_ver}, expected {expected_final_ver}."
            )

        # Publish the installed game atomically.
        _publish_installation(stage_dir, final_dir, backup_dir)

        if progress_cb:
            progress_cb(grand_total, grand_total)
        if log_cb:
            log_cb(
                f"Installation complete and verified. "
                f"Game: {base_meta.title} ({tid}) | Final version: {actual_ver} | Folder: {final_dir}"
            )
        return final_dir, actual_ver

    except BaseException:
        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
        raise


def discover_local_pkgs_for_title(
    title_id: str,
    storage_dir: str | Path,
    extra_paths: list[str | Path] | None = None,
    *,
    base_content_id: str = "",
) -> tuple[Path | None, list[Path]]:
    """Find the base PKG and updates in the library or in user-supplied paths."""
    tid = title_id.strip().upper()
    dirs = ps3_dirs(storage_dir, tid)
    candidates: list[Path] = []
    if extra_paths:
        for p in extra_paths:
            pp = Path(p)
            if pp.is_file() and pp.suffix.lower() == ".pkg":
                candidates.append(pp)
            elif pp.is_dir():
                candidates.extend(sorted(pp.rglob("*.pkg")))

    for folder in (dirs["downloads_dir"], dirs["updates_dir"]):
        if folder.is_dir():
            candidates.extend(sorted(folder.glob("*.pkg")))

    seen: set[Path] = set()
    base_pkg: Path | None = None
    update_pkgs: list[Path] = []

    for cand in candidates:
        rp = cand.resolve()
        if rp in seen:
            continue
        seen.add(rp)
        try:
            meta = PkgArchive(rp).inspect_metadata()
        except PkgInstallError:
            continue
        if meta.title_id != tid or meta.is_dlc_only:
            continue
        if meta.has_eboot and not meta.target_app_ver and not _looks_like_update_filename(rp.name):
            if base_content_id and normalize_content_id(meta.content_id) != base_content_id:
                continue
            # Prefer the largest package with EBOOT when several base candidates exist.
            if base_pkg is None or rp.stat().st_size > base_pkg.stat().st_size:
                if base_pkg is not None:
                    update_pkgs.append(base_pkg)
                base_pkg = rp
            else:
                update_pkgs.append(rp)
        else:
            update_pkgs.append(rp)

    return base_pkg, update_pkgs


def install_ps3_dlc(
    storage_dir: str | Path,
    entry: PS3GameEntry | None = None,
    local_pkg: Path | None = None,
    cfg: dict | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_cb: Callable[[], bool] | None = None,
    log_cb: Callable[[str], None] | None = None,
) -> tuple[Path, Path | None, str]:
    """Obtain the PKG and install the DLC in its Content ID folder."""
    if entry and not entry.is_dlc:
        raise PkgInstallError("Select an entry from the DLC catalog.")
    selected_cid = normalize_content_id(entry.content_id) if entry else ""
    if local_pkg is None and entry and selected_cid and not entry.has_valid_url:
        downloaded = ps3_dirs(storage_dir, selected_cid[7:16])["dlc_downloads_dir"] / f"{selected_cid}.pkg"
        if downloaded.is_file():
            local_pkg = downloaded
    if local_pkg is not None:
        pkg_path = local_pkg
    elif entry:
        pkg_path, rap_path, warning = download_ps3_base_game(
            entry, storage_dir, cfg=cfg, progress_cb=progress_cb, cancel_cb=cancel_cb, log_cb=log_cb,
        )
    else:
        raise PkgInstallError("Select a DLC catalog entry or a local DLC PKG.")

    archive = PkgArchive(pkg_path)
    cid = normalize_content_id(archive.content_id)
    if not cid or (selected_cid and cid != selected_cid):
        raise PkgInstallError(f"The DLC package has a missing, invalid, or mismatched Content ID: {pkg_path.name}.")
    metadata = archive.inspect_metadata()
    if not selected_cid and not metadata.is_dlc_only:
        raise PkgInstallError(f"Could not identify {pkg_path.name} as DLC.")
    archive.verify_internal_footer_sha1()
    if local_pkg is not None:
        result, warning = resolve_rap_alongside_pkg(pkg_path, cid, storage_dir, entry, cfg, log_cb)
        rap_path = result.rap_path

    root = ps3_dirs(storage_dir, cid[7:16])["dlc_installed_dir"]
    root.mkdir(parents=True, exist_ok=True)
    final_dir = root / cid
    with tempfile.TemporaryDirectory(dir=root) as stage:
        stage_dir = Path(stage) / "conteudo"
        archive.extract_into(stage_dir, progress_cb=progress_cb, cancel_cb=cancel_cb, log_cb=log_cb)
        _publish_installation(stage_dir, final_dir, root / f"{cid}.old_backup")
    if log_cb:
        log_cb(f"DLC installed in {final_dir}.")
    return final_dir, rap_path, warning


def download_and_install_ps3_game(
    storage_dir: str | Path,
    entry: PS3GameEntry | None = None,
    title_id: str = "",
    local_base_pkg: str | Path | None = None,
    local_update_pkgs: list[str | Path] | None = None,
    query_online_updates: bool = True,
    cfg: dict | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_cb: Callable[[], bool] | None = None,
    log_cb: Callable[[str], None] | None = None,
) -> tuple[Path, str, Path | None, str]:
    """
    Download and install the base game and the required patches.
      1. Obtain the base PKG and its matching 16-byte RAP.
      2. Identify the available and required updates.
      3. Download or import the patch PKGs.
      4. Verify the Title ID and metadata of each package.
      5. Determine the installation order from the manifest and package metadata.
      6. Extract the base game.
      7. Extract and apply the required patches in order.
      8. Handle added and replaced files, PARAM.SFO, and SDAT.
      9. Verify the final installed version.
     10. Publish the installed game and retain the original PKGs.
    Return the installation path, version, RAP path if found, and any RAP warning.
    """
    log = log_cb or (lambda _m: None)

    # Resolve the initial Title ID.
    if entry and entry.is_dlc:
        raise PkgInstallError("Use DLC installation for this catalog entry.")
    tid = (entry.title_id if entry else title_id).strip().upper()
    selected_cid = normalize_content_id(entry.content_id) if entry else ""
    if local_base_pkg:
        base_meta_probe = PkgArchive(local_base_pkg).inspect_metadata()
        if tid and base_meta_probe.title_id != tid:
            raise PkgInstallError(
                f"The local base PKG has Title ID {base_meta_probe.title_id}. The selected game has Title ID {tid}."
            )
        if selected_cid and normalize_content_id(base_meta_probe.content_id) != selected_cid:
            raise PkgInstallError("The local base PKG has a different Content ID from the selected game.")
        tid = base_meta_probe.title_id

    if not tid:
        raise PkgInstallError("Select a game from the catalog or import a valid base-game PKG.")

    dirs = ps3_dirs(storage_dir, tid)

    # 1. Obtain or reuse the base PKG and its matching RAP.
    base_path: Path | None = Path(local_base_pkg) if local_base_pkg else None
    discovered_base, discovered_updates = discover_local_pkgs_for_title(
        tid, storage_dir, local_update_pkgs, base_content_id=selected_cid,
    )
    if base_path is None:
        base_path = discovered_base

    rap_path: Path | None = None
    rap_warning = ""

    if base_path is not None and base_path.is_file():
        log(f"[1/4] Using local base PKG: {base_path.name} ({format_size(base_path.stat().st_size)})")
        base_meta = PkgArchive(base_path).inspect_metadata()
        cid = base_meta.content_id or (entry.content_id if entry else "")
        rap_res, rap_warning = resolve_rap_alongside_pkg(
            pkg_path=base_path,
            content_id=cid,
            storage_dir=storage_dir,
            entry=entry,
            cfg=cfg,
            log_cb=log_cb,
        )
        rap_path = rap_res.rap_path
    else:
        if entry is None or not entry.has_valid_url:
            raise PkgInstallError(
                f"There is no local base PKG or catalog download link for {tid}. "
                "Import the local base PKG first."
            )
        log(f"[1/4] Downloading the base PKG for {entry.name} ({tid})...")
        base_path, rap_path, rap_warning = download_ps3_base_game(
            entry=entry,
            storage_dir=storage_dir,
            cfg=cfg,
            fetch_rap=True,
            progress_cb=progress_cb,
            cancel_cb=cancel_cb,
            log_cb=log_cb,
        )
        base_meta = PkgArchive(base_path).inspect_metadata()
        if selected_cid and normalize_content_id(base_meta.content_id) != selected_cid:
            raise PkgInstallError("The downloaded PKG has a different Content ID from the selected game.")

    base_ver = base_meta.effective_version

    # 2. Identify available and required updates.
    manifest_updates: list[PS3UpdatePackage] = []
    if query_online_updates:
        log(f"[2/4] Checking PSN for {tid} updates (base v{base_ver})...")
        manifest_updates = query_ps3_updates(tid)
        if manifest_updates:
            vers_str = ", ".join(f"v{u.version} ({u.size_formatted})" for u in manifest_updates)
            log(f"PSN manifest lists {len(manifest_updates)} updates [{vers_str}].")
        else:
            log(f"PSN lists no updates for {tid}.")

    # 3. Download or reuse the required update PKGs.
    update_paths_to_use: list[Path] = []
    local_by_sha1: dict[str, Path] = {}
    local_by_ver: dict[str, Path] = {}

    all_local_updates = list(discovered_updates)
    if local_update_pkgs:
        for p in local_update_pkgs:
            pp = Path(p)
            if pp.is_file() and pp.resolve() not in {x.resolve() for x in all_local_updates}:
                all_local_updates.append(pp)

    for lp in all_local_updates:
        try:
            m = PkgArchive(lp).inspect_metadata()
            if m.title_id == tid and not m.is_dlc_only:
                local_by_ver[m.effective_version] = lp
                for mu in manifest_updates:
                    ok, _ = verify_file_integrity(lp, expected_size=mu.size, expected_sha1=mu.sha1sum, allow_pkg_body_sha1=True)
                    if ok:
                        local_by_sha1[mu.sha1sum] = lp
        except PkgInstallError:
            continue

    if manifest_updates:
        required_manifest = [u for u in manifest_updates if version_tuple(u.version) > version_tuple(base_ver)]
        missing_to_download: list[PS3UpdatePackage] = []
        for req_upd in required_manifest:
            matched_local = local_by_sha1.get(req_upd.sha1sum)
            if matched_local is not None:
                log(f"[3/4] Reusing verified local update v{req_upd.version}: {matched_local.name}")
                update_paths_to_use.append(matched_local)
            else:
                missing_to_download.append(req_upd)

        if missing_to_download:
            log(f"[3/4] Downloading {len(missing_to_download)} required updates from PSN...")
            dl_paths = download_ps3_updates(
                updates=missing_to_download,
                storage_dir=storage_dir,
                progress_cb=progress_cb,
                cancel_cb=cancel_cb,
                log_cb=log_cb,
            )
            update_paths_to_use.extend(dl_paths)
        elif not required_manifest:
            log(f"[3/4] The base game is already at the latest version (v{base_ver}).")
    else:
        update_paths_to_use = list(local_by_ver.values())
        if update_paths_to_use:
            log(f"[3/4] Using {len(update_paths_to_use)} local update packages.")
        else:
            log("[3/4] No update packages required or selected.")

    # 4 a 10. Verify and install the base game and patches.
    log(f"[4/4] Starting extraction and installation in {dirs['installed_root']}...")
    final_dir, final_ver = extract_and_install_ps3_game(
        base_pkg_path=base_path,
        update_pkg_paths=update_paths_to_use,
        install_root_dir=dirs["installed_root"],
        manifest_updates=manifest_updates if manifest_updates else None,
        verify_footers=True,
        progress_cb=progress_cb,
        cancel_cb=cancel_cb,
        log_cb=log_cb,
    )

    return final_dir, final_ver, rap_path, rap_warning
