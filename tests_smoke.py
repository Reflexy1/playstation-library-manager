"""Smoke tests for the PS3 module and Tkinter interface."""
from __future__ import annotations

import shutil
import tempfile
import tkinter as tk
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from plm.config import load_config, resolve_app_path, resolve_ps3_catalog_path
from plm.crypto_ps3 import build_sfo_bytes, merge_sfo_bytes, parse_sfo_bytes
from plm.gui import PlayStationLibraryApp
from plm.ps3_catalog import (
    PS3GameEntry,
    filter_ps3_catalog,
    load_ps3_catalog,
    refresh_catalog_from_url,
    replace_catalog_from_file,
)
from plm.ps3_pkg import PkgArchive, PkgEntry, PkgInstallError, download_and_install_ps3_game, safe_pkg_target
from plm.ps3_updates import download_ps3_base_game, ps3_dirs, resolve_rap_alongside_pkg


def run_tests() -> None:
    cfg = load_config()

    # 1. Catalog and bundled RAP metadata
    ps3_path = resolve_app_path(cfg["ps3_catalog"])
    ps3_entries = load_ps3_catalog(ps3_path)
    assert len(ps3_entries) > 7000, "Expected more than 7,000 PS3 catalog entries"
    lbp = filter_ps3_catalog(ps3_entries, "NPUA80472")
    assert len(lbp) == 1 and lbp[0].title_id == "NPUA80472"

    # Check that the bundled TSV has no RAP data.
    assert all(e.rap_data is None for e in ps3_entries), "RAP data found in the bundled catalog."

    # 2. PARAM.SFO merging and safe package paths
    base_sfo = build_sfo_bytes({
        "TITLE_ID": (0x0204, "NPUA80472", 16),
        "CATEGORY": (0x0204, "HG", 4),
        "APP_VER": (0x0204, "01.00", 8),
    })
    patch_sfo = build_sfo_bytes({
        "TITLE_ID": (0x0204, "NPUA80472", 16),
        "CATEGORY": (0x0204, "GD", 4),
        "APP_VER": (0x0204, "01.30", 8),
    })
    merged = parse_sfo_bytes(merge_sfo_bytes(base_sfo, patch_sfo))
    assert merged["CATEGORY"] == "HG" and merged["APP_VER"] == "01.30"

    for unsafe in ("../escape.bin", "/abs.bin", "USRDIR\\win.bin", "USRDIR/CON.txt", "USRDIR/EBOOT.BIN."):
        try:
            safe_pkg_target(Path("dest"), unsafe)
            raise AssertionError(f"Expected an unsafe path to be rejected: {unsafe}")
        except PkgInstallError:
            pass

    tmp = Path(tempfile.mkdtemp(prefix="plm_smoke_"))
    try:
        src = tmp / "src"
        lib = tmp / "lib"
        src.mkdir()

        # Fresh installs use English paths and existing libraries still resolve their assets.
        assert ps3_dirs(lib, "NPUA80472")["licenses_dir"] == lib / "PS3/Licenses"
        legacy = tmp / "legacy"
        legacy_paths = {
            "licenses_dir": legacy / "PS3/Licencas",
            "installed_root": legacy / "PS3/Jogos Instalados",
            "dlc_installed_dir": legacy / "PS3/DLCs Instaladas/NPUA80472",
        }
        for path in legacy_paths.values():
            path.mkdir(parents=True, exist_ok=True)
        assert all(ps3_dirs(legacy, "NPUA80472")[key] == path for key, path in legacy_paths.items())
        legacy_catalog = legacy / "data/importados/PS3_GAMES.tsv"
        legacy_catalog.parent.mkdir(parents=True)
        legacy_catalog.touch()
        with patch("plm.config.app_root", return_value=legacy):
            assert resolve_ps3_catalog_path({}, "ps3_catalog") == legacy_catalog

        # The SDAT log should use the same resolved path as extraction.
        pkg = Mock(spec=PkgArchive)
        pkg.path = src / "patch.pkg"
        pkg.path.touch()
        payload = b"Test SDAT"
        pkg.entries.return_value = [PkgEntry("USRDIR/patch.sdat", 0, len(payload), 1, False)]
        pkg._decrypt_slice.return_value = payload
        logs: list[str] = []
        with patch("plm.ps3_pkg.decrypt_sdat_in_place", return_value=True):
            assert PkgArchive.extract_into(pkg, src / ".." / "installed", is_patch=True, log_cb=logs.append) == 1
        assert (tmp / "installed/USRDIR/patch.sdat").read_bytes() == payload
        assert any(line.endswith("USRDIR/patch.sdat") for line in logs)

        # 3. RAP lookup from local and remote sources
        import http.server
        import threading

        cid_test = "UP9000-NPUA80472_00-TESTLICENSE00001"
        fake_entry = PS3GameEntry(
            title_id="NPUA80472",
            region="US",
            name="Test Game",
            pkg_url="http://zeus.dl.playstation.net/test.pkg",
            rap_status="REQUIRED",
            content_id=cid_test,
            last_modified="",
            file_size=1024,
            sha256="",
        )
        pkg_folder = tmp / "pkg_dl"
        pkg_folder.mkdir()
        fake_pkg = pkg_folder / f"{cid_test}.pkg"
        fake_pkg.write_bytes(b"\x7fPKG" + b"\x00" * 100)

        # Local catalog with synthetic RAP data and an unused license link.
        rap_data = bytes(range(16))
        source_catalog = tmp / "original.tsv"
        imported_catalog = tmp / "imported.tsv"
        public_catalog = tmp / "public.tsv"
        source_catalog.write_text(
            "Title ID\tName\tPKG direct link\tRAP\tContent ID\tDownload .RAP file\n"
            + "".join(
                f"NPUA80472\t{name}\thttps://example.invalid/base.pkg\t{rap}\t{cid_test}\t"
                "https://example.invalid/license.rap\n"
                for name, rap in (("Valid", rap_data.hex().upper()), ("Empty", ""),
                                  ("Missing", " missing "), ("Invalid", "a" * 31))
            ),
            encoding="utf-8",
        )
        assert replace_catalog_from_file(source_catalog, imported_catalog) == 4
        assert source_catalog.read_bytes() == imported_catalog.read_bytes()
        entries = {entry.name: entry for entry in load_ps3_catalog(imported_catalog)}
        replace_catalog_from_file(imported_catalog, public_catalog, keep_rap=False)
        public_text = public_catalog.read_text(encoding="utf-8")
        assert rap_data.hex() not in public_text.lower() and "license.rap" not in public_text
        with patch("plm.ps3_catalog.fetch_bytes", return_value=public_catalog.read_bytes()):
            refresh_catalog_from_url("https://example.invalid/catalog.tsv", imported_catalog)
        refreshed = {entry.name: entry for entry in load_ps3_catalog(imported_catalog)}
        assert refreshed["Valid"].rap_data == rap_data and refreshed["Valid"].rap_link == entries["Valid"].rap_link
        for label in ("Empty", "Missing", "Invalid"):
            result, warning = resolve_rap_alongside_pkg(fake_pkg, cid_test, lib, entries[label], cfg=cfg)
            assert not result.found and warning

        def fake_download(*, dest_path, **_kwargs):
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            return Path(shutil.copyfile(fake_pkg, dest_path))

        entry = entries["Valid"]
        with patch("plm.ps3_updates.download_file", side_effect=fake_download):
            pkg, rap, warning = download_ps3_base_game(entry, tmp / "catalog_download", cfg=cfg)
        assert not warning and rap == pkg.with_suffix(".rap") and rap.read_bytes() == rap_data

        mismatch = replace(entry, content_id="../invalid")
        result, warning = resolve_rap_alongside_pkg(fake_pkg, mismatch.content_id, lib, mismatch, cfg=cfg)
        assert not result.found and warning

        metadata = SimpleNamespace(title_id=entry.title_id, content_id=cid_test, effective_version="01.00")
        with patch("plm.ps3_pkg.PkgArchive") as archive, patch("plm.ps3_pkg.extract_and_install_ps3_game") as install:
            archive.return_value.inspect_metadata.return_value = metadata
            install.return_value = (tmp / "installed", "01.00")
            _, _, rap, warning = download_and_install_ps3_game(
                tmp / "catalog_install", entry=entry, local_base_pkg=fake_pkg, query_online_updates=False, cfg=cfg,
            )
        assert not warning and rap == fake_pkg.with_suffix(".rap") and rap.read_bytes() == rap_data
        rap.unlink()

        # 4a. A missing RAP generates a warning.
        logs_a: list[str] = []
        res_a, warn_a = resolve_rap_alongside_pkg(
            pkg_path=fake_pkg, content_id=cid_test, storage_dir=lib, entry=fake_entry,
            cfg={"rap_local_dir": "", "rap_remote_source": "", "rap_gdrive_token": ""},
            log_cb=logs_a.append,
        )
        assert not res_a.found and warn_a and any("WARNING:" in ln for ln in logs_a)

        # 4b. A local repository supplies a verified 16-byte RAP alongside the PKG.
        rap_repo_local = tmp / "local_raps"
        rap_repo_local.mkdir()
        (rap_repo_local / f"{cid_test}.rap").write_bytes(bytes(range(16)))
        logs_b: list[str] = []
        res_b, warn_b = resolve_rap_alongside_pkg(
            pkg_path=fake_pkg, content_id=cid_test, storage_dir=lib, entry=fake_entry,
            cfg={"rap_local_dir": str(rap_repo_local), "rap_remote_source": "", "rap_gdrive_token": ""},
            log_cb=logs_b.append,
        )
        assert res_b.found and not warn_b
        assert res_b.rap_path == pkg_folder / f"{cid_test}.rap"
        assert res_b.rap_path.stat().st_size == 16
        assert any("SUCCESS:" in ln for ln in logs_b)

        # 4c. A remote ZIP supplies RAP files of the correct size.
        cid_rem = "UP9000-NPUA80472_00-TESTREMOTE000002"
        cid_bad = "UP9000-NPUA80472_00-TESTBADSIZE00003"
        serve_dir = tmp / "remote_srv"
        serve_dir.mkdir()
        rem_zip = serve_dir / "licenses.zip"
        with zipfile.ZipFile(rem_zip, "w") as zf:
            zf.writestr(f"raps/{cid_rem}.rap", b"\xAA" * 16)
            zf.writestr(f"raps/{cid_bad}.rap", b"\xBB" * 15)  # Deliberately invalid 15-byte RAP.

        class _QuietHandler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *a, **kw):
                super().__init__(*a, directory=str(serve_dir), **kw)
            def log_message(self, *_a):
                pass

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
        port = httpd.server_address[1]
        t_srv = threading.Thread(target=httpd.serve_forever, daemon=True)
        t_srv.start()
        try:
            pkg_folder2 = tmp / "pkg_dl2"
            pkg_folder2.mkdir()
            fake_pkg2 = pkg_folder2 / f"{cid_rem}.pkg"
            fake_pkg2.write_bytes(b"\x7fPKG" + b"\x00" * 100)
            rem_cfg = {"rap_local_dir": "", "rap_remote_source": f"http://127.0.0.1:{port}/licenses.zip", "rap_gdrive_token": ""}

            res_c, warn_c = resolve_rap_alongside_pkg(
                pkg_path=fake_pkg2, content_id=cid_rem, storage_dir=tmp / "lib2", entry=fake_entry, cfg=rem_cfg
            )
            assert res_c.found and not warn_c and res_c.rap_path == pkg_folder2 / f"{cid_rem}.rap"
            assert res_c.rap_path.stat().st_size == 16

            # Reject a RAP with the wrong size and report the error.
            res_bad, warn_bad = resolve_rap_alongside_pkg(
                pkg_path=fake_pkg2, content_id=cid_bad, storage_dir=tmp / "lib3", entry=fake_entry, cfg=rem_cfg
            )
            assert not res_bad.found and warn_bad and "15 bytes" in warn_bad
        finally:
            httpd.shutdown()
            httpd.server_close()

        # 5. Tkinter startup
        root = tk.Tk()
        app = PlayStationLibraryApp(root)
        root.update_idletasks()
        root.update()
        assert len(app.ps3_catalog) > 7000
        root.destroy()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("All smoke tests passed.")


if __name__ == "__main__":
    run_tests()
