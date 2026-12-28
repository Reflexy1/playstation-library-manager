"""HTTP downloads with TLS validation, resume support, and integrity checks."""
from __future__ import annotations

import hashlib
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from .config import free_disk_bytes, format_size

USER_AGENT = "PlayStationLibraryManager/1.0"
CHUNK_SIZE = 1 << 20  # 1 MB

# Sony's public root CA for the PS3 update server (*.ww.np.dl.playstation.net)
SCEI_DNAS_ROOT_05_PEM = """-----BEGIN CERTIFICATE-----
MIID0jCCArqgAwIBAgIBADANBgkqhkiG9w0BAQUFADBUMQswCQYDVQQGEwJKUDEp
MCcGA1UEChMgU29ueSBDb21wdXRlciBFbnRlcnRhaW5tZW50IEluYy4xGjAYBgNV
BAMTEVNDRUkgRE5BUyBSb290IDA1MB4XDTA0MDcxMjA5MDExOVoXDTM3MTIwNjA5
MDExOVowVDELMAkGA1UEBhMCSlAxKTAnBgNVBAoTIFNvbnkgQ29tcHV0ZXIgRW50
ZXJ0YWlubWVudCBJbmMuMRowGAYDVQQDExFTQ0VJIEROQVMgUm9vdCAwNTCCASIw
DQYJKoZIhvcNAQEBBQADggEPADCCAQoCggEBANmPeza8PwCqlI7esOGIkoSESnIN
g72ZD3Ut63jy7SdothPIvGBqVZWYkIpqJYJd1I4Nh//IpXQCQL0PnJLrh9BBeowq
Muf5NNq3Us80Ihiu9CvNEAEO18g3OFV1TYdSwQ5zUsk33OUeI7h4aBPDVcZXYeHt
dbPLqe4K8igian5prrAD5S6h28t8aAm+qMWRo+bW25B/841XwDGBP7/IxZv8Yoio
rCo80CVYe6lGoU08eeqQiaHI5zAF281DWZSoVfLjJUEWmEnxqr8aOhszRGePi+Ei
7UQjHDuZX9rLhDI1zAND+BA259tn/iwOqVXe20OccJllHJcG4Ecmd98f5qMCAwEA
AaOBrjCBqzAdBgNVHQ4EFgQUxlahM1tPzoN3YgVEhm0gV7Wv2twwfAYDVR0jBHUw
c4AUxlahM1tPzoN3YgVEhm0gV7Wv2tyhWKRWMFQxCzAJBgNVBAYTAkpQMSkwJwYD
VQQKEyBTb255IENvbXB1dGVyIEVudGVydGFpbm1lbnQgSW5jLjEaMBgGA1UEAxMR
U0NFSSBETkFTIFJvb3QgMDWCAQAwDAYDVR0TBAUwAwEB/zANBgkqhkiG9w0BAQUF
AAOCAQEACZPihjwXA27wJ03tEKcHAeFLi8aBw2ysH4GwuH1dWb3UpuznWOB0iQT1
wQocnEFYCJx5XFEnj4aLWpSHLEq/sSO+my+aPoTEsy20ajF+YLYZm0bZxH50CJYh
rkET4C2aC0XvhGp9k1JQ1o0W6+cFT5LTlXapsq8Btt31t+XDPX7RqGV4WGekt3hM
T7xRc7JWXdAQijIrbYi8mtbM07KEGnPU6IT8C47+0mSurpwLOoWL1tPgo6ePpLNi
c4quUMgh9RXVjeTyXOMmyYdeUm2gt7qErvQONli+6Epmhm0A2khpIMHSpQjTE8gV
rZp42a6+zg1iYy2vFBOmiQ17GRUl0A==
-----END CERTIFICATE-----"""


class DownloadError(Exception):
    """Download or integrity check failure."""


def _ssl_context_for_url(url: str) -> ssl.SSLContext | None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() != "https":
        return None
    host = (parsed.hostname or "").lower()
    if host.endswith(".np.dl.playstation.net"):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.check_hostname = True
        ctx.load_verify_locations(cadata=SCEI_DNAS_ROOT_05_PEM)
        try:
            ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
        except ssl.SSLError:
            pass
        return ctx
    ctx = ssl.create_default_context()
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    return ctx


