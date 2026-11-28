#!/usr/bin/env python3
"""E7: real-device link stress test (fresh-worker reconnect, N rounds).

Covers the four scenarios from the E-group backlog:

  1. worker repeatedly hard-killed N times -> daemon recovers each time
     (connected, reconnects increments, NEW worker pid, no daemon restart)
  2. Android screen sleep / wake cycle (optional --screen-cycle, human-assisted
     because adb must NEVER inject `input keyevent 26`; `wake` is BLE HID)
  3. CLI + HOGP dropped together (optional --dual-drop: kills the CLI worker
     while the user toggles phone Bluetooth off/on), then dual-central recovery
  4. bond longevity -- after every round, re-check that Windows/Android did
     NOT drop the HOGP bond and Mouse+Keyboard are still enumerated

All adb usage is READ-ONLY (`dumpsys input`, `dumpsys bluetooth_manager`,
`dumpsys power`). Every real input (wake, HOME) is a BLE HID report.

    python scripts/e7-link-stress.py                       # 3 rounds, ble
    python scripts/e7-link-stress.py --rounds 5 --settle 25
    python scripts/e7-link-stress.py --transport plain
    python scripts/e7-link-stress.py --screen-cycle        # human-assisted
    python scripts/e7-link-stress.py --dual-drop           # human-assisted
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from host import config as C  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def ck(name: str, cond, detail: str = "") -> None:
    CHECKS.append((name, bool(cond), detail))
    print(("  PASS  " if cond else "  FAIL  ") + name +
          (f"  [{detail}]" if detail and not cond else ""), flush=True)


def adb(*args: str, timeout: float = 20.0) -> str:
    try:
        r = subprocess.run([str(C.ADB), *args], capture_output=True,
                           text=True, timeout=timeout, errors="replace")
        return (r.stdout + r.stderr).strip()
    except Exception as e:
        return f"{type(e).__name__}: {e}"


def hid_ok() -> bool:
    """Read-only: Android still enumerates the ESP32 as Mouse + Keyboard."""
    out = adb("shell", "dumpsys", "input")
    return ("ESP32 Agent" in out and "Mouse" in out and "Keyboard" in out)


def bond_ok() -> bool:
    """Read-only: the HOGP bond survived (no manual re-pair needed)."""
    out = adb("shell", "dumpsys", "bluetooth_manager")
    return "Bonded devices" in out and "ESP32 Agent 948C" in out


def wakefulness() -> str:
    out = adb("shell", "dumpsys", "power")
    m = re.search(r"mWakefulness=(\w+)", out)
    return m.group(1) if m else "unknown"


def peers_of(info: dict) -> int | None:
    st = info.get("status") or {}
    v = st.get("peers") if isinstance(st, dict) else None
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def kill_worker(pid: int) -> bool:
    if os.name == "nt":
        r = subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True, text=True, errors="replace")
        return r.returncode == 0
    try:
        os.kill(pid, 9)
        return True
    except OSError:
        return False


class Daemon:
    def __init__(self, env: dict) -> None:
        self.p = subprocess.Popen(
            [sys.executable, "-m", "host"], cwd=str(ROOT), env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1,
            encoding="utf-8", errors="replace")
        self.q: queue.Queue = queue.Queue()
        self._id = 0
        self.stderr: list[str] = []
        self.stray: list = []
        threading.Thread(target=self._pump, daemon=True).start()
        threading.Thread(target=self._err, daemon=True).start()

    def _pump(self) -> None:
        assert self.p.stdout
        for line in self.p.stdout:
            line = line.strip()
            if line.startswith("{"):
                self.q.put(json.loads(line))

    def _err(self) -> None:
        assert self.p.stderr
        for line in self.p.stderr:
            self.stderr.append(line.rstrip())

    def wait_ready(self, timeout: float = 120.0) -> bool:
        """Cold BLE + WinRT GATT discovery can exceed 45 s; do not send the
        first request until the daemon announces 'ready' on stderr."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if any("ready transport=" in x for x in self.stderr):
                return True
            if self.p.poll() is not None:
                return False
            time.sleep(0.2)
        return False

    def send(self, method: str, params: dict | None = None,
             timeout: float = 60.0) -> dict:
        self._id += 1
        mid = self._id
        msg = {"jsonrpc": "2.0", "id": mid, "method": method}
        if params is not None:
            msg["params"] = params
        assert self.p.stdin
        self.p.stdin.write(json.dumps(msg) + "\n")
        self.p.stdin.flush()
        deadline = time.time() + timeout
        while True:
            rem = deadline - time.time()
            if rem <= 0:
                raise RuntimeError(f"no reply for {method} id={mid}")
            try:
                obj = self.q.get(timeout=rem)
            except queue.Empty:
                raise RuntimeError(f"no reply for {method} id={mid}")
            if obj.get("id") == mid:
                return obj
            self.stray.append(obj.get("id"))

    def tool(self, name: str, args: dict | None = None,
             timeout: float = 60.0) -> dict:
        r = self.send("tools/call", {"name": name, "arguments": args or {}},
                      timeout)
        res = r.get("result", {})
        if res.get("isError"):
            raise RuntimeError(str(res.get("content")))
        content = res.get("content", [])
        return json.loads(content[0]["text"]) if content else {}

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


