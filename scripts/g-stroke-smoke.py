#!/usr/bin/env python3
"""G: real-device smoke for dual-axis scroll + path / circle strokes.

Runs the REAL daemon (`python -m host`, default `ble` encrypted CLI) over
stdio and exercises the two upstream-parity gaps:

  * `scroll` with BOTH the vertical Wheel (lines) and horizontal AC Pan
    non-zero, plus the -127..127 boundary and clamp behaviour
  * `path`: 3-point continuous stroke -> press + 2 atomic moves + release
  * `circle`: 36-segment closed polygon, plus a coarse 8-segment variant
  * `intent_save` / `intent_run --dry-run` replay for all three shapes
  * `history_show` proves the dual-axis / stroke arguments were recorded
  * read-only device checks: HID Mouse + Keyboard, HOGP bond, link status

Iron rules
----------
* adb is READ-ONLY here (`dumpsys input`, `dumpsys bluetooth_manager`).
  Every real input -- HOME, wheel, pan, held-button strokes -- leaves the
  ESP32 as a BLE HID report. This script never injects input via adb.
* Before drawing, `press_button HOME` returns to the launcher so a stray
  stroke cannot land in a random text field. A held drag on the launcher may
  nudge an icon; use --skip-strokes to run the harmless scroll checks only.
* Test intents use a unique per-run name and are deleted in `finally`.
* --capture DIR saves before/after PNG screenshots for visual confirmation.

    python scripts/g-stroke-smoke.py                     # ble (production)
    python scripts/g-stroke-smoke.py --transport plain   # no PAIR window
    python scripts/g-stroke-smoke.py --transport mock    # offline contract
    python scripts/g-stroke-smoke.py --skip-strokes      # scroll checks only
    python scripts/g-stroke-smoke.py --capture /tmp/g    # save screenshots
"""
from __future__ import annotations

import argparse
import base64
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
    out = adb("shell", "dumpsys", "input")
    return ("ESP32 Agent" in out and "Mouse" in out and "Keyboard" in out)


def bond_ok() -> bool:
    out = adb("shell", "dumpsys", "bluetooth_manager")
    return "Bonded devices" in out and "ESP32 Agent 948C" in out


