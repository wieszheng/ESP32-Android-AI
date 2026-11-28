#!/usr/bin/env python3
"""Real-hardware proof of automatic link recovery (no daemon restart).

Only READ-ONLY board commands are used (info / status / ping), so this test
never touches the Android HID subscription -- it works even before the P0-8
firmware fix is flashed.

Default transport is ble (the production encrypted ...0010 channel).
--transport plain exercises the ...0000 debug GATT channel.

Flow:
  1. start `python -m host` (the BLE link lives in a child
     `host.link_worker` process)
  2. device_info + link_status -> healthy, note the worker pid
  3. hard-kill that worker process (simulates a dropped BLE link)
  4. device_info again -> must succeed WITHOUT restarting the daemon
  5. link_status -> connected=true, reconnects>=1

    python scripts/p1-reconnect-smoke.py
    python scripts/p1-reconnect-smoke.py --address 8C:94:DF:46:00:1A
    python scripts/p1-reconnect-smoke.py --transport plain
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECKS: list[tuple[str, bool, str]] = []


def ck(name: str, cond, detail: str = "") -> None:
    CHECKS.append((name, bool(cond), detail))


class Daemon:
    def __init__(self, env: dict) -> None:
        self.p = subprocess.Popen(
            [sys.executable, "-m", "host"], cwd=str(ROOT), env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1,
            # Windows child processes (e.g. taskkill) may emit GBK text; never
            # let a decoding error kill the stderr reader thread.
            encoding="utf-8", errors="replace")
        self.q: queue.Queue = queue.Queue()
        self._id = 0
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        assert self.p.stdout
        for line in self.p.stdout:
            line = line.strip()
            if line.startswith("{"):
                self.q.put(json.loads(line))

    def send(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        mid = self._id
        msg = {"jsonrpc": "2.0", "id": mid, "method": method}
        if params is not None:
            msg["params"] = params
        assert self.p.stdin
        self.p.stdin.write(json.dumps(msg) + "\n")
        self.p.stdin.flush()
        try:
            return self.q.get(timeout=40)
        except queue.Empty:
            raise RuntimeError(f"no reply for {method} id={mid}")

    def tool(self, name: str, args: dict | None = None) -> dict:
        r = self.send("tools/call", {"name": name, "arguments": args or {}})
        res = r.get("result", {})
        if res.get("isError"):
            raise RuntimeError(str(res.get("content")))
        return json.loads(res["content"][0]["text"])

    def close(self) -> None:
        try:
            if self.p.stdin:
                self.p.stdin.close()
        except Exception:
            pass
        try:
            self.p.wait(timeout=8)
        except Exception:
            self.p.kill()


def kill_worker(pid: int) -> bool:
    """Hard-kill the link worker (fresh-process reconnect territory)."""
    if os.name == "nt":
        # Chinese Windows prints GBK "成功: 已终止 PID ..."; strict utf-8
        # decode used to blow up the reader thread and hide the real failure.
        r = subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True, text=True, errors="replace")
        return r.returncode == 0
    os.kill(pid, 9)
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--transport", default="ble", choices=["ble", "plain"],
                    help="default ble (production encrypted CLI); plain exercises ...0000")
    ap.add_argument("--address", default="", help="pin the board BLE address")
    ap.add_argument("--settle", type=float, default=30.0,
                    help="seconds to wait for the background reconnect "
                         "(WinRT ACL release cooldown + ~12s uncached GATT discovery)")
    a = ap.parse_args()

    env = os.environ.copy()
    env["ANDROID_AGENT_TRANSPORT"] = a.transport
    # The encrypted CLI is PAIR-once / HELLO-only, and PAIR is only allowed in
    # the 3-minute window after a board reset. An isolated EMPTY home would make
    # every ble smoke depend on that window (worker cannot re-pair afterwards),
    # so only the keyless plain debug channel gets a throwaway home. ble reuses
    # the real identity read-only; this smoke only issues read-only tools.
    if a.transport == "plain":
        env["ANDROID_AGENT_HOME"] = tempfile.mkdtemp(prefix="androidagent-reconn-")
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    # Use the production reconnect policy. resilience.py enforces a WinRT ACL
    # release cooldown before every fresh worker, so forcing sub-second backoff
    # here would only make the smoke race the Bluetooth stack.
    if a.address:
        env["ANDROID_AGENT_BLE_ADDRESS"] = a.address

    print(f"=== reconnect smoke transport={a.transport} ===", flush=True)
    d = Daemon(env)
    try:
        init = d.send("initialize", {})
        ck("initialize", init["result"]["serverInfo"]["name"] == "androidagent")

        info = d.tool("device_info")
        ck("device_info before drop", info["cmd"] == "ok", str(info)[:180])
        st = d.tool("link_status")
        ck("link connected", st["connected"] is True, str(st)[:180])
        ck("link uses worker backend", st["backend"] == "worker", str(st.get("backend")))
        pid = st.get("pid")
        ck("worker pid exposed", isinstance(pid, int) and pid > 0, str(pid))
        print(f"  worker pid={pid} reconnects={st['reconnects']}", flush=True)

        if not isinstance(pid, int):
            raise RuntimeError("no worker pid, cannot simulate a drop")
        killed = kill_worker(pid)
        ck("worker killed", killed)
        print(f"  killed worker {pid}; waiting {a.settle}s for recovery", flush=True)
        time.sleep(a.settle)

        info2 = d.tool("device_info")
        ck("device_info after drop (no daemon restart)", info2["cmd"] == "ok",
           str(info2)[:200])
        st2 = d.tool("link_status")
        ck("reconnected", st2["connected"] is True, str(st2)[:220])
        ck("reconnect counted", st2["reconnects"] >= 1, str(st2.get("reconnects")))
        ck("new worker pid", st2.get("pid") != pid,
           f"old={pid} new={st2.get('pid')}")
        print(f"  new worker pid={st2.get('pid')} reconnects={st2['reconnects']}",
              flush=True)
    except Exception as e:
        ck("reconnect smoke ran", False, f"{type(e).__name__}: {e}")
    finally:
        d.close()

    bad = [c for c in CHECKS if not c[1]]
    for name, ok, detail in CHECKS:
        print(("  PASS  " if ok else "  FAIL  ") + name + ("" if ok else f"  [{detail}]"))
    print(f"\n{len(CHECKS) - len(bad)}/{len(CHECKS)} reconnect-smoke checks passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
