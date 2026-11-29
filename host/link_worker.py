"""BLE link worker: owns the real GATT connection in a FRESH Python process.

Why a separate process: on Windows the WinRT BLE stack caches a device object
per process. Reconnecting to a device it just dropped in the same process makes
GetGattServicesAsync / start_notify abort with ERROR_OPERATION_ABORTED. P0-7
phase2 proved that a brand-new Python process re-initialises the stack and
makes the reconnect deterministic. The MCP daemon therefore spawns this worker
for the BLE link; a dropped link kills the worker and the parent starts a new
one (see host/resilience.py).

Protocol is JSON-lines over stdio. stdout carries protocol frames ONLY (the
MCP daemon's stdout is untouched); logs go to stderr.

  stdin  <- {"id": 12, "cmd": "12 ping"}
          <- {"op": "close"}
  stdout -> {"id": 12, "ok": true, "text": "..."}
          -> {"id": 12, "ok": false, "error": "..."}
          -> {"event": "ready", "transport": "ble", "status": {...}}
          -> {"event": "status", "data": {...}}
          -> {"event": "broken", "reason": "..."}

K / client_id are read from ANDROID_AGENT_HOME by session.py itself -- they
never appear on the command line or in this protocol.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

from . import config as C
from . import session as S
from .link_guard import LinkGuard

KEEPALIVE_S = float(os.environ.get("ANDROID_AGENT_KEEPALIVE", "5.0"))


def _emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _log(msg: str) -> None:
    sys.stderr.write(f"[link-worker] {msg}\n")
    sys.stderr.flush()


def _read_utf8_line() -> bytes:
    """Read one stdio line as UTF-8 BYTES (see daemon._read_utf8_line)."""
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        return buf.readline()
    return sys.stdin.readline().encode("utf-8", "replace")


async def _amain() -> int:
    transport = (C.TRANSPORT or "ble").lower()
    if transport == "mock":
        _emit({"event": "broken", "reason": "worker mode does not support mock"})
        return 2
    try:
        sess = await S.connect(transport)
    except Exception as e:
        _emit({"event": "ready", "ok": False,
               "error": f"{type(e).__name__}: {e}", "transport": transport})
        return 3

    _emit({"event": "ready", "ok": True, "transport": transport,
           "status": dict(getattr(sess, "status", {}))})
    stop = asyncio.Event()

    async def _on_broken(reason: str) -> None:
        # Only declared after a TRUE idle window, a half-open in-process retry
        # and LINK_GUARD_FAILS consecutive failed rounds. A busy link is never
        # mistaken for a dead one.
        _emit({"event": "broken", "reason": reason})
        stop.set()

    # L1: every business command AND the watchdog probe go through the same
    # LinkGuard lock. No two GATT writes (GCM nonce advances per frame) can
    # overlap, which was the real cause of the "keepalive ping 无回复" jitter.
    guard = LinkGuard(sess.command, on_broken=_on_broken)
    watchdog = asyncio.create_task(guard.run_watchdog(KEEPALIVE_S))
    loop = asyncio.get_running_loop()
    try:
        while not stop.is_set():
            raw = await loop.run_in_executor(None, _read_utf8_line)
            if not raw:
                break
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("op") == "close":
                break
            cid, cmd = msg.get("id"), msg.get("cmd")
            if cid is None or not cmd:
                continue
            try:
                reply = await guard.command(cmd, C.COMMAND_TIMEOUT_S)
                # A firmware "err ..." is a *command* failure, NOT a link drop.
                # Keep it in-band so the parent returns ok=False instead of
                # tearing down a healthy connection.
                _emit({"id": cid, "ok": reply.ok, "text": reply.text,
                       "raw": reply.raw, "failure": not reply.ok})
            except Exception as e:
                _emit({"id": cid, "ok": False, "error": f"{type(e).__name__}: {e}",
                       "link_error": True})
            _emit({"event": "status", "data": {
                **dict(getattr(sess, "status", {})),
                "linkGuard": guard.status(),
            }})
            if getattr(sess, "broken", None):
                _emit({"event": "broken", "reason": str(sess.broken)})
                stop.set()
    finally:
        stop.set()
        guard.stop()
        watchdog.cancel()
        try:
            await sess.close()
        except Exception:
            pass
    return 0


def main() -> None:
    try:
        rc = asyncio.run(_amain())
    except KeyboardInterrupt:
        rc = 0
    except Exception as e:
        _log(f"fatal: {type(e).__name__}: {e}")
        rc = 4
    sys.exit(rc)


if __name__ == "__main__":
    main()
