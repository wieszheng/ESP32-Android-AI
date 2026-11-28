"""Board session: encrypted CLI (P0-7 verified), plain debug GATT, or mock.

The encrypted path reuses host/cli_client.py verbatim (X25519 -> HKDF ->
AES-128-GCM). PAIR happens only once; later connections go straight to HELLO,
which is exactly what scripts/p0-7-cli.py proved (pair_called=false).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from dataclasses import dataclass
from typing import Optional

from . import config as C
from . import hogp_guard as HG


@dataclass
class Reply:
    cid: int
    ok: bool
    text: str                 # payload after "ok " / "err "
    raw: str

    def require_ok(self) -> "Reply":
        if not self.ok:
            raise CommandError(self.text or self.raw)
        return self


class CommandError(Exception):
    """A command was rejected by the board, or the link is unavailable."""


class ReplyRouter:
    """Matches `<id> ok|err` replies to outstanding command futures."""

    def __init__(self) -> None:
        self._cid = 0
        self._pending: dict[int, asyncio.Future] = {}
        self.status: dict = {}
        self.broken: Optional[str] = None

    def _next_cid(self) -> int:
        self._cid += 1
        return self._cid

    def _deliver(self, line: str) -> None:
        m = re.match(r"^\s*(\d+)\s+(ok|err)\b(.*)$", line)
        if not m:
            return
        fut = self._pending.pop(int(m.group(1)), None)
        if fut and not fut.done():
            fut.set_result(Reply(int(m.group(1)), m.group(2) == "ok",
                                 m.group(3).strip(), line.strip()))

    def _deliver_status(self, text: str) -> None:
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                self.status = obj
        except Exception:
            pass

    async def command(self, line: str,
                      timeout: float = C.COMMAND_TIMEOUT_S) -> Reply:
        if self.broken:
            raise CommandError(f"link broken: {self.broken}")
        cid = self._next_cid()
        fut = asyncio.get_running_loop().create_future()
        self._pending[cid] = fut
        try:
            await self._send(f"{cid} {line}")
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            raise CommandError(f"no reply for command {cid}: {line}")
        finally:
            self._pending.pop(cid, None)

    async def _send(self, framed: str) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        pass


# --- E9: HOGP-aware discovery helpers ---------------------------------------

async def _find_board_checked() -> str:
    """find_board() with an actionable hint when Windows cached the HOGP name."""
    from . import cli_client as cc
    try:
        return await cc.find_board(C.SCAN_TIMEOUT_S)
    except Exception as e:
        raise CommandError(HG.decorate_scan_error(e)) from e


def _warn_incomplete(diag: dict) -> None:
    """Non-conclusive GATT gaps warn on stderr but do not abort a good link.

    Only a clear HOGP takeover aborts immediately; a backend that exposes the
    agent service but omits one characteristic still deserves a loud hint.
    """
    if diag.get("incomplete") and not diag.get("empty") \
            and not diag.get("takeover"):
        sys.stderr.write("[androidagent] hogp warning: " +
                         HG.format_advice(diag) + "\n")
        sys.stderr.flush()


# --- identity persistence ---------------------------------------------------

def _load_identity() -> tuple[bytes, Optional[bytes]]:
    """Returns (client_id, K). K is None until the first successful PAIR."""
    if C.CLIENT_ID_FILE.exists() and C.PAIR_KEY_FILE.exists():
        cid, k = C.CLIENT_ID_FILE.read_bytes(), C.PAIR_KEY_FILE.read_bytes()
        if len(cid) == 16 and len(k) == 32:
            return cid, k
    if C.CLIENT_ID_FILE.exists():
        cid = C.CLIENT_ID_FILE.read_bytes()
        if len(cid) == 16:
            return cid, None
    cid = os.urandom(16)
    C.CLIENT_ID_FILE.write_bytes(cid)
    return cid, None


def _save_identity(client_id: bytes, k: bytes) -> None:
    C.CLIENT_ID_FILE.write_bytes(client_id)
    C.PAIR_KEY_FILE.write_bytes(k)
    try:
        os.chmod(C.PAIR_KEY_FILE, 0o600)
    except Exception:
        pass  # Windows ACLs are managed differently; file stays outside the repo


# --- mock --------------------------------------------------------------------

class MockSession(ReplyRouter):
    """Offline contract check: never touches BLE or ADB."""

    _PAYLOAD = {
        "ping": "",
        "pace": "3",
        "info": '{"fw":"0.1.0","board":"esp32-wroom32e"}',
        "diag": '{"sent":0,"failed":0,"maxMs":0}',
        "heap": "210000",
        "status": "",
    }

    def __init__(self) -> None:
        super().__init__()
        self._deliver_status('{"fw":"0.1.0","cli":1,"pair":0,"heap":210000}')

    async def _send(self, framed: str) -> None:
        cid, _, line = framed.partition(" ")
        cmd = line.split(" ", 1)[0]
        payload = self._PAYLOAD.get(cmd, "")
        await asyncio.sleep(0)
        self._deliver(f"{cid} ok {payload}".strip())


# --- encrypted CLI (...0010) -------------------------------------------------

class BleSession(ReplyRouter):
    def __init__(self, client, link, sess, client_id: bytes, k: bytes) -> None:
        super().__init__()
        self.client, self.link, self.sess = client, link, sess
        self.client_id, self.k = client_id, k
        self._reader_task: Optional[asyncio.Task] = None

    @classmethod
    async def connect(cls) -> "BleSession":
        from bleak import BleakClient
        from . import cli_client as cc

        addr = await _find_board_checked()
        client = BleakClient(addr, timeout=C.BLE_TIMEOUT_S)
        try:
            await client.connect(**cc.ble_connect_kwargs())
        except Exception as e:
            raise CommandError(HG.decorate_connect_error(e)) from e
        diag = HG.inspect_client(client, "ble")
        if HG.should_abort(diag) and diag["takeover"]:
            await client.disconnect()
            raise CommandError(HG.format_advice(diag))
        _warn_incomplete(diag)
        link = cc.Link(client)
        await link.start()

        client_id, k = _load_identity()
        sess = None
        if k is not None:
            try:
                sess = await cc.hello(link, client_id, k, 6.0)
            except cc.BoardError as e:
                if "not paired" not in str(e).lower():
                    await client.disconnect()
                    raise
        if sess is None:
            # Only allowed inside the 3-minute PAIR window after board reset.
            k, _board_id = await cc.pair(link, client_id, 6.0)
            _save_identity(client_id, k)
            sess = await cc.hello(link, client_id, k, 6.0)

        obj = cls(client, link, sess, client_id, k)
        obj.hogp = diag
        obj._reader_task = asyncio.create_task(obj._read_loop())
        return obj

    async def _read_loop(self) -> None:
        while True:
            try:
                _ctr, kind, body = await self.sess.recv_msg(timeout=1.0)
            except asyncio.TimeoutError:
                continue
            except Exception as e:
                self.broken = f"{type(e).__name__}: {e}"
                for fut in list(self._pending.values()):
                    if not fut.done():
                        fut.set_exception(CommandError(self.broken))
                return
            text = body.decode("utf-8", "replace")
            if kind == "r":
                self._deliver(text)
            elif kind == "s":
                self._deliver_status(text)

    async def _send(self, framed: str) -> None:
        await self.sess.send(framed)

    async def close(self) -> None:
        if self._reader_task:
            self._reader_task.cancel()
        try:
            await self.client.disconnect()
        except Exception:
            pass


# --- plain debug GATT (...0000) ---------------------------------------------

class PlainSession(ReplyRouter):
    def __init__(self, client) -> None:
        super().__init__()
        self.client = client

    @classmethod
    async def connect(cls) -> "PlainSession":
        from bleak import BleakClient
        from . import cli_client as cc

        addr = await _find_board_checked()
        client = BleakClient(addr, timeout=C.BLE_TIMEOUT_S)
        try:
            await client.connect(**cc.ble_connect_kwargs())
        except Exception as e:
            raise CommandError(HG.decorate_connect_error(e)) from e
        diag = HG.inspect_client(client, "plain")
        if HG.should_abort(diag) and diag["takeover"]:
            await client.disconnect()
            raise CommandError(HG.format_advice(diag))
        _warn_incomplete(diag)
        obj = cls(client)
        obj.hogp = diag
        await client.start_notify(
            C.CH_REPLY, lambda _c, d: obj._deliver(bytes(d).decode("utf-8", "replace")))
        try:
            await client.start_notify(
                C.CH_STATUS, lambda _c, d: obj._deliver_status(bytes(d).decode("utf-8", "replace")))
        except Exception:
            pass
        return obj

    async def _send(self, framed: str) -> None:
        # A GATT write is already length-delimited: do NOT append a newline.
        # The firmware's P0-9 command_push() rejects control characters, so a
        # trailing '\n' silently dropped every plain-channel command (no reply,
        # no serial mirror). See docs/regression-2026-11-28.md.
        await self.client.write_gatt_char(
            C.CH_CMD, framed.encode("utf-8"), response=True)

    async def close(self) -> None:
        try:
            await self.client.disconnect()
        except Exception:
            pass


async def connect(transport: str | None = None) -> ReplyRouter:
    t = (transport or C.TRANSPORT).lower()
    if t == "mock":
        return MockSession()
    if t == "plain":
        return await PlainSession.connect()
    if t == "ble":
        return await BleSession.connect()
    raise ValueError(f"unknown transport {t!r} (expected ble | plain | mock)")
