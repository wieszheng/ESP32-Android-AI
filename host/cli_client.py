#!/usr/bin/env python3
"""Python port of the upstream `esp32agent` CLI wire protocol.

Mirrors cli/internal/proto/{crypto,session}.go (MIT, Henry Yuan) byte for byte,
so it interoperates with the firmware's src/portable/cli_proto.c without needing
a Go toolchain. Used by scripts/p0-7-cli.py and by the P1 host runtime.

  PAIR  -> PAIRED    X25519 -> HKDF-SHA256("esp32agent-pair-v1")
  HELLO -> WELCOME   HKDF-SHA256("esp32agent-session-v1") -> two AES-128 keys
  DATA  <->          AES-128-GCM, 12-byte tag,
                     aad   = [type][ctr u32 LE]  (5 bytes)
                     nonce = stream || 7 zero bytes || ctr u32 LE
                     frame = [type][ctr u32 LE][ciphertext][tag 12]

`python -m host.cli_client --vectors docs/upstream-cli-vectors.json`
checks this implementation against the upstream golden vectors (the same ones
`go test ./internal/proto` uses), i.e. proves wire compatibility with the real
`esp32agent` CLI before ever touching a board.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac as _hmac
import json
import os
import struct
import sys

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives import hashes

PAIR, PAIRED, HELLO, WELCOME, DATA, ERROR = 0x01, 0x81, 0x02, 0x82, 0x10, 0xE0
STREAM_C, STREAM_B, STREAM_V = ord("C"), ord("B"), ord("V")
TAG_LEN = 12
HDR_LEN = 5
KEY_LEN = 32
ID_LEN = 16
NONCE_LEN = 16
BOARD_LEN = 6
MAC_LEN = 16

BASE = "6e400001-a9e8-4b1b-9c39-6d6f8a3c"
SVC_CLI = BASE + "0010"
CLI_IN = BASE + "0011"       # write with response (long frames)
CLI_IN_NR = BASE + "0013"    # write without response (single-MTU frames)
CLI_OUT = BASE + "0012"      # notify: board -> client frames


# --- crypto -----------------------------------------------------------------

def _hkdf(ikm: bytes, salt: bytes, info: bytes, length: int = KEY_LEN) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def x25519_pub(priv: bytes) -> bytes:
    return X25519PrivateKey.from_private_bytes(priv).public_key().public_bytes_raw()


def pair_key(shared: bytes, c_pub: bytes, b_pub: bytes) -> bytes:
    return _hkdf(shared, b"esp32agent-pair-v1", c_pub + b_pub)


def mac(k: bytes, *parts: bytes) -> bytes:
    h = _hmac.new(k, digestmod=hashlib.sha256)
    for p in parts:
        h.update(p)
    return h.digest()[:MAC_LEN]


def pair_mac(k: bytes, client_id: bytes) -> bytes:
    return mac(k, b"paired", client_id)


def hello_mac(k: bytes, c_nonce: bytes, b_nonce: bytes) -> bytes:
    return mac(k, b"hello", c_nonce, b_nonce)


def session_keys(k: bytes, c_nonce: bytes, b_nonce: bytes) -> tuple[bytes, bytes]:
    okm = _hkdf(k, c_nonce + b_nonce, b"esp32agent-session-v1", 32)
    return okm[:16], okm[16:]


def nonce(stream: int, ctr: int) -> bytes:
    return bytes([stream]) + b"\x00" * 7 + struct.pack("<I", ctr)


def seal(key: bytes, typ: int, stream: int, ctr: int, plain: bytes) -> bytes:
    hdr = bytes([typ]) + struct.pack("<I", ctr)
    enc = Cipher(algorithms.AES(key), modes.GCM(nonce(stream, ctr))).encryptor()
    enc.authenticate_additional_data(hdr)
    ct = enc.update(plain) + enc.finalize()
    return hdr + ct + enc.tag[:TAG_LEN]


def open_frame(key: bytes, stream: int, frame: bytes) -> tuple[int, bytes]:
    """Returns (ctr, plaintext). Raises ValueError on a bad tag / wrong stream."""
    if len(frame) < HDR_LEN + TAG_LEN:
        raise ValueError("short frame")
    hdr = frame[:HDR_LEN]
    ct = frame[HDR_LEN:-TAG_LEN]
    tag = frame[-TAG_LEN:]
    ctr = struct.unpack("<I", hdr[1:])[0]
    dec = Cipher(algorithms.AES(key), modes.GCM(nonce(stream, ctr), tag, min_tag_length=TAG_LEN)).decryptor()
    dec.authenticate_additional_data(hdr)
    return ctr, dec.update(ct) + dec.finalize()


# --- golden vectors ---------------------------------------------------------

def vector_test(path: str) -> int:
    v = json.load(open(path, encoding="utf-8"))
    hx = bytes.fromhex
    checks = []

    def eq(name, got, want):
        ok = got == hx(want)
        checks.append((name, ok, got.hex(), want))
        return ok

    eq("c_pub", x25519_pub(hx(v["c_priv"])), v["c_pub"])
    eq("b_pub", x25519_pub(hx(v["b_priv"])), v["b_pub"])
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey as _K
    shared = _K.from_private_bytes(hx(v["c_priv"])).exchange(
        X25519PublicKey.from_public_bytes(hx(v["b_pub"])))
    eq("shared", shared, v["shared"])
    k = pair_key(shared, hx(v["c_pub"]), hx(v["b_pub"]))
    eq("K", k, v["K"])
    eq("pair_mac", pair_mac(k, hx(v["client_id"])), v["pair_mac"])
    eq("hello_mac", hello_mac(k, hx(v["c_nonce"]), hx(v["b_nonce"])), v["hello_mac"])
    c2b, b2c = session_keys(k, hx(v["c_nonce"]), hx(v["b_nonce"]))
    eq("k_c2b", c2b, v["k_c2b"])
    eq("k_b2c", b2c, v["k_b2c"])
    for name in ("frame_c", "frame_b", "frame_v"):
        f = v[name]
        key = c2b if f["stream"] == "C" else b2c
        stream = ord(f["stream"])
        eq("frame " + f["stream"], seal(key, f["type"], stream, f["ctr"], hx(f["plain"])), f["frame"])
        ctr, plain = open_frame(key, stream, hx(f["frame"]))
        eq("open " + f["stream"] + " plain", plain, f["plain"])
        checks.append(("open " + f["stream"] + " ctr", ctr == f["ctr"], str(ctr), str(f["ctr"])))
        try:
            open_frame(key, ord("X"), hx(f["frame"]))
            checks.append(("wrong stream rejected " + f["stream"], False, "accepted", "must fail"))
        except Exception:
            checks.append(("wrong stream rejected " + f["stream"], True, "rejected", "must fail"))

    for name, ok, got, want in checks:
        print(("  PASS  " if ok else "  FAIL  ") + name + ("" if ok else f"  got={got} want={want}"))
    bad = [c for c in checks if not c[1]]
    print(f"\n{len(checks) - len(bad)}/{len(checks)} vector assertions passed")
    return 1 if bad else 0


# --- BLE transport ----------------------------------------------------------

class BoardError(Exception):
    """A plain 0xE0 frame from the board (only before a session exists)."""


class Link:
    """One bleak connection to ...0010. Frames from cli_out land in a queue."""

    def __init__(self, client):
        self.client = client
        self.frames: asyncio.Queue[bytes] = asyncio.Queue()

    async def start(self) -> None:
        await self.client.start_notify(CLI_OUT, self._on_frame)

    def _on_frame(self, _char, data) -> None:
        self.frames.put_nowait(bytes(data))

    async def write(self, frame: bytes) -> None:
        # 0011 (write with response) is reliable for the short frames used here.
        await self.client.write_gatt_char(CLI_IN, frame, response=True)

    async def recv(self, want: int, timeout: float = 5.0, strip_type: bool = True) -> bytes:
        """PAIRED/WELCOME/ERROR frames are returned without their leading type
        byte. DATA frames must keep it: the type byte is part of the GCM AAD.
        Set strip_type=False when reading DATA.
        """
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while True:
            rem = end - loop.time()
            if rem <= 0:
                raise TimeoutError(f"no 0x{want:02X} frame from board in {timeout:.1f}s")
            f = await asyncio.wait_for(self.frames.get(), rem)
            if not f:
                continue
            if f[0] == ERROR:
                raise BoardError(f[1:].decode("utf-8", "replace"))
            if f[0] == want:
                return f[1:] if strip_type else f


async def pair(link: Link, client_id: bytes, timeout: float = 5.0) -> tuple[bytes, bytes]:
    """PAIR -> PAIRED. Returns (K, board_id). Verifies the board's PairMAC."""
    priv = X25519PrivateKey.generate()
    c_pub = priv.public_key().public_bytes_raw()
    await link.write(bytes([PAIR]) + c_pub + client_id)
    body = await link.recv(PAIRED, timeout)
    if len(body) != KEY_LEN + BOARD_LEN + MAC_LEN:
        raise ValueError(f"bad PAIRED frame length {len(body)}")
    b_pub, board_id, proof = body[:32], body[32:38], body[38:54]
    shared = priv.exchange(X25519PublicKey.from_public_bytes(b_pub))
    k = pair_key(shared, c_pub, b_pub)
    if not _hmac.compare_digest(pair_mac(k, client_id), proof):
        raise ValueError("pairing proof does not match (wrong K)")
    return k, board_id


