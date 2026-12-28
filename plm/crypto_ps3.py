"""PS3 binary utilities for AES, PARAM.SFO, and SDATA."""
from __future__ import annotations

import ctypes
import hashlib
import os
import struct
import sys
import zlib
from array import array
from ctypes import wintypes
from pathlib import Path

PS3_GPKG_KEY = bytes.fromhex("2E7B71D7C9C9A14EA3221F188828B8F8")
PSP_PKG_KEY = bytes.fromhex("07F2C68290B50D2C33818D709B60E62B")
SDAT_KEY = bytes.fromhex("0D655EF8E674A98AB8505CFA7D012933")
EDAT_KEY_0 = bytes.fromhex("BE959CA8308DEFA2E5E180C63712A9AE")

F_SDATA_COMPRESSED = 0x00000001
F_SDATA_ENC_KEY = 0x00000008
F_SDATA_META_BLOCK = 0x00000020
F_SDATA_FLAG = 0x01000000


class CryptoPS3Error(Exception):
    """Cryptographic operation or PS3 binary format error."""


# --------------------------------------------------------------------------- AES-128 ECB (Windows BCrypt + Fallback)
class _WinBCryptAES:
    """AES-ECB backed by the Windows bcrypt.dll."""

    _dll = None

    @classmethod
    def _load_dll(cls):
        if cls._dll is not None:
            return cls._dll
        dll = ctypes.WinDLL("bcrypt")
        dll.BCryptOpenAlgorithmProvider.argtypes = [
            ctypes.POINTER(wintypes.HANDLE), wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.ULONG
        ]
        dll.BCryptOpenAlgorithmProvider.restype = ctypes.c_long
        dll.BCryptSetProperty.argtypes = [
            wintypes.HANDLE, wintypes.LPCWSTR, ctypes.c_void_p, wintypes.ULONG, wintypes.ULONG
        ]
        dll.BCryptSetProperty.restype = ctypes.c_long
        dll.BCryptGenerateSymmetricKey.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(wintypes.HANDLE), ctypes.c_void_p, wintypes.ULONG,
            ctypes.c_char_p, wintypes.ULONG, wintypes.ULONG
        ]
        dll.BCryptGenerateSymmetricKey.restype = ctypes.c_long
        for fn_name in ("BCryptEncrypt", "BCryptDecrypt"):
            fn = getattr(dll, fn_name)
            fn.argtypes = [
                wintypes.HANDLE, ctypes.c_char_p, wintypes.ULONG, ctypes.c_void_p,
                ctypes.c_void_p, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG,
                ctypes.POINTER(wintypes.ULONG), wintypes.ULONG
            ]
            fn.restype = ctypes.c_long
        dll.BCryptDestroyKey.argtypes = [wintypes.HANDLE]
        dll.BCryptDestroyKey.restype = ctypes.c_long
        dll.BCryptCloseAlgorithmProvider.argtypes = [wintypes.HANDLE, wintypes.ULONG]
        dll.BCryptCloseAlgorithmProvider.restype = ctypes.c_long
        cls._dll = dll
        return dll

    def __init__(self, key: bytes):
        self.dll = self._load_dll()
        self.alg = wintypes.HANDLE()
        self.key = wintypes.HANDLE()
        if self.dll.BCryptOpenAlgorithmProvider(ctypes.byref(self.alg), "AES", None, 0) != 0:
            raise OSError("BCryptOpenAlgorithmProvider failed")
        mode = ctypes.create_unicode_buffer("ChainingModeECB")
        if self.dll.BCryptSetProperty(self.alg, "ChainingMode", mode, ctypes.sizeof(mode), 0) != 0:
            raise OSError("BCryptSetProperty failed to set ECB mode")
        kb = bytes(key)
        if self.dll.BCryptGenerateSymmetricKey(self.alg, ctypes.byref(self.key), None, 0, kb, len(kb), 0) != 0:
            raise OSError("BCryptGenerateSymmetricKey failed")

    def __del__(self):
        try:
            if getattr(self, "key", None) and self.key.value:
                self.dll.BCryptDestroyKey(self.key)
            if getattr(self, "alg", None) and self.alg.value:
                self.dll.BCryptCloseAlgorithmProvider(self.alg, 0)
        except Exception:
            pass

    def encrypt(self, data: bytes) -> bytes:
        if not data:
            return b""
        n = len(data)
        out = ctypes.create_string_buffer(n)
        res_len = wintypes.ULONG(0)
        if self.dll.BCryptEncrypt(self.key, data, n, None, None, 0, out, n, ctypes.byref(res_len), 0) != 0:
            raise OSError("BCryptEncrypt failed")
        return out.raw[:res_len.value]

    def decrypt(self, data: bytes) -> bytes:
        if not data:
            return b""
        n = len(data)
        out = ctypes.create_string_buffer(n)
        res_len = wintypes.ULONG(0)
        if self.dll.BCryptDecrypt(self.key, data, n, None, None, 0, out, n, ctypes.byref(res_len), 0) != 0:
            raise OSError("BCryptDecrypt failed")
        return out.raw[:res_len.value]