class Daemon:
    """A stdio MCP conversation with the real daemon."""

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
        self.p.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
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
             expect_error: bool = False, timeout: float = 90.0) -> dict:
        r = self.send("tools/call",
                      {"name": name, "arguments": args or {}}, timeout)
        res = r.get("result", {})
        if res.get("isError"):
            txt = res.get("content", [{}])[0].get("text", "")
            if expect_error:
                return {"isError": True, "text": txt}
            raise RuntimeError(f"{name}: {txt}")
        content = res.get("content", [])
        return json.loads(content[0]["text"]) if content else {}

    def wait_link(self, timeout: float = 60.0) -> bool:
        """link_status is a LOCAL tool, so it answers even while BLE recovers."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if self.tool("link_status", timeout=25.0).get("connected") is True:
                    return True
            except Exception:
                pass
            time.sleep(1.0)
        return False

    def tool_retry(self, name: str, args: dict | None = None,
                   expect_error: bool = False, tries: int = 3,
                   timeout: float = 90.0) -> dict:
        """A dropped command is NOT replayed by design (resilience.py). Retry
        after the fresh worker reconnects instead of reporting a false FAIL."""
        if expect_error:
            return self.tool(name, args, expect_error=True, timeout=timeout)
        last: Exception | None = None
        for attempt in range(1, tries + 1):
            try:
                return self.tool(name, args, timeout=timeout)
            except RuntimeError as e:
                last = e
                msg = str(e)
                if not any(k in msg for k in ("NOT replayed", "no reply",
                                              "link broken", "timed out")):
                    raise
                print(f"  {name}: link recovery ({msg[:90]}); "
                      f"attempt {attempt}/{tries}", flush=True)
                self.wait_link(60.0)
                time.sleep(1.0)
        assert last is not None
        raise last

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


def start_daemon(env: dict, attempts: int = 3) -> tuple[Daemon | None, int, str]:
    """Cold start with WinRT ACL-release retries (see E6/E7 lessons)."""
    last = ""
    for i in range(1, attempts + 1):
        d = Daemon(env)
        if d.wait_ready(120.0):
            return d, i, ""
        last = " | ".join(d.stderr[-6:])
        d.close()
        if i < attempts:
            print(f"  daemon cold start failed (attempt {i}); "
                  "cooling down 8 s for WinRT ACL release…", flush=True)
            time.sleep(8.0)
    return None, attempts, last


def save_png(d: Daemon, path: Path, label: str) -> None:
    try:
        r = d.send("tools/call",
                   {"name": "screenshot", "arguments": {}}, 90.0)
        cont = r["result"]["content"]
        png = next(c["data"] for c in cont if c["type"] == "image")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(png))
        print(f"  screenshot [{label}] -> {path}", flush=True)
    except Exception as e:
        print(f"  screenshot [{label}] skipped: {e}", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--transport", default="ble",
                    choices=["ble", "plain", "mock"])
    ap.add_argument("--address", default="", help="pin the board BLE address")
    ap.add_argument("--skip-strokes", action="store_true",
                    help="only run the harmless dual-axis scroll checks")
    ap.add_argument("--capture", default="", help="save before/after PNGs here")
    a = ap.parse_args()
    LIVE = a.transport != "mock"

    env = os.environ.copy()
    env["ANDROID_AGENT_TRANSPORT"] = a.transport
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    # ble needs the real long-lived key; plain/mock use an isolated home.
    home = tempfile.mkdtemp(prefix="androidagent-g-smoke-")
    if a.transport != "ble":
        env["ANDROID_AGENT_HOME"] = home
    if a.address:
        env["ANDROID_AGENT_BLE_ADDRESS"] = a.address

    tag = f"gsmoke_{os.getpid()}"
    print(f"=== G stroke smoke transport={a.transport} tag={tag} ===", flush=True)
    if LIVE and not a.skip_strokes:
        print("注意：将用 BLE HID 在主屏按住左键画小笔画（path / circle），"
              "可能轻微拖动桌面图标；3 秒后开始。", flush=True)
        time.sleep(3.0)

    d: Daemon | None = None
    try:
        d, tries, err = start_daemon(env)
        ck("daemon ready (ACL cooldown retries)", d is not None,
           f"attempts={tries} {err}")
        if d is None:
            return 1
        init = d.send("initialize", {}, timeout=60.0)
        ck("initialize", init["result"]["serverInfo"]["name"] == "androidagent")
        tl = d.send("tools/list", {}, timeout=60.0)["result"]["tools"]
        names = [t["name"] for t in tl]
        ck("tools/list == 28", len(names) == 28, str(len(names)))
        ck("tools/list has path + circle",
           {"path", "circle"}.issubset(set(names)))
        props = next(t for t in tl if t["name"] == "scroll")
        ck("scroll schema exposes pan",
           "pan" in props["inputSchema"]["properties"])

        info = d.tool_retry("device_info")
        ck("device_info HID paired", info.get("hid") == "paired", str(info)[:200])
        if LIVE:
            ck("read-only: Android enumerates HID Mouse + Keyboard", hid_ok())
            ck("read-only: HOGP bond preserved", bond_ok())
            d.tool_retry("press_button", {"button": "HOME"})

        cap = Path(a.capture) if a.capture else None
        if cap:
            save_png(d, cap / "g-before.png", "before")

        # --- G1: dual-axis scroll ------------------------------------------
        s = d.tool_retry("scroll", {"x": 540, "y": 1000, "amount": 3, "pan": 2})
        ck("scroll returns both axes", s.get("amount") == 3 and
           s.get("pan") == 2, str(s))
        ck("scroll reports two-axis method", "AC Pan" in s.get("axes", ""))
        s2 = d.tool_retry("scroll", {"x": 540, "y": 1000,
                               "amount": -3, "pan": -2})
        ck("scroll accepts negative pan", s2.get("pan") == -2, str(s2))
        s3 = d.tool_retry("scroll", {"x": 540, "y": 1000,
                               "amount": 1, "pan": 999})
        ck("scroll clamps pan to 127", s3.get("pan") == 127, str(s3))
        s4 = d.tool_retry("scroll", {"x": 540, "y": 1000, "amount": 1})
        ck("scroll defaults pan=0", s4.get("pan") == 0, str(s4))

        # --- G2: path / circle ---------------------------------------------
        if not a.skip_strokes:
            p = d.tool_retry("path", {"points": [[300, 1500], [500, 1700],
                                           [700, 1500]]})
            ck("path 3 points -> 2 segments", p.get("segments") == 2 and
               p.get("samplePoints") == 3 and p.get("reports", 0) > 0, str(p))
            ck("path uses calibrated STEP=2", p.get("step") == 2)
            bad1 = d.tool_retry("path", {"points": [[1, 2]]}, expect_error=True)
            ck("path rejects 1 point", bad1.get("isError") is True, str(bad1))
            bad2 = d.tool_retry("path", {"points": [[i, i] for i in range(21)]},
                          expect_error=True)
            ck("path rejects 21 points", bad2.get("isError") is True, str(bad2))

            c = d.tool_retry("circle", {"x": 540, "y": 1900, "r": 100})
            ck("circle default 36 segments", c.get("segments") == 36 and
               c.get("samplePoints") == 37 and c.get("reports", 0) > 0, str(c))
            c2 = d.tool_retry("circle", {"x": 540, "y": 1900, "r": 60,
                                   "segments": 8})
            ck("circle segments=8", c2.get("segments") == 8, str(c2))
            bad3 = d.tool_retry("circle", {"x": 540, "y": 1900, "r": 0},
                          expect_error=True)
            ck("circle rejects r=0", bad3.get("isError") is True, str(bad3))

        if cap:
            save_png(d, cap / "g-after.png", "after")

        # --- intent replay (dry run, no extra device side effects) ----------
        steps = [
            {"action": "scroll", "x": 500, "y": 500,
             "amount": 3, "pan": 2},
            {"action": "path", "points": [[100, 200], [300, 400],
                                          [500, 200]]},
            {"action": "circle", "x": 500, "y": 500, "r": 100},
        ]
        d.tool_retry("intent_save", {"name": tag, "steps": steps, "prompt": "G smoke"})
        run = d.tool_retry("intent_run", {"name": tag, "dry_run": True})
        ck("intent_run dry_run translates all three",
           run.get("ok") is True and len(run.get("executed", [])) == 3 and
           [e["tool"] for e in run["executed"]] ==
           ["scroll", "path", "circle"], str(run)[:300])
        pan_arg = run["executed"][0]["args"].get("pan")
        ck("intent replay keeps pan", pan_arg == 2, str(pan_arg))
        d.tool_retry("intent_delete", {"name": tag})

        hist = d.tool_retry("history_show", {"limit": 60})
        rows = hist.get("history", [])
        reqs = [r.get("request", {}) for r in rows]
        ck("history records pan", any(r.get("pan") == 2 for r in reqs))
        if not a.skip_strokes:
            ck("history records strokePoints",
               any(r.get("strokePoints") == 3 for r in reqs))
            ck("history records circle radius",
               any(r.get("r") == 100 for r in reqs))

        st = d.tool_retry("link_status")
        ck("link_status connected", st.get("connected") is True, str(st)[:200])
        info2 = d.tool_retry("device_info")
        ck("device_info still paired after strokes",
           info2.get("hid") == "paired", str(info2)[:200])
        if LIVE:
            ck("read-only: HID still present at end", hid_ok())
            ck("read-only: bond still preserved at end", bond_ok())
    except Exception as e:
        ck("smoke completed without exception", False,
           f"{type(e).__name__}: {e}")
        if d is not None:
            print("daemon stderr tail:\n" + "\n".join(d.stderr[-12:]),
                  flush=True)
    finally:
        if d is not None:
            try:
                d.tool_retry("intent_delete", {"name": tag})
            except Exception:
                pass
            d.close()

    bad = [c for c in CHECKS if not c[1]]
    print(f"\n{len(CHECKS) - len(bad)}/{len(CHECKS)} G real-device smoke passed",
          flush=True)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