async def hello(link: Link, client_id: bytes, k: bytes, timeout: float = 5.0) -> "Session":
    """HELLO -> WELCOME. Verifies HelloMAC and derives the session keys."""
    c_nonce = os.urandom(NONCE_LEN)
    await link.write(bytes([HELLO]) + client_id + c_nonce)
    body = await link.recv(WELCOME, timeout)
    if len(body) != NONCE_LEN + BOARD_LEN + MAC_LEN:
        raise ValueError(f"bad WELCOME frame length {len(body)}")
    b_nonce, board_id, proof = body[:16], body[16:22], body[22:38]
    if not _hmac.compare_digest(hello_mac(k, c_nonce, b_nonce), proof):
        raise ValueError("board proof does not match (paired with another key?)")
    c2b, b2c = session_keys(k, c_nonce, b_nonce)
    return Session(link, board_id, c2b, b2c)


class Session:
    def __init__(self, link: Link, board_id: bytes, c2b: bytes, b2c: bytes):
        self.link = link
        self.board_id = board_id
        self.c2b = c2b
        self.b2c = b2c
        self.ctr_c = 0

    async def send(self, line: str) -> None:
        self.ctr_c += 1
        await self.link.write(seal(self.c2b, DATA, STREAM_C, self.ctr_c, b"c" + line.encode()))

    async def recv_msg(self, timeout: float = 5.0) -> tuple[int, str, bytes]:
        """Returns (ctr, kind, body) for one 'B' stream frame: 'r' reply, 's' status."""
        f = await self.link.recv(DATA, timeout, strip_type=False)
        ctr, plain = open_frame(self.b2c, STREAM_B, f)
        if not plain:
            return ctr, "", b""
        return ctr, chr(plain[0]), plain[1:]