class _PurePyAES:
    """Pure Python fallback for systems without Windows BCrypt."""

    _SBOX: list[int] = []
    _INV_SBOX: list[int] = []

    @classmethod
    def _init_tables(cls):
        if cls._SBOX:
            return
        sbox = [0] * 256
        p = q = 1
        while True:
            p = (p ^ (p << 1) ^ (0x1B if p & 0x80 else 0)) & 0xFF
            q ^= q << 1
            q ^= q << 2
            q ^= q << 4
            q &= 0xFF
            if q & 0x80:
                q ^= 0x09
            x = q ^ ((q << 1) | (q >> 7)) ^ ((q << 2) | (q >> 6)) ^ ((q << 3) | (q >> 5)) ^ ((q << 4) | (q >> 4))
            sbox[p] = (x ^ 0x63) & 0xFF
            if p == 1:
                break
        sbox[0] = 0x63
        inv = [0] * 256
        for i, v in enumerate(sbox):
            inv[v] = i
        cls._SBOX = sbox
        cls._INV_SBOX = inv

    @staticmethod
    def _xt(a: int) -> int:
        return ((a << 1) ^ 0x1B) & 0xFF if a & 0x80 else (a << 1)

    @classmethod
    def _mul(cls, a: int, b: int) -> int:
        r = 0
        while b:
            if b & 1:
                r ^= a
            a = cls._xt(a)
            b >>= 1
        return r

    def __init__(self, key: bytes):
        self._init_tables()
        self.rounds = {16: 10, 24: 12, 32: 14}[len(key)]
        nk = len(key) // 4
        w = [list(key[4 * i:4 * i + 4]) for i in range(nk)]
        rcon = 1
        for i in range(nk, 4 * (self.rounds + 1)):
            t = list(w[i - 1])
            if i % nk == 0:
                t = [self._SBOX[b] for b in (t[1:] + t[:1])]
                t[0] ^= rcon
                rcon = self._xt(rcon)
            elif nk > 6 and i % nk == 4:
                t = [self._SBOX[b] for b in t]
            w.append([a ^ b for a, b in zip(w[i - nk], t)])
        self.rk = [sum((w[4 * r + c] for c in range(4)), []) for r in range(self.rounds + 1)]
        self.m2 = [self._xt(i) for i in range(256)]
        self.m3 = [self._xt(i) ^ i for i in range(256)]
        self.m9 = [self._mul(i, 9) for i in range(256)]
        self.m11 = [self._mul(i, 11) for i in range(256)]
        self.m13 = [self._mul(i, 13) for i in range(256)]
        self.m14 = [self._mul(i, 14) for i in range(256)]

    def _enc_blk(self, blk: bytes) -> bytes:
        s = [a ^ b for a, b in zip(blk, self.rk[0])]
        sb, m2, m3 = self._SBOX, self.m2, self.m3
        for r in range(1, self.rounds + 1):
            s = [sb[b] for b in s]
            s = [s[0], s[5], s[10], s[15], s[4], s[9], s[14], s[3], s[8], s[13], s[2], s[7], s[12], s[1], s[6], s[11]]
            if r != self.rounds:
                n = []
                for c in range(0, 16, 4):
                    a0, a1, a2, a3 = s[c:c + 4]
                    n += [
                        m2[a0] ^ m3[a1] ^ a2 ^ a3,
                        a0 ^ m2[a1] ^ m3[a2] ^ a3,
                        a0 ^ a1 ^ m2[a2] ^ m3[a3],
                        m3[a0] ^ a1 ^ a2 ^ m2[a3],
                    ]
                s = n
            s = [a ^ b for a, b in zip(s, self.rk[r])]
        return bytes(s)

    def _dec_blk(self, blk: bytes) -> bytes:
        s = [a ^ b for a, b in zip(blk, self.rk[self.rounds])]
        ib = self._INV_SBOX
        for r in range(self.rounds - 1, -1, -1):
            s = [s[0], s[13], s[10], s[7], s[4], s[1], s[14], s[11], s[8], s[5], s[2], s[15], s[12], s[9], s[6], s[3]]
            s = [ib[b] for b in s]
            s = [a ^ b for a, b in zip(s, self.rk[r])]
            if r:
                n = []
                for c in range(0, 16, 4):
                    a0, a1, a2, a3 = s[c:c + 4]
                    n += [
                        self.m14[a0] ^ self.m11[a1] ^ self.m13[a2] ^ self.m9[a3],
                        self.m9[a0] ^ self.m14[a1] ^ self.m11[a2] ^ self.m13[a3],
                        self.m13[a0] ^ self.m9[a1] ^ self.m14[a2] ^ self.m11[a3],
                        self.m11[a0] ^ self.m13[a1] ^ self.m9[a2] ^ self.m14[a3],
                    ]
                s = n
        return bytes(s)

    def encrypt(self, data: bytes) -> bytes:
        return b"".join(self._enc_blk(data[i:i + 16]) for i in range(0, len(data), 16))

    def decrypt(self, data: bytes) -> bytes:
        return b"".join(self._dec_blk(data[i:i + 16]) for i in range(0, len(data), 16))


