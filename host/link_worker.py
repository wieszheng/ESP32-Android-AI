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
from typing import Any

from . import config as C
from . import session as S

KEEPALIVE_S = float(os.environ.get("ANDROID_AGENT_KEEPALIVE", "5.0"))


def _emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _log(msg: str) -> None:
    sys.stderr.write(f"[link-worker] {msg}\n")
    sys.stderr.flush()


async def _watchdog(sess: Any, stop: asyncio.Event) -> None:
    """Detect a silent link drop while idle (no command in flight).

    A WinRT disconnect does not always surface as a read error, so a periodic
    `ping` is the only reliable idle-time liveness probe. It is a no-op on the
    board and never injects input into the phone.
    """
    while not stop.is_set():
        await asyncio.sleep(KEEPALIVE_S)
        if getattr(sess, "broken", None):
            _emit({"event": "broken", "reason": str(sess.broken)})
            stop.set()
            return
        try:
            await sess.command("ping", timeout=3.0)
        except Exception as e:
            _emit({"event": "broken", "reason": f"keepalive: {type(e).__name__}: {e}"})
            stop.set()
            return
        if getattr(sess, "broken", None):
            _emit({"event": "broken", "reason": str(sess.broken)})
            stop.set()
            return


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
    watchdog = asyncio.create_task(_watchdog(sess, stop))
    loop = asyncio.get_running_loop()
    try:
        while not stop.is_set():
            line = await loop.run_in_executor(None, sys.stdin.readline)
            if not line:
                break
            line = line.strip()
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
                reply = await sess.command(cmd, timeout=C.COMMAND_TIMEOUT_S)
                # A firmware "err ..." is a *command* failure, NOT a link drop.
                # Keep it in-band so the parent returns ok=False instead of
                # tearing down a healthy connection.
                _emit({"id": cid, "ok": reply.ok, "text": reply.text,
                       "raw": reply.raw, "failure": not reply.ok})
            except Exception as e:
                _emit({"id": cid, "ok": False, "error": f"{type(e).__name__}: {e}",
                       "link_error": True})
            _emit({"event": "status", "data": dict(getattr(sess, "status", {}))})
            if getattr(sess, "broken", None):
                _emit({"event": "broken", "reason": str(sess.broken)})
                stop.set()
    finally:
        stop.set()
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