def ble_connect_kwargs() -> dict:
    """Force uncached GATT service discovery on Windows/WinRT.

    Windows claims the board as a system HID device and caches its GATT
    database (BTHPORT\\Parameters\\Devices gains the board's public address).
    Later connections then receive stale characteristic handles: writes look
    successful but notify subscriptions never deliver replies, so the CLI
    times out even though the link is up. bleak's WinRT backend forwards
    connect(**kwargs) to _get_services(), which accepts BluetoothCacheMode.
    UNCACHED re-discovers the real services (including ...0000 / ...0010).
    On non-Windows platforms this returns {} and connect() is unchanged.
    """
    try:
        from winrt.windows.devices.bluetooth import BluetoothCacheMode
        return {"service_cache_mode": BluetoothCacheMode.UNCACHED,
                "cache_mode": BluetoothCacheMode.UNCACHED}
    except Exception:
        return {}


async def find_board(timeout: float = 8.0) -> str:
    """Locate the board by name, with two fallbacks for Windows HOGP caching.

    Windows takes the board over as a system Bluetooth mouse and then returns
    only cached GATT data: the advertisement's ``local_name`` becomes None even
    though our custom service UUIDs are still broadcast. Match those UUIDs as
    a fallback, and allow an explicit address (fastest, and it survives a link
    drop during automatic reconnection).
    """
    import os

    pinned = os.environ.get("ANDROID_AGENT_BLE_ADDRESS", "").strip()
    if pinned:
        return pinned

    from bleak import BleakScanner
    found = await BleakScanner.discover(timeout=timeout, return_adv=True)
    uuid_hits: list[str] = []
    for addr, (dev, adv) in found.items():
        name = adv.local_name or dev.name or ""
        if name.startswith("ESP32 Agent"):
            return addr
        uuids = [str(u).lower() for u in (adv.service_uuids or [])]
        if any(u.startswith("6e400001-a9e8-4b1b-9c39-6d6f8a3c") for u in uuids):
            uuid_hits.append(addr)
    if len(uuid_hits) == 1:
        return uuid_hits[0]
    if len(uuid_hits) > 1:
        raise RuntimeError(
            "multiple ESP32 Agent service UUIDs in range, set "
            "ANDROID_AGENT_BLE_ADDRESS to pick one: " + ", ".join(uuid_hits))
    raise RuntimeError("no 'ESP32 Agent XXXX' in range (is the board advertising?)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--vectors", help="upstream testdata/vectors.json for a byte-level self-test")
    ap.add_argument("--scan", action="store_true", help="just find the board's BLE address")
    a = ap.parse_args()
    if a.vectors:
        sys.exit(vector_test(a.vectors))
    if a.scan:
        print(asyncio.run(find_board()))
    else:
        ap.print_help()