def fetch_bytes(url: str, timeout: int = 20, max_bytes: int = 32 << 20) -> bytes:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        raise DownloadError(f"Unsupported protocol: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    ctx = _ssl_context_for_url(url)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise DownloadError("The server response exceeded the size limit.")
            return data
    except urllib.error.HTTPError as e:
        raise DownloadError(f"HTTP {e.code} for {url}") from None
    except (urllib.error.URLError, ssl.SSLError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise DownloadError(f"Network or TLS error for {url}: {reason}") from None


def compute_hashes(path: str | Path, algorithms: tuple[str, ...] = ("sha256",)) -> dict[str, str]:
    hashers = {}
    for algorithm in algorithms:
        name = algorithm.lower()
        if name in ("sha1", "sha256"):
            hashers[name] = hashlib.new(name)
    with open(path, "rb") as f:
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            for hasher in hashers.values():
                hasher.update(chunk)
    return {name: hasher.hexdigest() for name, hasher in hashers.items()}


def verify_file_integrity(
    path: str | Path,
    expected_size: int = 0,
    expected_sha256: str = "",
    expected_sha1: str = "",
    allow_pkg_body_sha1: bool = False,
) -> tuple[bool, str]:
    """Check size and hashes. If enabled, accept the SHA-1 of the PKG body without its 0x20-byte footer."""
    p = Path(path)
    if not p.is_file():
        return False, "File not found."
    actual_size = p.stat().st_size
    if expected_size > 0 and actual_size != expected_size:
        return False, f"Incorrect size ({actual_size} bytes, expected {expected_size} bytes)."

    algs = []
    if expected_sha256:
        algs.append("sha256")
    if expected_sha1:
        algs.append("sha1")
    if not algs:
        return True, "File size verified."

    hashes = compute_hashes(p, tuple(algs))
    if expected_sha256 and hashes["sha256"] != expected_sha256.strip().lower():
        return False, f"SHA-256 mismatch (got {hashes['sha256'][:16]}..., expected {expected_sha256[:16]}...)."
    if expected_sha1:
        want = expected_sha1.strip().lower()
        if hashes["sha1"] != want:
            if allow_pkg_body_sha1 and actual_size > 0x20:
                body_sha1 = _pkg_body_and_footer_sha1(p)[0]
                if body_sha1 == want:
                    return True, "Size and PKG body SHA-1 verified."
            return False, f"SHA-1 mismatch (got {hashes['sha1'][:16]}..., expected {want[:16]}...)."
    return True, "File integrity verified."


def _pkg_body_and_footer_sha1(path: Path) -> tuple[str, str]:
    size = path.stat().st_size
    cut = max(0, size - 0x20)
    h = hashlib.sha1()
    done = 0
    with open(path, "rb") as f:
        while done < cut:
            b = f.read(min(CHUNK_SIZE, cut - done))
            if not b:
                break
            h.update(b)
            done += len(b)
        f.seek(cut)
        footer = f.read(0x20)
    return h.hexdigest().lower(), footer[:20].hex().lower()


def download_file(
    url: str,
    dest_path: str | Path,
    expected_size: int = 0,
    expected_sha256: str = "",
    expected_sha1: str = "",
    allow_pkg_body_sha1: bool = False,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_cb: Callable[[], bool] | None = None,
    log_cb: Callable[[str], None] | None = None,
    timeout: int = 30,
) -> Path:
    """Download a file with reuse, resume, TLS validation, and integrity checks."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        raise DownloadError(f"Invalid or unsupported URL: {url}")

    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)

    # Reuse a valid existing file.
    if dest.is_file():
        ok, msg = verify_file_integrity(
            dest, expected_size, expected_sha256, expected_sha1, allow_pkg_body_sha1=allow_pkg_body_sha1,
        )
        if ok and dest.stat().st_size > 0:
            if log_cb:
                log_cb(f"Reusing existing download: {dest.name} ({msg})")
            if progress_cb:
                sz = dest.stat().st_size
                progress_cb(sz, sz)
            return dest
        if log_cb:
            log_cb(f"Existing file failed verification ({msg}). Downloading {dest.name} again.")
        dest.unlink(missing_ok=True)

    part = dest.with_name(dest.name + ".part")
    have = part.stat().st_size if part.is_file() else 0
    if expected_size > 0 and have > expected_size:
        part.unlink(missing_ok=True)
        have = 0

    need_bytes = max(0, (expected_size - have) if expected_size > 0 else (64 << 20))
    free = free_disk_bytes(dest.parent)
    if free < need_bytes + (32 << 20):
        raise DownloadError(
            f"Not enough disk space in {dest.parent}. {format_size(free)} free, about {format_size(need_bytes)} required."
        )

    headers = {"User-Agent": USER_AGENT}
    if have > 0:
        headers["Range"] = f"bytes={have}-"

    req = urllib.request.Request(url, headers=headers)
    ctx = _ssl_context_for_url(url)

    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            status = getattr(resp, "status", None) or getattr(resp, "code", 200)
            if have > 0 and status != 206:
                have = 0
            cl = resp.headers.get("Content-Length")
            total = expected_size
            if total <= 0 and cl and cl.isdigit():
                total = have + int(cl)

            mode = "ab" if have > 0 else "wb"
            got = have
            if have > 0 and log_cb:
                log_cb(f"Resuming download of {dest.name} at {format_size(have)}...")

            with open(part, mode) as f:
                while True:
                    if cancel_cb and cancel_cb():
                        raise DownloadError("Download canceled.")
                    chunk = resp.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    got += len(chunk)
                    if expected_size > 0 and got > expected_size:
                        part.unlink(missing_ok=True)
                        raise DownloadError(
                            f"The server sent {got} bytes for {dest.name}, exceeding the expected {expected_size} bytes."
                        )
                    f.write(chunk)
                    if progress_cb:
                        progress_cb(got, total if total > 0 else got)
                f.flush()
                os.fsync(f.fileno())
    except urllib.error.HTTPError as e:
        raise DownloadError(f"HTTP {e.code} while downloading {dest.name}") from None
    except (urllib.error.URLError, ssl.SSLError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise DownloadError(f"Failed to download {dest.name}: {reason}") from None

    if expected_size > 0 and got != expected_size:
        raise DownloadError(
            f"Incomplete download of {dest.name} ({got} of {expected_size} bytes). Try again to resume."
        )

    ok, msg = verify_file_integrity(
        part, expected_size, expected_sha256, expected_sha1, allow_pkg_body_sha1=allow_pkg_body_sha1,
    )
    if not ok:
        part.unlink(missing_ok=True)
        raise DownloadError(f"Verification failed for {dest.name}: {msg}")

    os.replace(part, dest)
    return dest
