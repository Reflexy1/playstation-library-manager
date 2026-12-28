"""Test the portable ZIP using local catalogs and synthetic PKGs."""
from __future__ import annotations

import csv
import functools
import hashlib
import http.server
import io
import struct
import subprocess
import sys
import tempfile
import threading
import zipfile
from pathlib import Path

from build_portable import APP_NAME, ZIP_NAME
from plm.crypto_ps3 import build_sfo_bytes, pkg_debug_at
from plm.ps3_pkg import PKG_MAGIC, PkgArchive
from plm.rap_repo import normalize_content_id, parse_rap_hex

LBP_CONTENT_ID = "UP9000-NPUA80472_00-GLITTLEBIG000001"


def make_test_pkg(content_id: str, *, dlc: bool) -> bytes:
    files = {"data.txt": b"Synthetic test content for PLM"}
    if not dlc:
        files["PARAM.SFO"] = build_sfo_bytes({
            "TITLE_ID": (0x0204, content_id[7:16], 16),
            "CATEGORY": (0x0204, "HG", 4),
            "APP_VER": (0x0204, "01.00", 8),
        })
        files["USRDIR/EBOOT.BIN"] = b"Synthetic test file"

    table = bytearray()
    data = bytearray()
    offset = len(files) * 0x20
    for name, payload in files.items():
        encoded = name.encode("ascii")
        name_offset = offset + len(data)
        data.extend(encoded)
        data_offset = offset + len(data)
        data.extend(payload)
        table.extend(struct.pack(">IIQQII", name_offset, len(encoded), data_offset, len(payload), 1, 0))

    body = bytes(table + data)
    body += b"\x00" * (-len(body) % 16)
    header_size = 0xC0
    header = PkgArchive.HEADER_STRUCT.pack(
        PKG_MAGIC, 0, 1, 0, 0, 0, len(files), header_size + len(body) + 0x20, header_size,
        len(body), content_id.encode("ascii"),
    ).ljust(header_size, b"\x00")
    prefix = header + pkg_debug_at(b"\x00" * 16, 0, body)
    return prefix + hashlib.sha1(prefix).digest() + b"\x00" * 12


def prepare_fixture(source: Path, folder: Path, url: str, *, dlc: bool) -> Path:
    name = "PS3_DLCS" if dlc else "PS3_GAMES"
    with source.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f, delimiter="\t")
        row = next(row for row in reader if normalize_content_id(row["Content ID"])
                   and parse_rap_hex(row["RAP"].strip()) is not None
                   and (dlc or row["Content ID"] == LBP_CONTENT_ID))
        fields = reader.fieldnames
    pkg = make_test_pkg(row["Content ID"], dlc=dlc)
    pkg_name = f"{name}.pkg"
    (folder / pkg_name).write_bytes(pkg)
    row.update({"PKG direct link": f"{url}/{pkg_name}", "File Size": str(len(pkg)),
                "SHA256": hashlib.sha256(pkg).hexdigest()})
    fixture = folder / f"{name}-test.tsv"
    with fixture.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fields, delimiter="\t")
        writer.writeheader()
        writer.writerow(row)
    return fixture


class LocalFixtureHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


def test_portable(games: Path, dlcs: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="plm_portable_test_") as temp:
        root = Path(temp)
        with zipfile.ZipFile(Path("dist") / ZIP_NAME) as package:
            assert package.testzip() is None
            assert all(Path(name).suffix.lower() not in {".rap", ".pkg"} for name in package.namelist())
            for name in package.namelist():
                if Path(name).name in ("PS3_GAMES.tsv", "PS3_DLCS.tsv"):
                    with io.TextIOWrapper(package.open(name), encoding="utf-8-sig") as catalog:
                        for row in csv.DictReader(catalog, delimiter="\t"):
                            assert parse_rap_hex(row["RAP"].strip()) is None and not row["Download .RAP file"]
            package.extractall(root)

        fixtures = root / "fixtures"
        fixtures.mkdir()
        handler = functools.partial(LocalFixtureHandler, directory=str(fixtures))
        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            origin = f"http://127.0.0.1:{server.server_port}"
            game_fixture = prepare_fixture(games, fixtures, origin, dlc=False)
            dlc_fixture = prepare_fixture(dlcs, fixtures, origin, dlc=True)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                exe = root / APP_NAME / f"{APP_NAME}.exe"
                startup = subprocess.STARTUPINFO()
                startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                subprocess.run([exe, "--self-test", games, dlcs, game_fixture, dlc_fixture],
                               cwd=exe.parent, startupinfo=startup, check=True, timeout=60)
            finally:
                server.shutdown()
    print("Portable ZIP verified. Game and DLC download, installation, and local extraction passed.")


if __name__ == "__main__":
    test_portable(*(Path(arg).resolve() for arg in sys.argv[1:]))