def wait_reconnected(d: Daemon, prev_pid: int, min_reconnects: int,
                     timeout: float) -> tuple[dict, bool]:
    """Poll the LOCAL link_status tool until a fresh worker is really up.

    A fixed sleep is fragile: WinRT GATT discovery can take 30 s on a good
    day and >45 s after several daemon restarts. link_status is a local tool
    (it never sends a board command), so it is safe to poll while the daemon
    is reconnecting.
    """
    deadline = time.time() + timeout
    last: dict = {}
    while time.time() < deadline:
        try:
            st = d.tool("link_status", timeout=20.0)
        except Exception:
            time.sleep(1.0)
            continue
        last = st
        if (st.get("connected") is True and
                st.get("reconnects", 0) >= min_reconnects):
            return st, True
        time.sleep(1.0)
    return last, False


def start_daemon(env: dict, attempts: int = 3) -> tuple[Daemon | None, int, str]:
    """Cold-start with WinRT ACL-release retries (see e6-tools-smoke.py)."""
    last = ""
    for i in range(1, attempts + 1):
        d = Daemon(env)
        if d.wait_ready(120.0):
            return d, i, ""
        last = " | ".join(d.stderr[-6:])
        d.close()
        if i < attempts:
            print(f"  daemon cold start failed (attempt {i}); "
                  f"cooling down 8 s for WinRT ACL release…", flush=True)
            time.sleep(8.0)
    return None, attempts, last


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--transport", default="ble", choices=["ble", "plain"])
    ap.add_argument("--address", default="", help="pin the board BLE address")
    ap.add_argument("--rounds", type=int, default=3,
                    help="hard-kill/reconnect cycles")
    ap.add_argument("--settle", type=float, default=45.0,
                    help="max seconds per round to wait for automatic "
                         "reconnect (polls link_status, not a blind sleep)")
    ap.add_argument("--screen-cycle", action="store_true",
                    help="human-assisted sleep -> BLE HID wake check")
    ap.add_argument("--screen-timeout", type=float, default=25.0,
                    help="seconds to wait for a manual screen-off")
    ap.add_argument("--dual-drop", action="store_true",
                    help="human-assisted CLI + HOGP simultaneous drop")
    ap.add_argument("--dual-timeout", type=float, default=75.0,
                    help="seconds to wait for dual-central recovery")
    a = ap.parse_args()

    env = os.environ.copy()
    env["ANDROID_AGENT_TRANSPORT"] = a.transport
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    if a.transport == "plain":
        env["ANDROID_AGENT_HOME"] = tempfile.mkdtemp(prefix="androidagent-e7-")
    if a.address:
        env["ANDROID_AGENT_BLE_ADDRESS"] = a.address

    print(f"=== E7 link stress transport={a.transport} rounds={a.rounds} "
          f"settle={a.settle}s ===", flush=True)
    d: Daemon | None = None
    try:
        d, tries, err = start_daemon(env)
        if d is None:
            ck("daemon ready (ACL cooldown retries)", False, err)
            raise RuntimeError("daemon failed to start after retries: "
                               + err[-300:])
        ck("daemon ready (ACL cooldown retries)", True, f"attempts={tries}")
        init = d.send("initialize", {}, timeout=60.0)
        ck("initialize", init["result"]["serverInfo"]["name"] == "androidagent")

        info0 = d.tool("device_info", timeout=60.0)
        ck("initial device_info", info0.get("cmd") == "ok", str(info0)[:200])
        st = d.tool("link_status")
        ck("initial link connected", st.get("connected") is True, str(st)[:200])
        ck("initial worker backend", st.get("backend") == "worker",
           str(st.get("backend")))
        pid = st.get("pid")
        ck("initial worker pid", isinstance(pid, int) and pid > 0, str(pid))
        ck("initial Android HID present", hid_ok())
        ck("initial HOGP bond present", bond_ok())
        p0 = peers_of(info0)
        if p0 is not None:
            ck("initial dual central (peers>=2)", p0 >= 2, str(p0))
        print(f"  worker pid={pid} peers={p0}", flush=True)

        if not isinstance(pid, int):
            raise RuntimeError("no worker pid, cannot stress reconnect")

        pids = [pid]
        for i in range(1, a.rounds + 1):
            ck(f"round {i}: worker killed", kill_worker(pid))
            st, recovered = wait_reconnected(d, pid, i, a.settle)
            ck(f"round {i}: reconnected within {a.settle:.0f}s", recovered,
               str(st)[:220])
            ck(f"round {i}: reconnect counted >= {i}",
               st.get("reconnects", 0) >= i, str(st.get("reconnects")))
            newpid = st.get("pid")
            ck(f"round {i}: fresh worker pid", newpid != pid,
               f"{pid} -> {newpid}")
            try:
                info = d.tool("device_info", timeout=60.0)
            except Exception:
                time.sleep(3.0)
                info = d.tool("device_info", timeout=60.0)
            ck(f"round {i}: device_info recovered (no daemon restart)",
               info.get("cmd") == "ok", str(info)[:200])
            ck(f"round {i}: Android HID still present", hid_ok())
            ck(f"round {i}: HOGP bond preserved (no re-pair)", bond_ok())
            p = peers_of(info)
            if p is not None:
                ck(f"round {i}: dual central peers>=2", p >= 2, str(p))
            print(f"  round {i}: pid {pid} -> {newpid} "
                  f"reconnects={st.get('reconnects')} peers={p}", flush=True)
            if isinstance(newpid, int):
                pids.append(newpid)
                pid = newpid

        ck("all worker pids are distinct", len(set(pids)) == len(pids),
           str(pids))
        ck("final bond still present", bond_ok())

        # --- optional: screen sleep / wake (BLE HID only, no adb input) -----
        if a.screen_cycle:
            print("\n[screen-cycle] 请在 "
                  f"{a.screen_timeout:.0f}s 内手动按电源键让手机熄屏…", flush=True)
            off = False
            deadline = time.time() + a.screen_timeout
            while time.time() < deadline:
                if wakefulness() in ("Asleep", "Dozing"):
                    off = True
                    break
                time.sleep(1.0)
            ck("screen off observed (manual)", off, wakefulness())
            if off:
                w = d.tool("wake", timeout=60.0)
                ck("BLE HID wake woke:true", w.get("woke") is True, str(w)[:200])
                time.sleep(1.2)
                shot = d.tool("screenshot", timeout=60.0)
                ck("screen back on after wake",
                   shot.get("screenOff") is False and
                   shot.get("meanLuma", 0) > 12.0, str(shot)[:200])
                ck("link survives screen cycle",
                   d.tool("link_status").get("connected") is True)
                ck("HID survives screen cycle", hid_ok())

        # --- optional: CLI + HOGP dropped together --------------------------
        if a.dual_drop:
            print("\n[dual-drop] 脚本会 kill CLI worker；请同时在手机上"
                  "「关闭蓝牙 → 等 5 秒 → 重新打开蓝牙」…", flush=True)
            kill_worker(pid)
            deadline = time.time() + a.dual_timeout
            recovered = False
            while time.time() < deadline:
                if hid_ok():
                    try:
                        st = d.tool("link_status", timeout=15.0)
                        info = d.tool("device_info", timeout=20.0)
                        p = peers_of(info)
                        if st.get("connected") and (p is None or p >= 2):
                            recovered = True
                            break
                    except Exception:
                        pass
                time.sleep(2.0)
            ck("dual central recovered after simultaneous drop", recovered)
            ck("bond preserved after dual drop", bond_ok())

    except Exception as e:
        ck("E7 stress ran to completion", False, f"{type(e).__name__}: {e}")
    finally:
        if d is not None:
            d.close()

    bad = [c for c in CHECKS if not c[1]]
    print(f"\n{len(CHECKS) - len(bad)}/{len(CHECKS)} E7 link-stress checks passed")
    if d is not None and d.stderr:
        print("--- daemon stderr (tail) ---")
        for line in d.stderr[-8:]:
            print("   ", line)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