_AES_CACHE: dict[bytes, _WinBCryptAES | _PurePyAES] = {}


def get_aes_ecb(key: bytes) -> _WinBCryptAES | _PurePyAES:
    cipher = _AES_CACHE.get(key)
    if cipher is not None:
        return cipher
    try:
        cipher = _WinBCryptAES(key)
    except Exception:
        cipher = _PurePyAES(key)
    _AES_CACHE[key] = cipher
    return cipher


def xor_bytes(a: bytes, b: bytes) -> bytes:
    n = len(a)
    if not n:
        return b""
    return (int.from_bytes(a, "big") ^ int.from_bytes(b[:n], "big")).to_bytes(n, "big")


def aes_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    if not data:
        return b""
    if len(data) % 16 != 0:
        raise CryptoPS3Error("AES-CBC input is not a multiple of 16 bytes.")
    dec = get_aes_ecb(key).decrypt(data)
    return xor_bytes(dec, bytes(iv) + data[:-16])


def aes_ctr_at(key: bytes, riv: bytes, aligned_offset: int, raw_data: bytes) -> bytes:
    """Apply AES-128-CTR at a 16-byte aligned offset."""
    if aligned_offset % 16 != 0:
        raise CryptoPS3Error("Unaligned AES-CTR offset.")
    n = len(raw_data)
    if not n:
        return b""
    blocks = (n + 15) // 16
    start = (int.from_bytes(riv, "big") + (aligned_offset // 16)) & ((1 << 128) - 1)
    hi = (start >> 64) & ((1 << 64) - 1)
    lo = start & ((1 << 64) - 1)

    cipher = get_aes_ecb(key)
    ks = bytearray()
    done = 0
    while done < blocks:
        step = min(blocks - done, (1 << 64) - lo)
        arr = array("Q", bytes(16 * step))
        arr[0::2] = array("Q", [hi]) * step
        arr[1::2] = array("Q", range(lo, lo + step))
        if sys.byteorder == "little":
            arr.byteswap()
        ks.extend(cipher.encrypt(arr.tobytes()))
        done += step
        hi = (hi + 1) & ((1 << 64) - 1)
        lo = 0

    return xor_bytes(raw_data, bytes(ks[:n]))


def pkg_debug_at(qa_digest16: bytes, aligned_offset: int, raw_data: bytes) -> bytes:
    """Apply the stream used by debug PKGs at the given offset."""
    if aligned_offset % 16 != 0:
        raise CryptoPS3Error("Unaligned debug PKG offset.")
    n = len(raw_data)
    if not n:
        return b""
    blocks = (n + 15) // 16
    first = aligned_offset // 16
    prefix = qa_digest16[0:8] * 2 + qa_digest16[8:16] * 2 + bytes(0x18)
    ks = b"".join(hashlib.sha1(prefix + struct.pack(">Q", (first + i) & 0xFFFFFFFFFFFFFFFF)).digest()[:16] for i in range(blocks))
    return xor_bytes(raw_data, ks[:n])


# --------------------------------------------------------------------------- PARAM.SFO (Parsing and Merging)
def parse_sfo_entries(data: bytes) -> dict[str, tuple[int, str | int | bytes, int]]:
    """Return PARAM.SFO entries as key, format, value, and maximum length."""
    if len(data) < 20 or data[:4] != b"\x00PSF":
        raise CryptoPS3Error("Missing or invalid PARAM.SFO signature (\\0PSF).")
    try:
        _ver, key_start, data_start, count = struct.unpack_from("<IIII", data, 4)
        entries: dict[str, tuple[int, str | int | bytes, int]] = {}
        for i in range(count):
            key_off, fmt, length, max_len, data_off = struct.unpack_from("<HHIII", data, 20 + 16 * i)
            k0 = key_start + key_off
            k_end = data.index(b"\x00", k0)
            key = data[k0:k_end].decode("ascii", errors="replace")
            raw = data[data_start + data_off:data_start + data_off + length]
            if fmt == 0x0404:
                val: str | int | bytes = struct.unpack("<I", raw[:4])[0] if len(raw) >= 4 else 0
            elif fmt == 0x0204:
                val = raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
            else:
                val = bytes(raw)
            entries[key] = (fmt, val, max_len)
        return entries
    except (struct.error, ValueError) as e:
        raise CryptoPS3Error(f"Corrupt or truncated PARAM.SFO: {e}") from None


def parse_sfo_bytes(data: bytes) -> dict[str, str | int]:
    entries = parse_sfo_entries(data)
    out: dict[str, str | int] = {}
    for k, (fmt, val, _mx) in entries.items():
        if isinstance(val, (str, int)):
            out[k] = val
    return out


def build_sfo_bytes(entries: dict[str, tuple[int, str | int | bytes, int]]) -> bytes:
    """Serialize entries to PARAM.SFO version 1.1."""
    sorted_keys = sorted(entries.keys())
    key_table = bytearray()
    data_table = bytearray()
    index_table = bytearray()

    for key in sorted_keys:
        fmt, val, orig_max = entries[key]
        key_off = len(key_table)
        key_table.extend(key.encode("ascii") + b"\x00")

        if fmt == 0x0404:
            raw_val = struct.pack("<I", int(val))
            length = 4
            max_len = max(4, orig_max)
        elif fmt == 0x0204:
            vb = str(val).encode("utf-8") + b"\x00"
            length = len(vb)
            # Align the maximum length to four bytes and retain the original capacity when possible.
            need_max = (length + 3) & ~3
            max_len = max(orig_max, need_max)
            max_len = (max_len + 3) & ~3
            raw_val = vb + b"\x00" * (max_len - length)
        else:
            bval = bytes(val) if isinstance(val, (bytes, bytearray)) else str(val).encode("utf-8")
            length = len(bval)
            max_len = max(orig_max, (length + 3) & ~3)
            max_len = (max_len + 3) & ~3
            raw_val = bval + b"\x00" * (max_len - length)

        data_off = len(data_table)
        data_table.extend(raw_val[:max_len])
        if len(data_table) < data_off + max_len:
            data_table.extend(b"\x00" * (data_off + max_len - len(data_table)))

        index_table.extend(struct.pack("<HHIII", key_off, fmt, length, max_len, data_off))

    # Pad the key table to a four-byte boundary.
    if len(key_table) % 4 != 0:
        key_table.extend(b"\x00" * (4 - (len(key_table) % 4)))

    key_start = 20 + len(index_table)
    data_start = key_start + len(key_table)
    header = struct.pack("<4sIIII", b"\x00PSF", 0x00000101, key_start, data_start, len(sorted_keys))
    return header + bytes(index_table) + bytes(key_table) + bytes(data_table)


def merge_sfo_bytes(base_sfo: bytes, patch_sfo: bytes) -> bytes:
    """Merge a patch PARAM.SFO into the base game's metadata and retain its original category."""
    base_entries = parse_sfo_entries(base_sfo)
    patch_entries = parse_sfo_entries(patch_sfo)

    base_cat = base_entries.get("CATEGORY", (0x0204, "", 4))[1]
    merged = dict(base_entries)
    for k, (p_fmt, p_val, p_max) in patch_entries.items():
        if k == "CATEGORY" and base_cat in ("HG", "DG"):
            # Keep the base game's category.
            continue
        if k in merged:
            orig_max = merged[k][2]
            merged[k] = (p_fmt, p_val, max(orig_max, p_max))
        else:
            merged[k] = (p_fmt, p_val, p_max)

    return build_sfo_bytes(merged)


# --------------------------------------------------------------------------- SDATA Processing (.sdat NPD)
def decrypt_sdat_in_place(path: str | Path) -> bool:
    """Process an encrypted NPD SDAT file in place during extraction."""
    p = Path(path)
    if not p.is_file() or p.stat().st_size < 0x100:
        return False

    with open(p, "rb") as f:
        hdr = f.read(0x100)
    if hdr[:4] != b"NPD\x00":
        return False

    digest = hdr[0x40:0x50]
    dev_hash = hdr[0x60:0x70]
    flags, block_size = struct.unpack_from(">II", hdr, 0x80)
    plain_size = struct.unpack_from(">Q", hdr, 0x88)[0]

    if not (flags & F_SDATA_FLAG) or block_size == 0 or plain_size == 0:
        return False
    if flags & F_SDATA_COMPRESSED:
        # Preserve compressed SDATA files as-is.
        return False

    num_blocks = (plain_size + block_size - 1) // block_size
    has_inline_meta = bool(flags & F_SDATA_META_BLOCK)
    enc_key = bool(flags & F_SDATA_ENC_KEY)

    sdat_xor_key = bytes(a ^ b for a, b in zip(dev_hash, SDAT_KEY))
    ecb = get_aes_ecb(sdat_xor_key)

    tmp = p.with_name(p.name + ".sdat_dec")
    try:
        with open(p, "rb") as fin, open(tmp, "wb") as fout:
            written = 0
            for bn in range(num_blocks):
                blk_len = block_size if (bn < num_blocks - 1 or plain_size % block_size == 0) else (plain_size % block_size)
                padded = (blk_len + 15) & ~15
                if has_inline_meta:
                    off = 0x100 + bn * (0x20 + block_size) + 0x20
                else:
                    off = 0x100 + num_blocks * 0x10 + bn * block_size
                fin.seek(off)
                cipher_blk = fin.read(padded)
                if len(cipher_blk) < padded:
                    raise CryptoPS3Error(f"Truncated SDATA file {p.name} at block {bn}.")
                kr = ecb.encrypt(dev_hash[:12] + struct.pack(">I", bn))
                kf = aes_cbc_decrypt(EDAT_KEY_0, b"\x00" * 16, kr) if enc_key else kr
                dec_blk = aes_cbc_decrypt(kf, digest, cipher_blk)[:blk_len]
                fout.write(dec_blk)
                written += len(dec_blk)
            if written != plain_size:
                raise CryptoPS3Error(f"Unexpected decoded size for {p.name}.")
        os.replace(tmp, p)
        return True
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
