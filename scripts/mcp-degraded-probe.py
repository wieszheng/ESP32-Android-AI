#!/usr/bin/env python3
"""Guard: an offline board must never take down the MCP stdio server.

Regression for "MCP error -32000: Connection closed", observed when an MCP
client trusted `androidagent` while the ESP32 link was unavailable (Windows
HOGP takeover / WinRT cold start). `ResilientSession.start()` used to raise
out of `daemon._amain()` before the server could answer `initialize`.

The fix keeps the process alive in a degraded state: `link_state()` reports
`connected=false` with the real cause, `command()` fails explicitly with
"link down", and the reconnect loop (when enabled) recovers in background.
"""
from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from host import resilience as R  # noqa: E402
from host import diagnostics as DG  # noqa: E402
from host import config as C  # noqa: E402
from host.session import CommandError  # noqa: E402

_results: list[tuple[str, bool, str]] = []


def ck(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    # Actionable errors carry Chinese hints. On a cp1252 Windows CI runner a
    # bare print() raises UnicodeEncodeError and hides the real verdict. Pin
    # UTF-8 for our own report stream (the MCP wire is already UTF-8 bytes).
    _out(f"[{'PASS' if ok else 'FAIL'}] {name}"
         + (f" -- {detail}" if detail else ""))


def _out(line: str) -> None:
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write((line + "\n").encode("utf-8"))
        buf.flush()
    else:
        print(line)


class OfflineBackend:
    """Backend whose start() fails exactly like a cold, unavailable link."""

    backend_name = "offline-probe"
    broken = False
    pid = None
    status: dict = {}
    on_broken = None

    async def start(self) -> dict:
        raise CommandError("link worker ready failed: TimeoutError")

    async def close(self) -> None:
        pass

    async def command(self, line: str, timeout: float = 1.0):
        raise CommandError("link down")


async def offline_factory():
    return OfflineBackend()


async def probe_degraded() -> None:
    # 1. start() must not propagate the initial link failure.
    sess = R.ResilientSession(offline_factory, "ble", auto_reconnect=False)
    try:
        got = await sess.start()
        ck("start() survives an offline board", got is sess)
    except Exception as e:  # noqa: BLE001 - this raise IS the regression
        ck("start() survives an offline board", False, repr(e))
        got = None

    st = sess.link_state()
    ck("degraded state reports connected=false", st["connected"] is False,
       str(st["connected"]))
    ck("degraded state records the real cause",
       "TimeoutError" in str(st.get("last_error")), str(st.get("last_error"))[:120])
    ck("auto_reconnect=False arms no background task",
       sess._reconnect_task is None or sess._reconnect_task.done())
    ck("28-tool MCP layer can still be served (no exception escaped)",
       got is not None)

    # 2. A tool call must report "link down" explicitly, never crash the server.
    if got is not None:
        try:
            await sess.command("home", timeout=0.3)
            ck("command() fails explicitly when link is down", False,
               "no error raised")
        except CommandError as e:
            ck("command() fails explicitly when link is down",
               "link down" in str(e), str(e)[:120])
        except Exception as e:  # noqa: BLE001
            ck("command() fails explicitly when link is down", False, repr(e))
    await sess.close()

    # 3. With auto_reconnect on (the MCP default), recovery is armed at once.
    sess2 = R.ResilientSession(offline_factory, "ble", auto_reconnect=True)
    await sess2.start()
    ck("degraded start arms background recovery",
       sess2._reconnect_task is not None
       and not sess2._reconnect_task.done())
    ck("recovery task is cancellable on close",
       not sess2.state.connected)
    await sess2.close()
    await asyncio.sleep(0)  # let Task.cancel() settle on the loop
    ck("close() cancels recovery without leaking a task",
       sess2._reconnect_task is None or sess2._reconnect_task.done())

    # 4. Static guard: start() must keep its try/except (no bare re-raise).
    src = (ROOT / "host" / "resilience.py").read_text(encoding="utf-8")
    start_at = src.find("    async def start(self)")
    open_at = src.find("    async def _open", start_at)
    body = src[start_at:open_at] if start_at >= 0 and open_at > start_at else ""
    ck("start() catches CommandError instead of re-raising",
       "except CommandError" in body and "return self" in body)

    # 5. Static guards for the MCP handshake path itself. Regression for
    # "MCP initialize timed out": a 14 s `ble` cold start used to block the
    # stdio read loop, and adb helpers inheriting stdin consumed the client's
    # first initialize line while the daemon waited.
    dm = (ROOT / "host" / "daemon.py").read_text(encoding="utf-8")
    amain = dm.split("async def _amain", 1)[-1]
    ck("hardware startup is off the stdio handshake path",
       "create_task(rt.boot())" in amain and "await rt.start()" not in amain,
       "")
    bad: list[str] = []
    for path in sorted((ROOT / "host").glob("*.py")):
        src = path.read_text(encoding="utf-8")
        for call in re.findall(r"subprocess\.run\((.*?)\)", src, re.S):
            if "DEVNULL" not in call:
                bad.append(path.name)
    ck("every host subprocess.run pins stdin=DEVNULL", not bad,
       ",".join(sorted(set(bad))))

    # 6. FOREVER recovery: a board that comes back minutes later must be
    # reconnected without a human restart. This was the "MCP connected but
    # board offline" bug the user called severe.
    ck("recovery policy is FOREVER (no reconnect exhausted)",
       R.RECOVERY_FOREVER is True and C.SESSION_RECOVERY_TIMEOUT_S >= 90.0)
    ck("tool calls never pay the WinRT/ACL cooldown",
       R.TOOL_CALL_RECOVERY_WAIT_S == 0.0)
    ck("real worker is never reopened on a tool call",
       R.WorkerBackend.instant_reconnect is False
       and R.InProcessBackend.instant_reconnect is True)
    ck("background recovery delay is capped",
       R._recovery_delay(99, R.LINK_RELEASE_S) == R.RECOVERY_MAX_DELAY_S)

    # 7. Actionable diagnosis: an offline board must yield a code + a concrete
    # action instead of a bare "link down" string.
    d = DG.classify("link worker ready failed: TimeoutError")
    ck("cold-start error classified as worker_cold_start",
       d["code"] == "worker_cold_start" and d["retryable"] is True
       and bool(d["action"]) and bool(d["hint"]), str(d))
    ck("HOGP takeover error classified with a forget action",
       DG.classify("BTHPORT cached standard HID")["code"] == "hogp_takeover")
    ck("unknown error keeps raw text and a safe fallback action",
       DG.classify("mystery")["code"] == "unknown"
       and DG.classify("mystery")["error"] == "mystery")
    ck("decorate() produces a code-tagged actionable string",
       "[worker_cold_start]" in DG.decorate("link down")
       or "[link_broken]" in DG.decorate("link down"))
    ck("degraded link_state exposes diagnosis + recovery phase",
       "diagnosis" in st and "phase" in st
       and st["policy"]["cooldown_paid_on_tool_calls"] is False,
       str(st.get("diagnosis"))[:120])

    # 8. initialize.instructions carries the observe->act->confirm loop, and
    # the MCP screenshot handler exposes L2 stable-frame evidence.
    ck("initialize instructions embed the agent loop",
       "device_status -> screenshot" in DG.instructions()
       and "observation_id" in DG.instructions()
       and "stable=false" in DG.instructions())
    ck("initialize result carries instructions",
       '"instructions": DG.instructions()' in dm)
    ck("screenshot handler uses ScreenSource.capture_stable",
       "rt.screen.capture_stable(wait=wait)" in dm)
    ck("tools/call errors attach a machine-readable diagnosis",
       '{"diagnosis": diag}' in dm)


def main() -> int:
    asyncio.run(probe_degraded())
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    print(f"{passed}/{total} checks passed")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
